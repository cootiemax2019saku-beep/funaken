# -*- coding: utf-8 -*-
"""舟券予想ボード: 手がかり候補（段階C）に使う項目を、保存済みのデータから組み立てる（numpy 不要）。

update_data.py（毎日の出走表に項目を足す）と learn.py（週1回の試行）の両方から使う。
- data/history/YYYYMMDD.json   番組表の基本（勝率など・登録番号）と結果
- data/history_ex/YYYYMMDD.json 級別・支部・体重・年齢・ボート2連率・展示/進入/風/波・着順
- data/fan/fanYYMM.json         期別成績（登録期・コース別2連対率）。レース日に公開済みの期だけを使う
"""
import datetime as dt
import glob
import json
import os

CLS = {"A1": 3, "A2": 2, "B1": 1, "B2": 0}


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

    def add(self, d, jcd, regs, kb):
        for i in range(6):
            reg = regs[i]
            bi = kb[i] if kb and i < len(kb) else None
            f = _fin(bi[0]) if bi else None
            if reg and f:
                self.a.setdefault(reg, []).append((d, jcd, f))

    def done(self):
        for v in self.a.values():
            v.sort()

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


def appearances(data_dir, upto=None, days=90):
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
                A.add(x["d"], r[0], regs[(r[0], r[1])], k["b"])
    A.done()
    return A


def boat_extra(data_dir, d, jcd, reg, xb, A):
    """アプリに渡す1艇分の追加項目。xb は番組表の追加項目（history_ex の艇: 年齢,支部,体重,級別,...,ボート2連率,...）"""
    ki, cr = fan_extra(data_dir, d, reg) if reg else (None, [None] * 6)
    xb = xb or []
    g = lambda i: xb[i] if len(xb) > i else None
    if ki is None:
        ki = g(11)
    return {"br": g(1), "ki": ki, "c": CLS.get(g(3)), "cr": cr, "zen": A.zen(reg, d, jcd) if reg and A else None,
            "b2": g(8), "age": g(0), "wt": g(2)}


def rows(data_dir, days=None):
    """学習用の表。1レース＝1行（枠番の順）。結果のあるレースだけ"""
    hs = sorted(glob.glob(os.path.join(data_dir, "history", "2*.json")))
    if days:
        hs = hs[-days:]
    A = appearances(data_dir, days=len(hs) + 60)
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
                       x=[boat_extra(data_dir, h["d"], r[0], regs[i], xbs[i] if i < len(xbs) else None, A) for i in range(6)])
            k = xr[5] if xr and len(xr) > 5 else None
            if k and k.get("b"):
                row["tx"] = [b[1] if b else None for b in k["b"]]
                row["crs"] = [b[2] if b else None for b in k["b"]]
                row.update(wd=k.get("wd"), ws=k.get("ws"), wv=k.get("wv"))
            out.append(row)
    return out
