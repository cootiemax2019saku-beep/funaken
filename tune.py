# -*- coding: utf-8 -*-
"""舟券予想ボード: 予想の計算式を、貯まった結果に合わせて自動で調整する。

update_data.py から週に1回呼ばれる。data/history/*.json（番組表＋結果）を読み、
  1) 直近7日を除いたデータで係数を求め、直近7日で試す（検証）
  2) 検証で明らかに悪くなっていなければ、全データで求めた係数を data/params.json に書く
アプリは開くたびに data/params.json を読み込む。見送った場合は前の係数のまま。
"""
import datetime as dt
import glob
import json
import os
import warnings

import numpy as np
from scipy.optimize import minimize

warnings.filterwarnings('ignore')
NAT = np.array([.14, .125, .11, .055, .02])
MIN_RACES = 2000      # これ未満なら調整しない
HOLD_DAYS = 7         # 検証に使う直近の日数
MAX_DAYS = 60         # 調整に使う最大の日数。過去2年分の取り込み中は、計算が20分制限を超えないよう60日に抑える（取り込み後に検証して決め直す。CLAUDE.md §9）
TOL = 0.03            # 検証で今の係数よりこれ以上悪ければ見送る（3連単の対数損失）


def load(data_dir):
    R = []
    for f in sorted(glob.glob(os.path.join(data_dir, 'history', '2*.json')))[-MAX_DAYS:]:
        try:
            d = json.load(open(f, encoding='utf-8'))
        except ValueError:
            continue
        for r in d.get('r', []):
            res = r[4]
            if not res or 't3' not in res:
                continue
            try:
                o = [int(x) - 1 for x in res['t3'].split('-')]
            except ValueError:
                continue
            if len(set(o)) != 3 or len(r[3]) != 6:
                continue
            R.append(dict(d=d['d'], jcd=r[0], b=r[3], o=o, p3=res.get('p3', 0)))
    return R


def venue_in1(R, k=120, prior=.55):
    out = {}
    for j in range(1, 25):
        rs = [r for r in R if r['jcd'] == j]
        w = sum(1 for r in rs if r['o'][0] == 0)
        out[j] = (w + prior * k) / (len(rs) + k)
    return out


def dev(a):
    a = np.array(a, float)
    with np.errstate(all='ignore'):
        m = np.nanmean(a, axis=1, keepdims=True)
    d = a - m
    d[np.isnan(d)] = 0
    return d


def feats(R, V):
    N = len(R)
    B = np.array([[[x if x is not None else np.nan for x in b[:4]] for b in r['b']] for r in R], float)
    w, l, m, st = (B[:, :, i].copy() for i in range(4))
    for a in (w, l, m, st):
        a[a <= 0] = np.nan
    l = np.where(np.isnan(l), w, l)
    v = np.array([V.get(r['jcd'], .55) for r in R])
    base = np.concatenate([v[:, None], NAT[None, :] * (1 - v[:, None]) / .45], axis=1)
    slit = np.zeros((N, 6))
    with np.errstate(all='ignore'):
        for i in range(6):
            ref = np.nanmean(st[:, 1:4], axis=1) if i == 0 else np.nanmean(st[:, :i], axis=1)
            s = ref - st[:, i]
            s[np.isnan(s)] = 0
            slit[:, i] = np.clip(s, -.1, .1)
    wall = np.clip(st[:, 1] - st[:, 2], 0, .1)
    wall[np.isnan(wall)] = 0
    return dict(lb=np.log(base), wd=dev(w), ld=dev(l), md=dev(m), sd=dev(st), slit=slit, wall=wall)


def u1(p, F):
    lane = np.concatenate([[0], p[1:6]])
    u = p[0] * F['lb'] + lane[None, :] + p[6] * F['wd'] + p[7] * F['ld'] + p[8] * F['md'] + p[9] * F['sd'] + p[10] * F['slit']
    u = u.copy()
    u[:, 0] -= p[11] * F['wall']
    u[:, 2] += p[12] * F['wall']
    u[:, 3] += p[12] * F['wall']
    return u


def ust(T, d, F, win):
    return np.asarray(T)[win] + d[0] * F['wd'] + d[1] * F['ld'] + d[2] * F['md'] + d[3] * F['sd']


def lsm(u, mask=None):
    if mask is not None:
        u = np.where(mask, u, -1e9)
    m = u.max(axis=1, keepdims=True)
    return u - m - np.log(np.exp(u - m).sum(axis=1, keepdims=True))


def masks(R):
    N = len(R)
    O = np.array([r['o'] for r in R])
    ar = np.arange(N)
    m2 = np.ones((N, 6), bool)
    m2[ar, O[:, 0]] = False
    m3 = m2.copy()
    m3[ar, O[:, 1]] = False
    return O, ar, m2, m3


def loss3(P, R, V):
    """3連単の対数損失（小さいほど当たっている）"""
    F = feats(R, V)
    O, ar, m2, m3 = masks(R)
    a = lsm(u1(np.array(P['s1']), F))[ar, O[:, 0]]
    b = lsm(ust(P['T2'], P['d2'], F, O[:, 0]), m2)[ar, O[:, 1]]
    c = lsm(ust(P['T3'], P['d3'], F, O[:, 0]), m3)[ar, O[:, 2]]
    return float(-(a + b + c).mean())


