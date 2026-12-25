# -*- coding: utf-8 -*-
"""舟券予想ボード: 自分で学ぶ仕組み（段階C）。週1回、tune.py のあとに update_data.py から呼ばれる。

1) 手がかりの候補を1つずつ（毎週1つ、順番に）今の式に足して試す。
   時期をずらした複数の検証期間（各期間の前の60日だけで学習）の「どれでも」はっきり良くなったときだけ採用。
2) すでに採用した手がかりも毎週確かめ直し、外しても悪くならない（効かなくなった）ものは外す。採用は最大 MAX_ON 個。
3) その日の朝に出していた買い目の記録（data/picks/）で、予想した当たる確率と実際の的中率のずれを確かめ、
   偶然では説明できないほどずれていれば補正（P.cal）を直す。
4) 結果と理由を data/params_log.json に書く（アプリの「アプリが学んだこと」に出る）。今の式より悪くなる入れ替えはしない。
係数はアプリの予想の 1着の効き（P.cx）に入る。風・波は P.dw / P.dv（段階Bと同じ形）。
"""
import datetime as dt
import glob
import itertools
import json
import math
import os
import time

import numpy as np
from scipy.optimize import minimize

import cands
import tune

TRAIN_DAYS = 60       # 各検証期間の前に学習に使う日数（tune.MAX_DAYS と同じ考え方）
WIN_DAYS = 14         # 検証期間1つの長さ
N_WIN = 4             # 検証期間の数
MIN_GAIN = 0.0005     # 採用: どの期間でも 3連単の対数損失がこれ以上下がること
MAX_ON = 7            # 同時に採用する手がかりの上限（つまみを少なく保つ）
CAL_DAYS = 28         # 的中確率の補正に必要な記録の日数（1週間だと、荒れない週が続いただけで大きくずれて見える）
CAL_MIN = 300         # 的中確率の点検に必要な「買い」のレース数
DIR = {'北': 0, '北東': 45, '東': 90, '南東': 135, '南': 180, '南西': 225, '西': 270, '北西': 315}
G = [[0], [1], [2, 3], [4, 5]]

# 候補: 名前 → (説明, 係数の数)。アプリ（index.html の cxFeat）と同じ定義
CANDS = {
    'same_br': ('すぐ内側に同じ支部の選手', 1),
    'same_ki': ('すぐ内側に同期（登録期が同じ）の選手', 1),
    'cls': ('級別（A1〜B2）', 1),
    'crs_rate': ('そのコースの2連対率（期別成績）', 1),
    'zen': ('前節の平均着順', 1),
    'boat2': ('ボートの2連率', 1),
    'age': ('年齢', 1),
    'wt': ('体重', 1),
    'wind': ('風（向かい風・追い風）', 4),
    'wave': ('波の高さ', 4),
    'cw': ('自前の展開データ（そのコースでの1着率・直近1年）', 1),
    'st_sd': ('STの安定度（ばらつき）', 1),
    'fcnt': ('F持ち（直近180日のフライング回数）', 1),
    'cur': ('今節の成績（前日までの平均着）', 1),
    'rec': ('最近の調子（直近20走の平均着）', 1),
    'tc': ('今節の展示タイム（前日まで、同じレースの平均との差）', 1),
    'mt': ('そのモーターの展示タイム（直近60日、同じレースの平均との差）', 1),
    'mr': ('モーター実績（直近60日、予想よりどれだけ3着以内に来たか）', 1),
    'yusho1': ('優勝戦の1号艇', 1),
    'jun1': ('準優勝戦の1号艇', 1),
    'kotei1': ('進入固定レースの1号艇', 1),
    'night1': ('ナイターの1号艇', 1),
}
ALL3 = ('mr',)         # 1着だけでなく2着・3着の式にも足す手がかり（係数は P.cs = {名前: [2着, 3着]}）
RT_KEY = {'yusho1': 'y', 'jun1': 'j', 'kotei1': 'k', 'night1': 'n'}
ORDER = list(CANDS)


def _x(R, key, scale=1.0):
    return np.array([[(b.get(key) if b.get(key) is not None else np.nan) for b in r['x']] for r in R], float) / scale


