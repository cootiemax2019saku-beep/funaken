# -*- coding: utf-8 -*-
"""舟券予想ボード: 回収ねらい（期待値の高い目だけを買う）。CLAUDE.md §23

python roi.py pick    毎日。今日・明日のレースの「買い／見送り」と買い目を data/roi/today.json に書く
python roi.py fit     週1回。式を最新の結果で作り直し、買う条件（券種・期待値の下限）を見直す

しくみ（すべてレース前日までの情報だけ）
 1) 当たる確率の式（win）と、払戻から逆算した「世間の評価」の式（pub）を、直近400日で学習
 2) 2つを混ぜ、さらに「予想よりどれだけ上に来たか」のモーター実績（60日）・選手実績（365日）を足して確率にする
 3) 払戻を推定し、期待値 = 確率 × 推定払戻 が下限以上の目だけ買う
"""
import datetime as dt
import glob
import itertools
import json
import os
import sys
import time
import warnings

import numpy as np

import cands

warnings.filterwarnings('ignore')
ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data')
RDIR = os.path.join(DATA, 'roi')
FIT_DAYS = 400
HOLD_DAYS = 14
TOL = 0.01                       # 検証で今の式よりこれ以上悪ければ入れ替えない
TYPES = [('tri', '3連単'), ('trio', '3連複'), ('ex', '2連単'), ('quin', '2連複')]
USE = ['quin', 'trio', 'ex']     # 3連単は検証で100%を安定して超えなかったので使わない
BANDS = [1.0, 1.03, 1.05, 1.1]   # 期待値の下限の候補
TARGET = 1.03                    # 見直し: 直近12か月の回収率がこれ以上になる最も低い下限を使う
MIN_PTS = 500

CWP = np.array([.55, .14, .12, .11, .055, .025])
LANEX = ['w', 'c', 'st', 'cur', 'cw', 'm', 'a1', 'tc']
S2 = ['w', 'l', 'm', 'st', 'c', 'cur', 'cw', 'tc', 'mt', 'age', 'a1', 'rec']
PERM = np.array(list(itertools.permutations(range(6), 3)))
TRIO = list(itertools.combinations(range(6), 3))
EXA = list(itertools.permutations(range(6), 2))
QUI = list(itertools.combinations(range(6), 2))
_PI = {tuple(p): i for i, p in enumerate(PERM.tolist())}
GRP = [None,
       [[_PI[p] for p in itertools.permutations(t)] for t in TRIO],
       [[_PI[e + (c,)] for c in range(6) if c not in e] for e in EXA],
       [[_PI[e + (c,)] for e in (q, (q[1], q[0])) for c in range(6) if c not in e] for q in QUI]]
COMBO = [PERM, np.array(TRIO), np.array(EXA), np.array(QUI)]


def _load(p, d=None):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def _dump(p, x):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(x, f, ensure_ascii=False, separators=(',', ':'))


def _ord(s):
    return dt.date(int(s[:4]), int(s[4:6]), int(s[6:])).toordinal()


# ---------------------------------------------------------------- データ
def load_rows(days, A, need_result):
    """days の出走表（＋結果）。A は cands.appearances"""
    out = []
    for d in days:
        h = _load(os.path.join(DATA, 'history', d + '.json'))
        x = _load(os.path.join(DATA, 'history_ex', d + '.json')) or {'r': []}
        if not h:
            continue
        X = {(r[0], r[1]): r for r in x['r']}
        for r in h['r']:
            if not r[3] or len(r[3]) != 6:
                continue
            res, o = r[4] or {}, None
            try:
                o = [int(c) - 1 for c in res['t3'].split('-')]
                o = o if len(set(o)) == 3 else None
            except (KeyError, ValueError):
                pass
            if need_result and not o:
                continue
            regs = [b[4] if len(b) > 4 else None for b in r[3]]
            xr = X.get((r[0], r[1]))
            xb = (xr[4] if xr and xr[4] else []) + [None] * 6
            out.append(dict(d=d, jcd=r[0], no=r[1], b=[b[:4] for b in r[3]], o=o, reg=regs, close=r[2] or '',
                            mot=[(q[6] or 0) if q and len(q) > 6 else 0 for q in xb[:6]],
                            nt2=[q[4] if q and len(q) > 5 else None for q in xb[:6]],
                            pay=[res.get(k) or 0 for k in ('p3', 'pf3', 'p2', 'pf2')],
                            x=[cands.boat_extra(DATA, d, r[0], regs[i], xb[i], A,
                                                cands.race_type(xr[2] if xr else '', r[2]) if i == 0 else None) for i in range(6)]))
    return out


