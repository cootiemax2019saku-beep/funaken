# -*- coding: utf-8 -*-
"""舟券予想ボード: 手がかり候補（段階C）に使う項目を、保存済みのデータから組み立てる（numpy 不要）。

update_data.py（毎日の出走表に項目を足す）と learn.py（週1回の試行）の両方から使う。
- data/history/YYYYMMDD.json   番組表の基本（勝率など・登録番号）と結果
- data/history_ex/YYYYMMDD.json 級別・支部・体重・年齢・ボート2連率・展示/進入/風/波・着順
- data/fan/fanYYMM.json         期別成績（登録期・コース別2連対率）。レース日に公開済みの期だけを使う
"""
import bisect
import datetime as dt
import glob
import json
import math
import os

CLS = {"A1": 3, "A2": 2, "B1": 1, "B2": 0}
CW_PRIOR = [.55, .14, .12, .11, .055, .025]   # コース別1着率の全国平均（おおよそ）
CW_K = 8                                       # 自前の1着率を全国平均へ寄せる強さ（出走回数換算）


def race_type(title, close):
    """レースの種類（1号艇だけに効かせる手がかり用）: y=優勝戦, j=準優勝戦, k=進入固定, n=ナイター（締切17時以降）"""
    t = title or ''
    return {"y": 1 if '優勝戦' in t and '準' not in t else 0, "j": 1 if '準優' in t else 0,
            "k": 1 if '進入固定' in t else 0, "n": 1 if (close or '') >= '17:00' else 0}


def fan_code_for(d):
    """レース日 d（YYYYMMDD か date）に適用されていた期別成績（1〜6月→前年10月、7〜12月→同年4月の公表分）"""
    if isinstance(d, str):
        d = dt.date(int(d[:4]), int(d[4:6]), int(d[6:]))
    return f"{(d.year - 1) % 100:02d}10" if d.month <= 6 else f"{d.year % 100:02d}04"


_FAN = {}


def fan_get(data_dir, code):
    if code not in _FAN:
        try:
            with open(os.path.join(data_dir, "fan", "fan" + code + ".json"), encoding="utf-8") as f:
                _FAN[code] = json.load(f)["r"]
        except (OSError, ValueError, KeyError):
            _FAN[code] = None
    return _FAN[code]


def fan_extra(data_dir, d, reg):
    """(登録期, コース別2連対率[6]) 。進入5回未満のコースは None"""
    r = (fan_get(data_dir, fan_code_for(d)) or {}).get(str(reg))
    if not r:
        return None, [None] * 6
    cr = [None] * 6
    if isinstance(r[3], list):
        for i, c in enumerate(r[3][:6]):
            if c and c[0] is not None and c[0] >= 5:
                cr[i] = c[1]
    return r[1], cr


def _fin(c):
    if not c:
        return None
    if c.isdigit() and 1 <= int(c) <= 6:
        return int(c)
    return 6 if c[0] in "FKSL" else None   # フライング・欠場後の失格などは6着扱い


def _date(s):
    return dt.date(int(s[:4]), int(s[4:6]), int(s[6:]))