def _neigh_same(R, key):
    out = np.zeros((len(R), 6))
    for n, r in enumerate(R):
        for i in range(1, 6):
            a, b = r['x'][i].get(key), r['x'][i - 1].get(key)
            out[n, i] = 1.0 if a is not None and a == b else 0.0
    return out


def venue_phi(R, P, V):
    """場ごとに、1コースの1着が最も減る風の方角（＝向かい風）"""
    F = tune.feats(R, V)
    p1 = np.exp(tune.lsm(tune.u1(np.array(P['s1']), F)))[:, 0]
    phi = {}
    for j in range(1, 25):
        A, y = [], []
        for n, r in enumerate(R):
            th, ws = DIR.get(r.get('wd')), r.get('ws') or 0
            if r['jcd'] == j and th is not None and ws >= 2:
                A.append([ws * math.cos(math.radians(th)), ws * math.sin(math.radians(th))])
                y.append((r['o'][0] == 0) - p1[n])
        if len(y) >= 80:
            a, b = np.linalg.lstsq(np.array(A), np.array(y), rcond=None)[0]
            phi[j] = math.degrees(math.atan2(-b, -a)) % 360
    return phi


def feat(name, R, phi=None):
    """候補の値（レース数 × 6艇 × 係数の数）。枠番の順。欠けている値は平均（0）扱い"""
    N = len(R)
    if name == 'same_br':
        E = _neigh_same(R, 'br')
    elif name == 'same_ki':
        E = _neigh_same(R, 'ki')
    elif name == 'cls':
        E = tune.dev(_x(R, 'c'))
    elif name == 'crs_rate':
        a = np.array([[(r['x'][i]['cr'][i] if r['x'][i].get('cr') and r['x'][i]['cr'][i] is not None else np.nan) for i in range(6)] for r in R], float)
        E = tune.dev(a / 10)
    elif name == 'zen':
        E = tune.dev(_x(R, 'zen'))
    elif name == 'boat2':
        E = tune.dev(_x(R, 'b2', 10))
    elif name == 'age':
        E = tune.dev(_x(R, 'age', 10))
    elif name == 'wt':
        E = tune.dev(_x(R, 'wt'))
    elif name == 'cw':
        a = np.array([[(math.log(r['x'][i]['cw'][i] / cands.CW_PRIOR[i]) if r['x'][i].get('cw') else np.nan) for i in range(6)] for r in R], float)
        E = tune.dev(a)
    elif name == 'st_sd':
        E = tune.dev(_x(R, 'sd', 0.01))
    elif name == 'fcnt':
        E = tune.dev(_x(R, 'fc'))
    elif name == 'cur':
        E = tune.dev(_x(R, 'cur'))
    elif name in ('tc', 'mt'):
        E = tune.dev(_x(R, name, 0.1))
    elif name == 'mr':
        E = tune.dev(_x(R, 'mr'))
    elif name == 'rec':
        E = tune.dev(_x(R, 'rec'))
    elif name in RT_KEY:
        E = np.zeros((N, 6))
        for n, r in enumerate(R):
            E[n, 0] = (r['x'][0].get('rt') or {}).get(RT_KEY[name], 0)
    elif name in ('wind', 'wave'):
        E3 = np.zeros((N, 6, 4))
        for n, r in enumerate(R):
            if name == 'wind':
                th, ws = DIR.get(r.get('wd')), min(r.get('ws') or 0, 10)
                v = ws * math.cos(math.radians(th - phi[r['jcd']])) if phi and th is not None and r['jcd'] in phi else 0
            else:
                v = min(r.get('wv') or 0, 30) / 10
            for gi, g in enumerate(G):
                for c in g:
                    E3[n, c, gi] = v
        return E3
    else:
        raise KeyError(name)
    return E[:, :, None]


def stack(names, R, phi):
    if not names:
        return np.zeros((len(R), 6, 0))
    return np.concatenate([feat(n, R, phi) for n in names], 2)


def fit_off(R, V, P, E):
    """今の式（P）の上に、候補の項だけを足して係数を求める（1着の効き）"""
    if E.shape[2] == 0:
        return np.zeros(0)
    F = tune.feats(R, V)
    O, ar, _, _ = tune.masks(R)
    b1 = tune.u1(np.array(P['s1']), F)
    f = lambda w: -tune.lsm(b1 + E @ w)[ar, O[:, 0]].mean() + 1e-4 * (w ** 2).sum()
    return minimize(f, np.zeros(E.shape[2]), method='BFGS').x