def nz(a):
    a = a - np.nanmean(a, 1, keepdims=True)
    a[~np.isfinite(a)] = 0
    return a


def build(R):
    N = len(R)
    B = np.array([[[x if x is not None else np.nan for x in b] for b in r['b']] for r in R], float)
    w, l, m, st = (B[:, :, i].copy() for i in range(4))
    for a in (w, l, m, st):
        a[a <= 0] = np.nan
    l = np.where(np.isnan(l), w, l)

    def g(k, s=1.):
        return np.array([[(b.get(k) if b.get(k) is not None else np.nan) for b in r['x']] for r in R], float) / s
    slit = np.zeros((N, 6))
    for i in range(6):
        ref = np.nanmean(st[:, 1:4], 1) if i == 0 else np.nanmean(st[:, :i], 1)
        s = ref - st[:, i]
        s[np.isnan(s)] = 0
        slit[:, i] = np.clip(s, -.1, .1)
    wl = np.clip(st[:, 1] - st[:, 2], 0, .1)
    wl[np.isnan(wl)] = 0
    cr = np.array([[(r['x'][i]['cr'][i] if r['x'][i].get('cr') and r['x'][i]['cr'][i] is not None else np.nan) for i in range(6)] for r in R], float) / 10
    cw = np.array([[(np.log(r['x'][i]['cw'][i] / CWP[i]) if r['x'][i].get('cw') else np.nan) for i in range(6)] for r in R], float)
    nt = np.array([[x if x is not None else np.nan for x in r['nt2']] for r in R], float) / 10
    F = dict(w=nz(w), l=nz(l), m=nz(m) / 10, st=nz(st) * 20, slit=slit * 20, c=nz(g('c')), a1=nz((g('c') == 3) * 1.),
             age=nz(g('age', 10)), cur=nz(g('cur')), tc=nz(g('tc', .1)), mt=nz(g('mt', .1)), zen=nz(g('zen')), rec=nz(g('rec')),
             b2=nz(g('b2', 10)), cr=nz(cr), cw=nz(cw), wt=nz(g('wt', 5)), nt=nz(nt), fc=nz(g('fc')))
    names = list(F)
    return dict(X=np.stack([F[k] for k in names], 2).astype(np.float32), names=names, wall=wl * 20,
                jcd=np.array([r['jcd'] for r in R]),
                rt=np.array([[(r['x'][0].get('rt') or {}).get(k, 0) for k in 'yjkn'] for r in R], float),
                wabs=np.nan_to_num(np.nanmean(w, 1), nan=5) - 5.2, wsd=np.nan_to_num(np.nanstd(w, 1), nan=1) - 1,
                O=np.array([r['o'] or [0, 1, 2] for r in R]), pay=np.array([r['pay'] for r in R], float),
                d=np.array([_ord(r['d']) for r in R]))


def design(D, idx):
    X = D['X'][idx]
    n, nm, I = len(idx), D['names'], np.eye(6, dtype=np.float32)
    E = np.zeros((n, 6, 2), np.float32)
    wl = D['wall'][idx]
    E[:, 0, 0], E[:, 2, 1], E[:, 3, 1] = -wl, wl, wl
    L = [X, np.broadcast_to(I[1:].T, (n, 6, 5)), E]
    for k in LANEX:
        L.append(X[:, :, nm.index(k), None] * I[None, :, 1:])
    L.append(X[:, 0, nm.index('w')][:, None, None] * I[None, :, 1:])
    for v in (D['wabs'][idx], D['wsd'][idx], *D['rt'][idx].T):
        L.append(v[:, None, None] * I[None, :, 1:])
    J = np.zeros((n, 6, 72), np.float32)
    for q in range(3):
        J[np.arange(n), q, (D['jcd'][idx] - 1) * 3 + q] = 1
    L.append(J)
    return np.concatenate([np.asarray(a, np.float32) for a in L], 2)