class Appearances:
    """選手ごとの出走記録（日付, 場, 着）。前節の成績を作る"""

    def __init__(self):
        self.a = {}
        self.m = {}   # (場, モーター番号) → [(日, 展示タイムの平均との差)]
        self.p = {}   # (場, モーター番号) → [(日, 3着以内だったか − 予想の確率)]

    def add(self, d, jcd, regs, kb, mots=None):
        # 展示タイムは同じレースの平均との差にする（場・水面・日で全体が速い/遅いのを除く）。大きく外れた値は使わない
        tx = [(b[1] if b and len(b) > 1 and b[1] else None) for b in (kb or [])][:6]
        ok = [t for t in tx if t]
        m = sum(ok) / len(ok) if len(ok) >= 5 else None
        dv = [round(t - m, 4) if t and m and abs(t - m) <= .4 else None for t in tx] + [None] * 6
        for i in range(6):
            if mots and i < len(mots) and mots[i] and dv[i] is not None:
                self.m.setdefault((jcd, mots[i]), []).append((d, dv[i]))
        for i in range(6):
            reg = regs[i]
            bi = kb[i] if kb and i < len(kb) else None
            f = _fin(bi[0]) if bi else None
            if reg and f:
                crs = bi[2] if len(bi) > 2 and isinstance(bi[2], int) and 1 <= bi[2] <= 6 else None
                sts = (bi[3] or '') if len(bi) > 3 else ''
                isF = 1 if (bi[0][:1] == 'F' or sts[:1] == 'F') else 0
                try:
                    st = float(sts) if sts and sts[0] in '0.' else None
                except ValueError:
                    st = None
                self.a.setdefault(reg, []).append((d, jcd, f, crs, st, isF, dv[i]))

    def _before(self, reg, d, days):
        """d より前・days 日以内の記録（新しい順）"""
        L = self.a.get(reg)
        if not L:
            return []
        i = bisect.bisect_left(L, (d,))
        lim = (_date(d) - dt.timedelta(days=days)).strftime('%Y%m%d')
        out = []
        while i > 0 and L[i - 1][0] >= lim:
            i -= 1
            out.append(L[i])
        return out

    def feats(self, reg, d, jcd):
        """cw・sd・fc・cur・rec をまとめて（記録を1回たどるだけ）"""
        B = self._before(reg, d, 365)
        lim180 = (_date(d) - dt.timedelta(days=180)).strftime('%Y%m%d')
        lim90 = (_date(d) - dt.timedelta(days=90)).strftime('%Y%m%d')
        n, w = [0] * 6, [0] * 6
        sts, fc, r20, cur, tc, last, in_cur = [], 0, [], [], [], _date(d), True
        for x in B:
            if x[3]:
                n[x[3] - 1] += 1
                w[x[3] - 1] += x[2] == 1
            if x[0] >= lim180:
                fc += x[5]
                if x[4] is not None and len(sts) < 30:
                    sts.append(x[4])
            if x[0] >= lim90 and len(r20) < 20:
                r20.append(x[2])
            if in_cur:
                if x[1] == jcd and (last - _date(x[0])).days <= 2:
                    cur.append(x[2])
                    if x[6] is not None:
                        tc.append(x[6])
                    last = _date(x[0])
                else:
                    in_cur = False
        sd = None
        if len(sts) >= 8:
            m = sum(sts) / len(sts)
            sd = round(math.sqrt(sum((v - m) ** 2 for v in sts) / len(sts)), 4)
        return dict(cw=[round((w[c] + CW_K * CW_PRIOR[c]) / (n[c] + CW_K), 4) for c in range(6)], sd=sd, fc=fc,
                    cur=round(sum(cur) / len(cur), 3) if cur else None,
                    tc=round(sum(tc) / len(tc), 4) if tc else None,
                    rec=round(sum(r20) / len(r20), 3) if len(r20) >= 6 else None)

    def mot(self, jcd, no, d):
        """そのモーターの展示タイム（同じレースの平均との差、直近60日、d より前）。5走未満は None。少ないときは0へ寄せる"""
        L = self.m.get((jcd, no))
        if not L:
            return None
        lim = (_date(d) - dt.timedelta(days=60)).strftime('%Y%m%d')
        v = [t for _, t in L[bisect.bisect_left(L, (lim,)):bisect.bisect_left(L, (d,))]]
        return round(sum(v) / (len(v) + 5), 4) if len(v) >= 5 else None

    def add_p3(self, d, h, x, p3):
        """モーター実績のもと: 予想（data/roi/p3、その日より前の情報だけで出した3着以内の確率）と結果の差"""
        H = {(q[0], q[1]): q for q in h["r"]}
        X = {(q[0], q[1]): q for q in x["r"]}
        for j, no, p in p3 or []:
            t = (((H.get((j, no)) or [None] * 5)[4]) or {}).get("t3")
            top = {int(c) - 1 for c in (t or "").split("-") if c.isdigit()}
            if len(top) != 3:
                continue
            xb = (X[(j, no)][4] or []) if (j, no) in X else []
            for i in range(6):
                mot = xb[i][6] if i < len(xb) and xb[i] and len(xb[i]) > 6 else None
                if mot:
                    self.p.setdefault((j, mot), []).append((d, (i in top) - p[i] / 1000))

    def mres(self, jcd, no, d):
        """モーター実績: 予想よりどれだけ3着以内に来たか（直近60日、d より前）。少ないときは0へ寄せる（roi.Resid と同じ）"""
        if not no:
            return None
        lim = (_date(d) - dt.timedelta(days=60)).strftime('%Y%m%d')
        L = self.p.get((jcd, no), [])
        v = [t for _, t in L[bisect.bisect_left(L, (lim,)):bisect.bisect_left(L, (d,))]]
        return round(sum(v) / (len(v) + 15), 4)

    def cw(self, reg, d):
        """自前の展開データ: コースごとの1着率（直近365日、全国平均へ寄せる）。[1〜6コース]"""
        B = self._before(reg, d, 365)
        out = []
        for c in range(1, 7):
            n = sum(1 for x in B if x[3] == c)
            w = sum(1 for x in B if x[3] == c and x[2] == 1)
            out.append(round((w + CW_K * CW_PRIOR[c - 1]) / (n + CW_K), 4))
        return out

    def st_sd(self, reg, d):
        """STのばらつき（直近180日の最大30走の標準偏差）。8走未満は None"""
        v = [x[4] for x in self._before(reg, d, 180) if x[4] is not None][:30]
        if len(v) < 8:
            return None
        m = sum(v) / len(v)
        return round(math.sqrt(sum((x - m) ** 2 for x in v) / len(v)), 4)

    def fcnt(self, reg, d):
        """直近180日のフライング回数"""
        return sum(x[5] for x in self._before(reg, d, 180))

    def cur(self, reg, d, jcd):
        """今節（同じ場で間2日以内に続く節）の、前日までの平均着。まだ走っていなければ None"""
        fs, last = [], _date(d)
        for x in self._before(reg, d, 10):
            if x[1] != jcd or (last - _date(x[0])).days > 2:
                break
            fs.append(x[2])
            last = _date(x[0])
        return round(sum(fs) / len(fs), 3) if fs else None

    def rec(self, reg, d):
        """最近の調子: 直近90日の最大20走の平均着。6走未満は None"""
        v = [x[2] for x in self._before(reg, d, 90)][:20]
        return round(sum(v) / len(v), 3) if len(v) >= 6 else None

    def done(self):
        for v in self.a.values():
            v.sort(key=lambda x: x[:3])
        for q in (self.m, self.p):          # 日付順（mot・mres が二分探索で切り出す）
            for v in q.values():
                v.sort(key=lambda x: x[0])

    def zen(self, reg, d, jcd):
        """d の節より前の、いちばん最近の節の平均着（d より前の記録だけ）。分からなければ None"""
        L = self.a.get(reg)
        if not L:
            return None
        i = len(L) - 1
        while i >= 0 and L[i][0] >= d:
            i -= 1
        cur = _date(d)
        while i >= 0 and L[i][1] == jcd and (cur - _date(L[i][0])).days <= 2:   # 今の節（同じ場で間が2日以内）
            cur = _date(L[i][0])
            i -= 1
        if i < 0:
            return None
        jj, last, fs = L[i][1], _date(L[i][0]), []
        while i >= 0 and L[i][1] == jj and (last - _date(L[i][0])).days <= 2:
            fs.append(L[i][2])
            last = _date(L[i][0])
            i -= 1
        if i < 0 and len(fs) < 4:   # データの始まりで節の途中から
            return None
        return round(sum(fs) / len(fs), 3)


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def appearances(data_dir, upto=None, days=400):
    """history と history_ex から出走記録を作る（upto より前、最大 days 日分）"""
    A = Appearances()
    files = sorted(glob.glob(os.path.join(data_dir, "history_ex", "2*.json")))
    if upto:
        files = [f for f in files if os.path.basename(f)[:8] < upto]
    for f in files[-days:]:
        x = _load(f)
        h = _load(os.path.join(data_dir, "history", os.path.basename(f)))
        if not x or not h:
            continue
        regs = {(r[0], r[1]): [b[4] if len(b) > 4 else None for b in r[3]] for r in h["r"]}
        for r in x["r"]:
            k = r[5] if len(r) > 5 else None
            if k and k.get("b") and (r[0], r[1]) in regs:
                A.add(x["d"], r[0], regs[(r[0], r[1])], k["b"], [b[6] if b and len(b) > 6 else None for b in (r[4] or [])])
        A.add_p3(x["d"], h, x, _load(os.path.join(data_dir, "roi", "p3", os.path.basename(f))))
    A.done()
    return A