def fit_st(R, V, P, names):
    """2着・3着にも効かせる手がかり（ALL3）の係数を、今の式の上に求める。{名前: [2着, 3着]}"""
    ns = [n for n in names if n in ALL3]
    if not ns:
        return {}
    F = tune.feats(R, V)
    O, ar, m2, m3 = tune.masks(R)
    E, W = stack(ns, R, None), []
    for T, d, m, c in (('T2', 'd2', m2, 1), ('T3', 'd3', m3, 2)):
        b = tune.ust(P[T], P[d], F, O[:, 0])
        f = lambda w: -tune.lsm(b + E @ w, m)[ar, O[:, c]].mean() + 1e-4 * (w ** 2).sum()
        W.append(minimize(f, np.zeros(len(ns)), method='BFGS').x)
    return {n: [round(float(W[0][i]), 4), round(float(W[1][i]), 4)] for i, n in enumerate(ns)}


def add_st(R, cs):
    """2着・3着の式に足す値（レース数×6艇）を2つ"""
    a = [np.zeros((len(R), 6)), np.zeros((len(R), 6))]
    for n, k in (cs or {}).items():
        x = feat(n, R)[:, :, 0]
        a = [a[0] + k[0] * x, a[1] + k[1] * x]
    return a


def loss(R, V, P, E, w, cs=None):
    s2, s3 = add_st(R, cs)
    F = tune.feats(R, V)
    O, ar, m2, m3 = tune.masks(R)
    u1 = tune.u1(np.array(P['s1']), F) + (E @ w if E.shape[2] else 0)
    a = tune.lsm(u1)[ar, O[:, 0]]
    b = tune.lsm(tune.ust(P['T2'], P['d2'], F, O[:, 0]) + s2, m2)[ar, O[:, 1]]
    c = tune.lsm(tune.ust(P['T3'], P['d3'], F, O[:, 0]) + s3, m3)[ar, O[:, 2]]
    return float(-(a + b + c).mean())


def perm_probs(R, V, P, E, w, cs=None):
    """3連単120通りの確率（レース数×6×6×6、ありえない並びは0）"""
    F = tune.feats(R, V)
    N = len(R)
    s2, s3 = add_st(R, cs)
    u1 = tune.u1(np.array(P['s1']), F) + (E @ w if E.shape[2] else 0)
    p1 = np.exp(tune.lsm(u1))
    out = np.zeros((N, 6, 6, 6))
    for a in range(6):
        win = np.full(N, a)
        m2 = np.ones((N, 6), bool)
        m2[:, a] = False
        p2 = np.exp(tune.lsm(tune.ust(P['T2'], P['d2'], F, win) + s2, m2))
        u3 = tune.ust(P['T3'], P['d3'], F, win) + s3
        for b in range(6):
            if b == a:
                continue
            m3 = m2.copy()
            m3[:, b] = False
            p3 = np.exp(tune.lsm(u3, m3))
            p3[:, [a, b]] = 0
            out[:, a, b, :] = (p1[:, a] * p2[:, b])[:, None] * p3
    return out


TRIO_IDX = [c for c in itertools.combinations(range(6), 3)]


def hits(R, V, P, E, w, cs=None):
    """当たり数: 3連単の上位1・3・5・10点（渾身）、3連単6点、3連複4点。予想の合計も"""
    pp = perm_probs(R, V, P, E, w, cs)
    N = len(R)
    flat = pp.reshape(N, 216)
    order = np.argsort(-flat, axis=1)
    O = np.array([r['o'] for r in R])
    key = O[:, 0] * 36 + O[:, 1] * 6 + O[:, 2]
    rank = np.argmax(order == key[:, None], axis=1)
    tri = np.zeros((N, len(TRIO_IDX)))
    for j, (a, b, c) in enumerate(TRIO_IDX):
        tri[:, j] = sum(pp[:, x, y, z] for x, y, z in itertools.permutations((a, b, c)))
    tord = np.argsort(-tri, axis=1)
    tk = np.array([TRIO_IDX.index(tuple(sorted(o))) for o in O])
    trank = np.argmax(tord == tk[:, None], axis=1)
    ps = np.sort(flat, axis=1)[:, ::-1]
    out = {f'k{n}': int((rank < n).sum()) for n in (1, 3, 5, 10)}
    out.update(t6=int((rank < 6).sum()), f4=int((trank < 4).sum()), n=N,
               pk3=float(ps[:, :3].sum()), pf4=float(np.sort(tri, axis=1)[:, ::-1][:, :4].sum()))
    return out