def lsm(u, mask=None):
    if mask is not None:
        u = np.where(mask, u, -1e9)
    m = u.max(-1, keepdims=True)
    return u - m - np.log(np.exp(u - m).sum(-1, keepdims=True))


# ---------------------------------------------------------------- 学習
def fit(D, idx, mode, it=200, lam=3e-4, x0=None):
    """win: 着順で学習。pub: 3連単の払戻から世間の評価を逆算"""
    from scipy.optimize import minimize
    X = design(D, idx)
    n, K, O = len(idx), X.shape[2], D['O'][idx]
    ar = np.arange(n)
    Z = D['X'][idx][:, :, [D['names'].index(k) for k in S2]]
    q = len(S2)
    m2 = np.ones((n, 6), bool)
    m2[ar, O[:, 0]] = False
    m3 = m2.copy()
    m3[ar, O[:, 1]] = False
    pr = O[:, 0] * 6 + O[:, 1]
    opt = dict(maxiter=it)
    if mode == 'win':
        def f1(p):
            l = lsm(X @ p.astype(np.float32))
            e = np.exp(l)
            e[ar, O[:, 0]] -= 1
            return -l[ar, O[:, 0]].mean() + lam * (p ** 2).sum(), np.tensordot(e, X, ((0, 1), (0, 1))) / n + 2 * lam * p
        p1 = minimize(f1, np.zeros(K) if x0 is None else x0['p1'], jac=True, method='L-BFGS-B', options=opt).x

        def fs(mask, col, idt, nr, a, b):
            def f(p):
                T, d = p[:nr * 6].reshape(nr, 6), p[nr * 6:]
                l = lsm(T[idt] + Z @ d, mask)
                e = np.exp(l)
                e[~mask] = 0
                e[ar, O[:, col]] -= 1
                G = np.zeros((nr, 6))
                np.add.at(G, idt, e)
                return (-l[ar, O[:, col]].mean() + 1e-4 * (T ** 2).sum() * (6 / nr) + 1e-4 * (d ** 2).sum(),
                        np.r_[(G / n + 2e-4 * T * (6 / nr)).ravel(), np.tensordot(e, Z, ((0, 1), (0, 1))) / n + 2e-4 * d])
            s = np.zeros(nr * 6 + q) if x0 is None else np.r_[np.ravel(x0[a]), x0[b]]
            p = minimize(f, s, jac=True, method='L-BFGS-B', options=opt).x
            return p[:nr * 6].reshape(nr, 6), p[nr * 6:]
        T2, d2 = fs(m2, 1, O[:, 0], 6, 'T2', 'd2')
        T3, d3 = fs(m3, 2, pr, 36, 'T3', 'd3')
        return dict(p1=p1, T2=T2, d2=d2, T3=T3, d3=d3, c=0.)
    lo = np.log(np.maximum(D['pay'][idx, 0], 100) / 100)
    ok = (D['pay'][idx, 0] >= 100) * 1.
    cs = np.cumsum([0, K, 36, q, 216, q, 1])

    def f(p):
        P = [p[cs[i]:cs[i + 1]] for i in range(6)]
        l1 = lsm(X @ P[0].astype(np.float32))
        l2 = lsm(P[1].reshape(6, 6)[O[:, 0]] + Z @ P[2], m2)
        l3 = lsm(P[3].reshape(36, 6)[pr] + Z @ P[4], m3)
        r = (lo - P[5][0] + l1[ar, O[:, 0]] + l2[ar, O[:, 1]] + l3[ar, O[:, 2]]) * ok
        dl, a = 1.2, np.abs(r)
        L = np.where(a < dl, r * r, 2 * dl * a - dl * dl).mean()
        g = np.where(a < dl, 2 * r, 2 * dl * np.sign(r)) / n
        G = []
        for l, mk, col in ((l1, None, 0), (l2, m2, 1), (l3, m3, 2)):
            e = -np.exp(l)
            if mk is not None:
                e[~mk] = 0
            e[ar, O[:, col]] += 1
            G.append(e * g[:, None])
        t2, t3 = np.zeros((6, 6)), np.zeros((36, 6))
        np.add.at(t2, O[:, 0], G[1])
        np.add.at(t3, pr, G[2])
        reg = p * lam
        reg[-1] = 0
        reg[cs[3]:cs[4]] *= .3
        td = lambda a, b: np.tensordot(a, b, ((0, 1), (0, 1)))
        return L + (p * reg).sum(), np.r_[td(G[0], X), t2.ravel(), td(G[1], Z), t3.ravel(), td(G[2], Z), -g.sum()] + 2 * reg
    s = np.zeros(cs[-1]) if x0 is None else np.r_[x0['p1'], np.ravel(x0['T2']), x0['d2'], np.ravel(x0['T3']), x0['d3'], x0['c']]
    p = minimize(f, s, jac=True, method='L-BFGS-B', options=opt).x
    P = [p[cs[i]:cs[i + 1]] for i in range(6)]
    return dict(p1=P[0], T2=P[1].reshape(6, 6), d2=P[2], T3=P[3].reshape(36, 6), d3=P[4], c=float(P[5][0]))