def boat_extra(data_dir, d, jcd, reg, xb, A, rt=None):
    """アプリに渡す1艇分の追加項目。xb は番組表の追加項目（history_ex の艇: 年齢,支部,体重,級別,...,ボート2連率,...）"""
    ki, cr = fan_extra(data_dir, d, reg) if reg else (None, [None] * 6)
    xb = xb or []
    g = lambda i: xb[i] if len(xb) > i else None
    if ki is None:
        ki = g(11)
    o = {"br": g(1), "ki": ki, "c": CLS.get(g(3)), "cr": cr, "zen": A.zen(reg, d, jcd) if reg and A else None,
         "b2": g(8), "age": g(0), "wt": g(2)}
    if reg and A:
        o.update(A.feats(reg, d, jcd))
    if A:
        o["mt"] = A.mot(jcd, g(6), d)
        o["mr"] = A.mres(jcd, g(6), d)
    if rt is not None:
        o["rt"] = rt
    return o


def rows(data_dir, days=None):
    """学習用の表。1レース＝1行（枠番の順）。結果のあるレースだけ"""
    hs = sorted(glob.glob(os.path.join(data_dir, "history", "2*.json")))
    if days:
        hs = hs[-days:]
    A = appearances(data_dir, days=len(hs) + 400)
    out = []
    for f in hs:
        h = _load(f)
        x = _load(os.path.join(data_dir, "history_ex", os.path.basename(f))) or {"r": []}
        if not h:
            continue
        X = {(r[0], r[1]): r for r in x["r"]}
        for r in h["r"]:
            res = r[4]
            if not res or not res.get("t3") or len(r[3]) != 6:
                continue
            try:
                o = [int(c) - 1 for c in res["t3"].split("-")]
            except ValueError:
                continue
            if len(set(o)) != 3:
                continue
            regs = [b[4] if len(b) > 4 else None for b in r[3]]
            xr = X.get((r[0], r[1]))
            xbs = xr[4] if xr else [None] * 6
            row = dict(d=h["d"], jcd=r[0], no=r[1], b=[b[:4] for b in r[3]], o=o, p3=res.get("p3", 0) or 0, reg=regs,
                       x=[boat_extra(data_dir, h["d"], r[0], regs[i], xbs[i] if i < len(xbs) else None, A,
                                     race_type(xr[2] if xr else '', r[2]) if i == 0 else None) for i in range(6)])
            k = xr[5] if xr and len(xr) > 5 else None
            if k and k.get("b"):
                row["tx"] = [b[1] if b else None for b in k["b"]]
                row["crs"] = [b[2] if b else None for b in k["b"]]
                row.update(wd=k.get("wd"), ws=k.get("ws"), wv=k.get("wv"))
            out.append(row)
    return out