def windows(days):
    """検証期間。1年分以上あれば季節をずらして（約13週ごと）、足りなければ直近から2週間ずつ"""
    span = (cands._date(days[-1]) - cands._date(days[0])).days
    step = 91 if span >= 365 + TRAIN_DAYS else WIN_DAYS
    out = []
    for k in range(N_WIN):
        end = cands._date(days[-1]) - dt.timedelta(days=k * step)
        start = end - dt.timedelta(days=WIN_DAYS - 1)
        s, e = start.strftime('%Y%m%d'), end.strftime('%Y%m%d')
        tr = [d for d in days if d < s][-TRAIN_DAYS:]
        if len(tr) >= TRAIN_DAYS * 0.6:
            out.append((s, e, tr))
    return out


def judge(R, names_list, log, P_now=None, hit=None):
    """名前の組ごとに、各検証期間の損失を返す {組: [損失,...]}"""
    days = sorted({r['d'] for r in R})
    res = {k: [] for k in names_list}
    for s, e, tr in windows(days):
        trs = set(tr)
        TR = [r for r in R if r['d'] in trs]
        TE = [r for r in R if s <= r['d'] <= e]
        if len(TE) < 300:
            continue
        V = tune.venue_in1(TR)
        P = tune.fit(TR, V)
        phi = venue_phi(TR, P, V)
        for names in names_list:
            w = fit_off(TR, V, P, stack(list(names), TR, phi))
            cs = fit_st(TR, V, P, names)
            res[names].append(loss(TE, V, P, stack(list(names), TE, phi), w, cs))
            if hit is not None:
                hit.setdefault(names, []).append(hits(TE, V, P, stack(list(names), TE, phi), w, cs))
        log(f'  検証期間 {s}〜{e}: 学習 {len(TR)}R・検証 {len(TE)}R')
    return res


def _load(path, dflt):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return dflt


def _dump(path, x):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(x, f, ensure_ascii=False, separators=(',', ':'))


def calibrate(data_dir, P, log):
    """本番の記録（data/picks）で、予想した当たる確率と実際の的中率のずれを確かめる"""
    cal = dict(P.get('cal') or {'hit': 1, 'man': 1})
    msgs = []
    recs = []
    nd = 0
    for f in sorted(glob.glob(os.path.join(data_dir, 'picks', '2*.json')))[-56:]:
        x = _load(f, None)
        if x:
            nd += any(r[6] and r[6][1] > 0 for r in x.get('r', []))
            recs += [r for r in x.get('r', []) if r[6] and r[6][1] > 0]
    for ix, key, lab in ((4, 'hit', '的中重視'), (5, 'man', '万舟重視')):
        a = [r for r in recs if r[ix] and r[ix][0]]
        if len(a) < CAL_MIN:
            msgs.append(f'{lab}: 記録が{len(a)}レースで、確かめるには{CAL_MIN}レース必要（補正なし）')
            continue
        pa = np.array([r[ix][1] for r in a])
        hit = np.array([1.0 if r[6][0] in r[ix][2] else 0.0 for r in a])
        exp, act, sd = pa.sum(), hit.sum(), math.sqrt((pa * (1 - pa)).sum())
        z = (act - exp) / max(sd, 1e-9)
        line = f'{lab}: 予想 {exp / len(a) * 100:.1f}% → 実際 {act / len(a) * 100:.1f}%（{len(a)}レース）'
        if abs(z) > 2 and nd < CAL_DAYS:
            msgs.append(line + f'、ずれはあるが記録がまだ{nd}日分（{CAL_DAYS}日たまるまで補正しない）')
        elif abs(z) > 2:
            k = float(np.clip(cal.get(key, 1) * act / exp, .8, 1.25))
            msgs.append(line + f'、ずれが大きいので確率の補正を {cal.get(key, 1):.2f}→{k:.2f} に')
            cal[key] = round(k, 3)
        else:
            msgs.append(line + '、ずれは偶然の範囲（補正なし）')
    # 渾身（3連単の上位3点）と本線（3連複の上位4点）: record.js の [7] を使う。予想の合計と実際の当たり数
    for key, lab, get in (('k', '渾身3点', lambda r: (sum(p for _, p in r[7]['t'][:3]), r[6][0] in [k for k, _ in r[7]['t'][:3]])),
                          ('f', '本線（3連複4点）', lambda r: (sum(p for _, p in r[7]['f'][:4]), ''.join(sorted(r[6][0])) in [''.join(sorted(k)) for k, _ in r[7]['f'][:4]]))):
        a = [get(r) for r in recs if len(r) > 7 and isinstance(r[7], dict) and r[7].get('t')]
        if len(a) < CAL_MIN:
            msgs.append(f'{lab}: 記録が{len(a)}レースで、確かめるには{CAL_MIN}レース必要（補正なし）')
            continue
        pa = np.array([min(x[0], .999) for x in a])
        exp, act, sd = pa.sum(), float(sum(1 for x in a if x[1])), math.sqrt((pa * (1 - pa)).sum())
        z = (act - exp) / max(sd, 1e-9)
        line = f'{lab}: 予想 {exp / len(a) * 100:.1f}% → 実際 {act / len(a) * 100:.1f}%（{len(a)}レース）'
        if abs(z) > 2 and nd < CAL_DAYS:
            msgs.append(line + f'、ずれはあるが記録がまだ{nd}日分（{CAL_DAYS}日たまるまで補正しない）')
        elif abs(z) > 2:
            k = float(np.clip(cal.get(key, 1) * act / exp, .8, 1.25))
            msgs.append(line + f'、ずれが大きいので確率の補正を {cal.get(key, 1):.2f}→{k:.2f} に')
            cal[key] = round(k, 3)
        else:
            msgs.append(line + '、ずれは偶然の範囲（補正なし）')
    return cal, msgs