def probs(D, idx, M):
    """3連単120通りの確率（PERM の順）"""
    M = {k: np.asarray(v, float) for k, v in M.items()}
    X, n = design(D, idx), len(idx)
    Z = D['X'][idx][:, :, [D['names'].index(k) for k in S2]]
    p1 = np.exp(lsm(X @ M['p1'].astype(np.float32)))
    z2, z3, c = Z @ M['d2'], Z @ M['d3'], np.arange(6)
    out = np.zeros((n, 6, 6, 6))
    for a in range(6):
        k = c != a
        p2 = np.exp(lsm(M['T2'][a] + z2, np.broadcast_to(k, (n, 6))))
        for b in range(6):
            if b == a:
                continue
            kk = k & (c != b)
            p3 = np.exp(lsm(M['T3'][a * 6 + b] + z3, np.broadcast_to(kk, (n, 6))))
            p3[:, ~kk] = 0
            out[:, a, b] = (p1[:, a] * p2[:, b])[:, None] * p3
    return out[:, PERM[:, 0], PERM[:, 1], PERM[:, 2]]


def in3(P):
    """艇ごとの3着以内の確率"""
    return np.stack([P[:, (PERM == a).any(1)].sum(1) for a in range(6)], 1)


# ---------------------------------------------------------------- モーター・選手の「予想より上」
class Resid:
    """(実際に3着以内だったか − 予想の確率) を、モーターごと60日・選手ごと365日で平均（少ないときは0へ寄せる）"""

    def __init__(self, upto):
        self.m, self.r = {}, {}
        for f in sorted(glob.glob(os.path.join(RDIR, 'p3', '2*.json'))):
            d = os.path.basename(f)[:8]
            if d >= upto or _ord(d) < _ord(upto) - 366:
                continue
            h, x = _load(os.path.join(DATA, 'history', d + '.json')), _load(os.path.join(DATA, 'history_ex', d + '.json')) or {'r': []}
            if not h:
                continue
            H = {(q[0], q[1]): q for q in h['r']}
            X = {(q[0], q[1]): q for q in x['r']}
            for j, no, p in _load(f, []):
                q = H.get((j, no))
                if not q or not q[4] or not q[4].get('t3'):
                    continue
                top = {int(c) - 1 for c in q[4]['t3'].split('-') if c.isdigit()}
                if len(top) != 3:
                    continue
                xb = (X[(j, no)][4] or []) if (j, no) in X else []
                for i in range(6):
                    v = (i in top) - p[i] / 1000
                    reg = q[3][i][4] if len(q[3][i]) > 4 else None
                    mot = xb[i][6] if i < len(xb) and xb[i] and len(xb[i]) > 6 else None
                    if reg:
                        self.r.setdefault(reg, []).append((_ord(d), v))
                    if mot:
                        self.m.setdefault((j, mot), []).append((_ord(d), v))

    @staticmethod
    def _avg(L, d, days, k):
        v = [x for t, x in L or [] if d - days <= t < d]
        return sum(v) / (len(v) + k)

    def feats(self, R):
        a = np.array([[self._avg(self.m.get((r['jcd'], r['mot'][i])), _ord(r['d']), 60, 15) for i in range(6)] for r in R])
        b = np.array([[self._avg(self.r.get(r['reg'][i]), _ord(r['d']), 365, 20) for i in range(6)] for r in R])
        return a - a.mean(1, keepdims=True), b - b.mean(1, keepdims=True)