def fit(R, V):
    F = feats(R, V)
    O, ar, m2, m3 = masks(R)
    f1 = lambda p: -lsm(u1(p, F))[ar, O[:, 0]].mean() + 1e-4 * (p ** 2).sum()
    p1 = minimize(f1, np.r_[1, np.zeros(12)], method='BFGS').x

    def stage(mask, col):
        f = lambda p: -lsm(ust(p[:36].reshape(6, 6), p[36:], F, O[:, 0]), mask)[ar, O[:, col]].mean() + 2e-3 * (p[:36] ** 2).sum()
        return minimize(f, np.zeros(40), method='L-BFGS-B').x
    p2, p3 = stage(m2, 1), stage(m3, 2)

    ok = np.array([r['p3'] >= 100 for r in R])
    lo = np.log(np.array([max(r['p3'], 100) for r in R]) / 100.)

    def pubP(p):
        lane = np.concatenate([[0], p[1:6]])
        v = p[0] * F['lb'] + lane[None, :] + p[6] * F['wd'] + p[7] * F['ld'] + p[8] * F['md'] + p[9] * F['sd']
        l1 = lsm(v)
        return l1[ar, O[:, 0]] + lsm(p[10] * l1, m2)[ar, O[:, 1]] + lsm(p[11] * l1, m3)[ar, O[:, 2]]
    fp = lambda p: (((lo - (p[12] - pubP(p))) ** 2) * ok).sum() / max(1, ok.sum())
    pp = minimize(fp, np.r_[.7, np.zeros(5), .5, .1, .01, -5, .6, .4, -.55], method='BFGS').x
    rd = lambda a: [round(float(x), 4) for x in a]
    return dict(s1=rd(p1), T2=[rd(x) for x in p2[:36].reshape(6, 6)], d2=rd(p2[36:]),
                T3=[rd(x) for x in p3[:36].reshape(6, 6)], d3=rd(p3[36:]), pub=rd(pp),
                sg=round(float(np.clip(fp(pp) ** .5, .5, .8)), 3))


def sane(P):
    flat = P['s1'] + P['d2'] + P['d3'] + P['pub'] + [x for row in P['T2'] + P['T3'] for x in row]
    if not all(np.isfinite(flat)) or max(abs(x) for x in flat) > 12:
        return False
    return .3 < P['s1'][0] < 3 and P['s1'][6] > 0 and P['pub'][6] > 0 and .2 < P['pub'][10] < 1.5


def run(data_dir, today=None, log=print):
    today = today or dt.date.today()
    out_path = os.path.join(data_dir, 'params.json')
    log_path = os.path.join(data_dir, 'params_log.json')
    R = load(data_dir)
    days = sorted({r['d'] for r in R})
    entry = {"date": today.strftime('%Y-%m-%d'), "races": len(R), "days": len(days)}
    cur = None
    try:
        cur = json.load(open(out_path, encoding='utf-8'))
    except (OSError, ValueError):
        pass

    def finish(adopted, why, extra=None):
        entry.update({"adopted": adopted, "why": why}, **(extra or {}))
        try:
            lg = json.load(open(log_path, encoding='utf-8'))
        except (OSError, ValueError):
            lg = []
        lg = (lg + [entry])[-60:]
        json.dump(lg, open(log_path, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
        log('自動調整:', '採用' if adopted else '見送り', '-', why)
        return adopted

    if len(R) < MIN_RACES or len(days) < HOLD_DAYS + 14:
        return finish(False, 'データがまだ少ない')
    hold_from = days[-HOLD_DAYS]
    tr = [r for r in R if r['d'] < hold_from]
    ho = [r for r in R if r['d'] >= hold_from]
    Vtr = venue_in1(tr)
    Ptr = fit(tr, Vtr)
    new_ho = loss3(Ptr, ho, Vtr)
    extra = {"holdout_races": len(ho), "new_loss": round(new_ho, 4)}
    if not sane(Ptr):
        return finish(False, '求めた係数が不自然', extra)
    if cur and cur.get('P') and cur.get('V'):
        try:
            cur_ho = loss3(cur['P'], ho, {int(k): v for k, v in cur['V'].items()})
            extra["cur_loss"] = round(cur_ho, 4)
            if new_ho > cur_ho + TOL:
                return finish(False, '直近7日の検証で今の係数より明らかに悪い', extra)
        except Exception as e:  # noqa: BLE001
            log('  今の係数の検証に失敗（新しい係数の検証だけで判断）:', e)
    Vall = venue_in1(R)
    Pall = fit(R, Vall)
    if not sane(Pall):
        return finish(False, '全データで求めた係数が不自然', extra)
    keep = (cur or {}).get('P') or {}
    Pall['ex'] = keep.get('ex', -3)
    Pall['oc'] = keep.get('oc', {"tri": 1, "trio": 1.1, "ex": 1.1, "quin": 1.17})
    # 当日情報（展示タイムの2・3着への効き、風・波）の係数は段階Bで過去の実データから決めた値。週1の調整では変えずに引き継ぐ
    # cx（採用された手がかり）・cal（当たる確率の補正）は learn.py が決める
    for k in ('exk', 'dw', 'dv', 'cx', 'cal'):
        if k in keep:
            Pall[k] = keep[k]
    out = {"fitted": today.strftime('%Y-%m-%d'), "through": days[-1], "races": len(R), "days": len(days),
           "check": extra, "P": Pall, "V": {str(k): round(v, 3) for k, v in Vall.items()}}
    json.dump(out, open(out_path, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    return finish(True, '全データで求めた係数に更新', extra)


if __name__ == '__main__':
    import sys
    run(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'))