def run(data_dir, today=None, log=print, try_all=False, only=None):
    t0 = time.time()
    today = today or dt.date.today()
    pp = os.path.join(data_dir, 'params.json')
    lp = os.path.join(data_dir, 'params_log.json')
    sp = os.path.join(data_dir, 'learn_state.json')
    cur = _load(pp, None)
    if not cur or not cur.get('P'):
        log('自動の学習: 係数ファイルが無いので見送り')
        return
    P = cur['P']
    st = _load(sp, {'next': 0, 'on': []})
    on = [n for n in st.get('on', []) if n in CANDS]
    R = cands.rows(data_dir, days=365 + TRAIN_DAYS + 7)
    log(f'自動の学習: {len(R)}レースを読み込み（{time.time() - t0:.0f}秒）')
    entries = []

    # 1) 試す候補（毎週1つ。try_all なら全部）
    todo = [n for n in ORDER if n not in on] if try_all else []
    if not try_all:
        free = [n for n in ORDER if n not in on]
        if free:
            i = st.get('next', 0) % len(ORDER)
            while ORDER[i] in on:
                i = (i + 1) % len(ORDER)
            todo = [ORDER[i]]
            st['next'] = (i + 1) % len(ORDER)
    if only:                                             # 指定した候補だけを試す（手元での確認用）
        todo = [n for n in only if n not in on]
    base = tuple(on)
    sets = [base] + [base + (c,) for c in todo] + [tuple(x for x in on if x != a) for a in on]
    sets = list(dict.fromkeys(sets))
    res = judge(R, sets, log)
    L0 = res[base]
    nwin = len(L0)
    if nwin < 2:
        log('自動の学習: 検証期間が足りないので見送り')
        return
    fmt = lambda a: '・'.join(f'{x:+.4f}' for x in a)

    # 2) 採用済みの確かめ直し（外しても悪くならないなら外す）
    for a in list(on):
        L = res[tuple(x for x in on if x != a)]
        worse = [l - b for l, b in zip(L, L0)]          # 外したときの悪化（＋なら効いている）
        if sum(1 for x in worse if x > 0.0002) * 2 <= nwin:
            on.remove(a)
            entries.append(dict(cand=a, adopted=False, why=f'{CANDS[a][0]} → 外しても悪くならなくなったので外した（外したときの差 {fmt(worse)}）'))
    # 3) 新しい候補
    for c in todo:
        L = res[base + (c,)]
        gain = [b - l for l, b in zip(L, L0)]            # ＋なら良くなった
        if all(g >= MIN_GAIN for g in gain) and len(on) < MAX_ON:
            on.append(c)
            entries.append(dict(cand=c, adopted=True, why=f'{CANDS[c][0]} → {nwin}期間のどれでも良くなった（{fmt(gain)}）ので採用'))
        elif all(g >= MIN_GAIN for g in gain):
            entries.append(dict(cand=c, adopted=False, why=f'{CANDS[c][0]} → 良くなったが、採用の上限{MAX_ON}個に達しているので見送り'))
        else:
            n_ok = sum(1 for g in gain if g >= MIN_GAIN)
            entries.append(dict(cand=c, adopted=False, why=f'{CANDS[c][0]} → はっきり良くなったのは{nwin}期間中{n_ok}期間だけ（{fmt(gain)}）なので見送り'))

    # 4) 採用した手がかりの係数を、直近の学習期間で今の式の上に求める
    days = sorted({r['d'] for r in R})
    TR = [r for r in R if r['d'] in set(days[-TRAIN_DAYS:])]
    V = {int(k): v for k, v in cur['V'].items()}
    phi = venue_phi(TR, P, V)
    w = fit_off(TR, V, P, stack(on, TR, phi))
    newP = dict(P)
    # stack の並びは on の順。1つの数の手がかりは cx に、風・波は dw / dv に入れる
    pos, newP['dw'], newP['dv'] = 0, [0, 0, 0, 0], [0, 0, 0, 0]
    cx = {}
    for n in on:
        k = CANDS[n][1]
        if k == 1:
            cx[n] = round(float(w[pos]), 4)
        else:
            newP['dw' if n == 'wind' else 'dv'] = [round(float(x), 4) for x in w[pos:pos + k]]
        pos += k
    newP['cx'] = cx
    newP['cs'] = fit_st(TR, V, P, on)
    # 今の式より悪くならないか（直近の検証期間で、今の係数と比べる）
    s, e, _ = windows(days)[0]
    TE = [r for r in R if s <= r['d'] <= e]
    old_on = [n for n in st.get('on', []) if n in CANDS]
    def w_of(PP, names):
        out = []
        for n in names:
            if CANDS[n][1] == 1:
                out.append((PP.get('cx') or {}).get(n, 0))
            else:
                out += list(PP.get('dw' if n == 'wind' else 'dv') or [0, 0, 0, 0])
        return np.array(out, float)
    l_old = loss(TE, V, P, stack(old_on, TE, phi), w_of(P, old_on), P.get('cs'))
    l_new = loss(TE, V, newP, stack(on, TE, phi), w_of(newP, on), newP['cs'])
    if l_new > l_old + 1e-4:
        entries.append(dict(cand=None, adopted=False, why=f'入れ替えると直近の期間で今の式より悪くなる（{l_old:.4f}→{l_new:.4f}）ので、今の式のまま'))
        on, newP = old_on, dict(P)

    # 5) 当たる確率のずれの点検
    cal, msgs = calibrate(data_dir, newP, log)
    newP['cal'] = cal
    entries.append(dict(cand='cal', adopted=cal != (P.get('cal') or {'hit': 1, 'man': 1}), why='当たる確率の点検: ' + ' ／ '.join(msgs)))

    cur['P'] = newP
    cur['learned'] = today.strftime('%Y-%m-%d')
    _dump(pp, cur)
    st['on'] = on
    st['last'] = today.strftime('%Y-%m-%d')
    st['windows'] = [[s, e] for s, e, _ in windows(days)]
    _dump(sp, st)
    lg = _load(lp, [])
    for x in entries:
        x.update(date=today.strftime('%Y-%m-%d'), kind='learn')
        log('自動の学習:', '採用' if x['adopted'] else '見送り', '-', x['why'])
    _dump(lp, (lg + entries)[-80:])
    log(f'自動の学習: 終了（{time.time() - t0:.0f}秒）。採用中: {", ".join(CANDS[n][0] for n in on) or "なし"}')
    return entries


if __name__ == '__main__':
    import sys
    run(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'),
        try_all='--all' in sys.argv, only=[a[7:] for a in sys.argv if a.startswith('--only=')] or None)