def pay_x(lq, lp, fm, fr, t):
    C = COMBO[t]
    av = lambda f: np.mean([f[:, C[:, i]] for i in range(C.shape[1])], 0)
    return np.stack([np.ones_like(lq), lq, lq * lq, lq ** 3, lp, lp * lq, av(fm), av(fr)], 2)


def expect(P, Q, c, fm, fr, S):
    """券種ごとに (確率, 推定払戻[倍])"""
    ex = lambda f: f[:, PERM[:, 0]] + .7 * f[:, PERM[:, 1]] + .5 * f[:, PERM[:, 2]]
    w = S['mix']
    U = w[0] * np.log(np.maximum(P, 1e-9)) + w[1] * np.log(Q) + w[2] * ex(fm) + w[3] * ex(fr)
    PS = np.exp(lsm(U))
    out = []
    for t in range(4):
        p = PS if t == 0 else np.stack([PS[:, g].sum(1) for g in GRP[t]], 1)
        q = Q if t == 0 else np.stack([Q[:, g].sum(1) for g in GRP[t]], 1)
        lq = -np.log(q) + (c if t == 0 else 0)
        y = S['pay'][t]
        h = pay_x(lq, np.log(p), fm, fr, t) @ np.array(y['c'])
        out.append((p, np.exp(h) * np.interp(h, y['x'], y['g'])))
    return out


# ---------------------------------------------------------------- 毎日
def pick(log=print):
    t0 = time.time()
    M = _load(os.path.join(RDIR, 'model.json'))
    races = _load(os.path.join(DATA, 'races.json'), {'days': []})
    days = [d['date'] for d in races['days']]
    today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).strftime('%Y%m%d')
    if not M or not days:
        log('回収ねらい: 式か出走表が無いので何もしない')
        return
    A = cands.appearances(DATA, days=400)
    R = load_rows(days, A, False)
    if not R:
        log('回収ねらい: 出走表が無い')
        return
    D = build(R)
    ix = np.arange(len(R))
    P, Q = probs(D, ix, M['win']), probs(D, ix, M['pub'])
    fm, fr = Resid(max(days)).feats(R)
    E = expect(P, Q, M['pub']['c'], fm, fr, M['mix'])
    I3 = in3(P)
    rule = M['rule']
    old = _load(os.path.join(RDIR, 'today.json'), {}) or {}
    out = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='minutes'), 'rule': rule, 'fitted': M['fitted'], 'days': {}}
    for d in days:
        # 当日分は最初に出した買い目を変えない（あとから良く見せない）。明日分は暫定
        keep = (old.get('days') or {}).get(d, {}) if d == today and (old.get('fixed') or '') == d else {}
        Z = dict(keep)
        for n, r in enumerate(R):
            k = f"{r['jcd']}-{r['no']}"
            if r['d'] != d or k in Z:
                continue
            L = []
            for t, (key, _) in enumerate(TYPES):
                if key not in USE:
                    continue
                p, y = E[t][0][n], E[t][1][n]
                for j in np.where(p * y >= .9)[0]:
                    ev = float(p[j] * y[j])
                    buy = 1 if key in rule['types'] and ev >= rule['th'] else 0
                    L.append([key, ''.join(str(c + 1) for c in COMBO[t][j]), round(float(p[j]), 4), round(float(y[j]), 1), round(ev, 3), buy])
            L.sort(key=lambda a: (-a[5], -a[4]))
            nb = sum(a[5] for a in L)
            Z[k] = [a for a in L if a[4] >= 1.0 or a[5]] or L[:1]     # 見送りのときは、いちばん近い目を1つだけ参考に
            if not nb and len(Z[k]) > 3:
                Z[k] = Z[k][:3]
        out['days'][d] = Z
        fp = os.path.join(RDIR, 'p3', d + '.json')
        if d == today and not os.path.exists(fp):
            _dump(fp, [[r['jcd'], r['no'], [int(round(v * 1000)) for v in I3[n]]] for n, r in enumerate(R) if r['d'] == d])
    if today in days:
        out['fixed'] = today
    _dump(os.path.join(RDIR, 'today.json'), out)
    nb = {d: sum(1 for v in z.values() if any(a[5] for a in v)) for d, z in out['days'].items()}
    log('回収ねらい:', {d: f'{nb[d]}/{len(z)}レース買い' for d, z in out['days'].items()}, f'{time.time() - t0:.0f}秒')


# ---------------------------------------------------------------- 週1回
def review(led, rule):
    """直近12か月の記録（検証＋本番）で、買う券種と期待値の下限を決め直す。led={月:{券種:{下限:[点,的中,払戻]}}}"""
    mons = sorted(led)[-12:]

    def tot(ts, th):
        s = np.zeros(3)
        for m in mons:
            for t in ts:
                for b, v in led[m].get(t, {}).items():
                    if float(b) >= th - 1e-9:
                        s += v
        return s
    msgs, types = [], []
    for k, nm in TYPES:
        if k not in USE:
            continue
        n, h, r = tot([k], 1.03)
        ok = n < 200 or r / n >= .95
        msgs.append(f'{nm} {r / max(n, 1) * 100:.0f}%（{int(n)}点・的中{int(h)}）{"" if ok else "→外す"}')
        if ok:
            types.append(k)
    th = None
    for b in BANDS:
        n, h, r = tot(types, b) if types else (0, 0, 0)
        if n >= MIN_PTS and r / n >= TARGET:
            th = b
            break
    n, h, r = tot(types or USE, th or 1.05)
    new = dict(types=types or list(USE), th=th or 1.05, ok=1 if th else 0,
               base=[int(n), int(h), round(float(r / max(n, 1)) * 100, 1), mons[0] if mons else '', mons[-1] if mons else ''])
    why = '回収ねらいの見直し（直近12か月、期待値1.03以上）: ' + '・'.join(msgs)
    why += f'。期待値{new["th"]:g}以上を買う' if th else '。回収率103%以上の条件が見つからないので、参考表示にする'
    return new, why


def ledger_live(led):
    """本番の記録（data/picks の [9]・[10]）を月ごとに足す。二重に数えないよう、本番の月は毎回作り直す"""
    live = {}
    for f in sorted(glob.glob(os.path.join(DATA, 'picks', '2*.json'))):
        x = _load(f) or {}
        for r in x.get('r', []):
            if len(r) < 11 or not isinstance(r[9], list) or not r[10] or not r[6]:
                continue
            key = r[6][0]
            win = {'trio': (''.join(sorted(key)), r[10][0]), 'ex': (key[:2], r[10][1]), 'quin': (''.join(sorted(key[:2])), r[10][2])}
            for t, c, p, y, ev, buy in r[9]:
                if ev < 1 or not win[t][1]:
                    continue
                b = str(max(z for z in BANDS if z <= ev))
                v = live.setdefault('L' + x['d'][:6], {}).setdefault(t, {}).setdefault(b, [0, 0, 0])
                hit = c == win[t][0]
                v[0] += 1
                v[1] += int(hit)
                v[2] = round(v[2] + (win[t][1] / 100 if hit else 0), 2)
    out = {m: json.loads(json.dumps(v)) for m, v in led.items()}
    for m, z in live.items():
        q = out.setdefault(m[1:], {})
        for t, bs in z.items():
            for b, v in bs.items():
                w = q.setdefault(t, {}).setdefault(b, [0, 0, 0])
                for i in range(3):
                    w[i] = round(w[i] + v[i], 2)
    return out


def jr(M):
    return {k: (np.round(np.asarray(v, float), 5).tolist()) for k, v in M.items()}


def refit(log=print):
    t0 = time.time()
    fp = os.path.join(RDIR, 'model.json')
    M = _load(fp)
    today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).date()
    days = [os.path.basename(f)[:8] for f in sorted(glob.glob(os.path.join(DATA, 'history', '2*.json')))]
    days = [d for d in days if d < today.strftime('%Y%m%d')][-FIT_DAYS:]
    D = build(load_rows(days, cands.appearances(DATA, days=FIT_DAYS + 400), True))
    log(f'回収ねらいの学習: {len(D["d"])}レース {time.time() - t0:.0f}秒')
    cut = _ord(days[-HOLD_DAYS])
    tr, te = np.where(D['d'] < cut)[0], np.where(D['d'] >= cut)[0]
    w = np.array([_PI[tuple(o)] for o in D['O'][te].tolist()])
    ar = np.arange(len(te))

    def score(A, B):
        ok = D['pay'][te, 0] >= 100
        q = -np.log(probs(D, te, B)[ar, w]) + float(B['c'])
        return (float(-np.log(probs(D, te, A)[ar, w]).mean()), float(np.abs(np.log(np.maximum(D['pay'][te, 0], 100) / 100) - q)[ok].mean()))
    # 直近14日を除いて学習した式を、直近14日で今の式と比べる
    W, B = fit(D, tr, 'win', x0=M['win'], it=80), fit(D, tr, 'pub', x0=M['pub'], it=60)
    new, cur = score(W, B), score(M['win'], M['pub'])
    ok = new[0] <= cur[0] + TOL and new[1] <= cur[1] + TOL
    why = f'回収ねらいの式: 直近{HOLD_DAYS}日の確かめで 当たりのずれ {cur[0]:.4f}→{new[0]:.4f}・払戻のずれ {cur[1]:.4f}→{new[1]:.4f}'
    if ok:
        al = np.arange(len(D['d']))
        M['win'], M['pub'] = jr(fit(D, al, 'win', x0=W, it=40)), jr(fit(D, al, 'pub', x0=B, it=40))
        M['fitted'], M['through'], M['races'] = today.strftime('%Y-%m-%d'), days[-1], len(al)
    log(why, '採用' if ok else '見送り', f'{time.time() - t0:.0f}秒')
    rule, why2 = review(ledger_live(_load(os.path.join(RDIR, 'ledger.json'), {})), M['rule'])
    ch = (rule['types'], rule['th'], rule['ok']) != (M['rule']['types'], M['rule']['th'], M['rule']['ok'])
    M['rule'] = rule
    log(why2)
    _dump(fp, M)
    lp = os.path.join(RDIR, 'log.json')      # params_log.json に書くと週1の tune.py の間隔判定がずれるので別に持つ
    d = today.strftime('%Y-%m-%d')
    _dump(lp, (_load(lp, []) + [dict(date=d, kind='roi', cand='roi', adopted=ok, why=why + ('ので入れ替え' if ok else 'で悪くなるので今の式のまま')),
                               dict(date=d, kind='roi', cand='roi', adopted=ch, why=why2)])[-60:])


if __name__ == '__main__':
    {'pick': pick, 'fit': refit}[sys.argv[1] if len(sys.argv) > 1 else 'pick']()
