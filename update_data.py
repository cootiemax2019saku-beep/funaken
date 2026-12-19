# -*- coding: utf-8 -*-
"""舟券予想ボード用のデータ更新スクリプト。

GitHub Actions から1日数回動き、ボートレース公式の公開データを読み込んで
data/races.json を作る。週に1回、貯まった結果で予想の計算式も調整する（tune.py）。

  番組表   : https://www1.mbrace.or.jp/od2/B/YYYYMM/bYYMMDD.lzh
  競走成績 : https://www1.mbrace.or.jp/od2/K/YYYYMM/kYYMMDD.lzh （結果の蓄積用）
  期別成績 : https://www.boatrace.jp/static_extra/pc_static/download/data/kibetsu/fanYYMM.lzh
             （平均STを補うためだけに使う）

公式サーバーに負担をかけないよう、1回の実行で取りに行くのは数ファイルだけで、
リクエストの間は2秒あける。
"""
import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

try:
    import lhafile
except ImportError:  # 手元の確認用（lhafile が使えない環境では tar で解凍する）
    lhafile = None

JST = dt.timezone(dt.timedelta(hours=9))
UA = "Mozilla/5.0 (funaken-board data updater; personal use)"
DELAY = 2          # 公式サーバーへのリクエストの間隔（秒）。過去分の取り込み（backfill.py）では3秒
VENUES = ["桐生", "戸田", "江戸川", "平和島", "多摩川", "浜名湖", "蒲郡", "常滑", "津", "三国", "びわこ", "住之江",
          "尼崎", "鳴門", "丸亀", "児島", "宮島", "徳山", "下関", "若松", "芦屋", "福岡", "唐津", "大村"]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "races.json")


def log(*a):
    print(*a, flush=True)


def fetch(urls):
    """候補URLを順に試し、最初に取れた中身を返す。どれも無ければ None。"""
    for url in urls:
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=30) as r:
                    body = r.read()
                time.sleep(DELAY)
                if body[2:5] == b"-lh" or body[2:4] == b"-l":
                    return body
                log("  LZHではない応答:", url, body[:40])
                break
            except urllib.error.HTTPError as e:
                time.sleep(DELAY)
                if e.code == 404:
                    log("  まだ公開されていません:", url)
                    break
                log("  HTTPエラー", e.code, url)
            except Exception as e:  # noqa: BLE001
                time.sleep(DELAY)
                log("  取得失敗", type(e).__name__, url)
    return None


def unlzh(raw):
    if lhafile is None:
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "a.lzh")
            with open(src, "wb") as f:
                f.write(raw)
            subprocess.check_call(["tar", "-xf", src, "-C", td])
            name = [n for n in os.listdir(td) if n != "a.lzh"][0]
            with open(os.path.join(td, name), "rb") as f:
                return f.read()
    f = lhafile.Lhafile(io.BytesIO(raw))
    name = f.infolist()[0].filename
    return f.read(name)


# ---------------------------------------------------------------- 期別成績（平均ST）
FAN_ROW = 416      # 1行の固定バイト数（2014年後期以降の公式レイアウト）
FAN_ST_AT = 79     # 平均スタートタイミングの開始位置（3バイト、016 = 0.16）
FAN_RUNS_AT = 72   # 出走回数（3バイト）
FAN_CRS_AT = 82    # コース別成績の開始位置。1コースにつき13バイト×6
#                    （進入回数3・複勝率4[0123=12.3%]・平均ST3・平均スタート順位3）
COURSE = {}        # {登録番号: [[進入回数, 複勝率%, 平均ST]x6]}（load_avg_st が入れる）


def fan_course(line):
    """期別成績の1行からコース別成績を取り出す。形式が想定と違えば None。"""
    out, total = [], 0
    for c in range(6):
        p = FAN_CRS_AT + 13 * c
        n, r2, st = line[p:p + 3], line[p + 3:p + 7], line[p + 7:p + 10]
        if not (n.isdigit() and r2.isdigit() and st.isdigit()):
            return None
        n, r2, st = int(n), int(r2) / 10, int(st) / 100
        if r2 > 100 or st > 0.6:
            return None
        total += n
        out.append([n, r2, st if n and st else None])
    runs = line[FAN_RUNS_AT:FAN_RUNS_AT + 3]
    if not runs.isdigit() or abs(total - int(runs)) > max(3, int(runs) * 0.1):
        return None  # 進入回数の合計が出走回数と合わない＝位置がずれている
    return out


def load_avg_st(today):
    """最新の期別成績ファイルから {登録番号: 平均ST} を作る。"""
    cands = []
    for y in (today.year, today.year - 1):
        for m in (10, 4):
            if (y, m) <= (today.year, today.month):
                cands.append(f"{y % 100:02d}{m:02d}")
    base = "https://www.boatrace.jp/static_extra/pc_static/download/data/kibetsu/fan"
    for code in cands[:3]:
        raw = fetch([base + code + ".lzh"])
        if not raw:
            continue
        try:
            data = unlzh(raw)
        except Exception as e:  # noqa: BLE001
            log("  期別成績の解凍に失敗", code, e)
            continue
        st, rows, crs = {}, 0, {}
        for line in data.split(b"\r\n"):
            if len(line) != FAN_ROW or not line[:4].isdigit():
                continue
            rows += 1
            v = line[FAN_ST_AT:FAN_ST_AT + 3]
            if v.isdigit() and 3 <= int(v) <= 45:
                st[int(line[:4])] = int(v) / 100
            c = fan_course(line)
            if c:
                crs[int(line[:4])] = c
        if rows and len(st) >= rows * 0.6:
            log(f"期別成績 fan{code}: {rows}人中 {len(st)}人の平均STを取得")
            if len(crs) >= rows * 0.8:
                COURSE.clear()
                COURSE.update(crs)
                log(f"  コース別成績: {len(crs)}人分を取得")
            else:
                log(f"  コース別成績は形式が想定と違うため使いません（{len(crs)}/{rows}人）")
            return st, "fan" + code
        log(f"  fan{code} は形式が想定と違うため使いません（{rows}行 / ST {len(st)}件）")
    return {}, None


# ---------------------------------------------------------------- 番組表
def hankaku(s):
    out = []
    for ch in s:
        c = ord(ch)
        if 0xFF01 <= c <= 0xFF5E:
            out.append(chr(c - 0xFEE0))
        elif ch == "　":
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


RE_HEAD = re.compile(r"^\s*(\d{1,2})R\s+(.*?)\s+H\s*(\d{3,4})\s*m(?:.*?(\d{1,2}:\d{2}))?")
RE_NUMS = re.compile(r"^\s*(\d\.\d\d)\s*(\d{1,3}\.\d\d)\s*(\d\.\d\d)\s*(\d{1,3}\.\d\d)"
                     r"\s*(\d{1,3})\s*(\d{1,3}\.\d\d)\s*(\d{1,3})\s*(\d{1,3}\.\d\d)")
RE_LOOSE = re.compile(r"^([1-6])\s+(\d{4})(.+?)(\d{2})(\D+?)(\d{2})([AB][12])(.*)$")


def racer(line):
    """選手行を読む。基本は固定バイト幅、崩れていたら正規表現で読む。"""
    b = line.encode("cp932", errors="replace")
    try:
        lane, reg = int(b[0:1]), int(b[2:6])
        name = b[6:14].decode("cp932").replace("　", "").strip()
        age, branch, weight = b[14:16].decode("cp932"), b[16:20].decode("cp932").replace("　", ""), b[20:22].decode("cp932")
        cls = b[22:24].decode("cp932")
        rest = hankaku(b[24:].decode("cp932", errors="replace"))
        if cls not in ("A1", "A2", "B1", "B2"):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        m = RE_LOOSE.match(hankaku(line))
        if not m:
            return None
        lane, reg = int(m.group(1)), int(m.group(2))
        name = m.group(3).replace(" ", "").strip()
        age, branch, weight = m.group(4), m.group(5).strip(), m.group(6)
        cls, rest = m.group(7), m.group(8)
    n = RE_NUMS.match(rest)
    if not n:
        return None
    tail = rest[n.end():]
    num = lambda x: int(x) if x.strip().isdigit() else None  # noqa: E731
    # 段階2以降の分析用（番組表から取れる追加項目）:
    # [年齢, 支部, 体重, 級別, 全国2連率, 当地2連率, モーター番号, ボート番号, ボート2連率, 今節成績, 早見]
    x = [num(age), branch, num(weight), cls, float(n.group(2)), float(n.group(4)), int(n.group(5)),
         int(n.group(7)), float(n.group(8)), tail[1:13].rstrip(), num(tail[13:15])]
    return {"lane": lane, "reg": reg, "name": name, "cls": cls,
            "w": float(n.group(1)), "l": float(n.group(3)), "m": float(n.group(6)), "x": x}


def parse_program(text, st_map):
    venues = []
    cur, lines = None, []
    for raw_line in text.splitlines():
        if "BBGN" in raw_line:
            m = re.match(r"\s*(\d{1,2})", raw_line)
            cur, lines = (int(m.group(1)) if m else None), []
        elif "BEND" in raw_line:
            if cur and 1 <= cur <= 24:
                v = parse_venue(cur, lines, st_map)
                if v["races"]:
                    venues.append(v)
            cur = None
        elif cur is not None:
            lines.append(raw_line)
    return venues


def parse_venue(jcd, lines, st_map):
    norm = [hankaku(l) for l in lines]
    day = None
    for l in norm[:12]:
        d = re.search(r"第\s*(\d+)\s*日", l)
        if d:
            day = int(d.group(1))
            break
    heads = [i for i, l in enumerate(norm) if RE_HEAD.match(l)]
    races = []
    for k, h in enumerate(heads):
        m = RE_HEAD.match(norm[h])
        end = heads[k + 1] if k + 1 < len(heads) else len(lines)
        boats = {}
        for j in range(h + 1, end):
            if re.match(r"^[1-6] \d{4}", norm[j]):
                r = racer(lines[j])
                if r and r["lane"] not in boats:
                    st = st_map.get(r["reg"])
                    boats[r["lane"]] = {"name": r["name"], "cls": r["cls"], "reg": r["reg"],
                                        "w": r["w"], "l": r["l"], "m": r["m"], "st": st, "x": r["x"]}
        if len(boats) == 6:
            races.append({"no": int(m.group(1)), "title": re.sub(r"\s+", " ", m.group(2)).strip(),
                          "dist": int(m.group(3)), "close": m.group(4),
                          "boats": [boats[i] for i in range(1, 7)]})
        else:
            log(f"  {VENUES[jcd - 1]} {m.group(1)}R: 選手行を{len(boats)}艇しか読めず、除外しました")
    return {"jcd": jcd, "name": VENUES[jcd - 1], "day": day, "races": races}


def load_day(d, st_map):
    ym, ymd = d.strftime("%Y%m"), d.strftime("%y%m%d")
    path = f"/od2/B/{ym}/b{ymd}.lzh"
    raw = fetch(["https://www1.mbrace.or.jp" + path, "http://www1.mbrace.or.jp" + path])
    if not raw:
        return None
    text = unlzh(raw).decode("cp932", errors="replace")
    venues = parse_program(text, st_map)
    n = sum(len(v["races"]) for v in venues)
    log(f"番組表 {d:%Y-%m-%d}: {len(venues)}場 {n}レース")
    return {"date": d.strftime("%Y%m%d"), "venues": venues} if n else None


# ---------------------------------------------------------------- 競走成績（結果）
RE_K_HEAD = re.compile(r"^\s*(\d{1,2})R\s+\S+")
RE_PAY = {
    "t3": re.compile(r"3連単\s+(\d)-(\d)-(\d)\s+([\d,]+)"),
    "f3": re.compile(r"3連複\s+(\d)[-=](\d)[-=](\d)\s+([\d,]+)"),
    "t2": re.compile(r"2連単\s+(\d)-(\d)\s+([\d,]+)"),
    "f2": re.compile(r"2連複\s+(\d)[-=](\d)\s+([\d,]+)"),
}
RE_KIMARITE = re.compile(r"(まくり差し|逃げ|差し|まくり|抜き|恵まれ)")


def parse_results(text):
    """競走成績ファイル -> {(場コード, レース番号): 結果}"""
    out = {}
    cur, lines = None, []
    for raw_line in text.splitlines():
        if "KBGN" in raw_line:
            m = re.match(r"\s*(\d{1,2})", raw_line)
            cur, lines = (int(m.group(1)) if m else None), []
        elif "KEND" in raw_line:
            if cur:
                out.update(parse_result_venue(cur, lines))
            cur = None
        elif cur is not None:
            lines.append(hankaku(raw_line))
    return out


def parse_result_venue(jcd, norm):
    heads = [i for i, l in enumerate(norm)
             if RE_K_HEAD.match(l) and re.search(r"H\s*\d{3,4}\s*m", l)]
    res = {}
    for k, h in enumerate(heads):
        no = int(RE_K_HEAD.match(norm[h]).group(1))
        end = heads[k + 1] if k + 1 < len(heads) else len(norm)
        blob = "\n".join(norm[h:end])
        t3 = RE_PAY["t3"].search(blob)
        if not t3:
            continue  # 不成立・中止など
        r = {"t3": "-".join(t3.group(i) for i in (1, 2, 3)), "p3": int(t3.group(4).replace(",", ""))}
        f3 = RE_PAY["f3"].search(blob)
        if f3:
            r["f3"], r["pf3"] = "=".join(sorted(f3.group(i) for i in (1, 2, 3))), int(f3.group(4).replace(",", ""))
        t2 = RE_PAY["t2"].search(blob)
        if t2:
            r["t2"], r["p2"] = t2.group(1) + "-" + t2.group(2), int(t2.group(3).replace(",", ""))
        f2 = RE_PAY["f2"].search(blob)
        if f2:
            r["f2"], r["pf2"] = "=".join(sorted((f2.group(1), f2.group(2)))), int(f2.group(3).replace(",", ""))
        km = RE_KIMARITE.search(blob)
        if km:
            r["km"] = km.group(1)
        res[(jcd, no)] = r
    return res


def load_results(d):
    ym, ymd = d.strftime("%Y%m"), d.strftime("%y%m%d")
    path = f"/od2/K/{ym}/k{ymd}.lzh"
    raw = fetch(["https://www1.mbrace.or.jp" + path, "http://www1.mbrace.or.jp" + path])
    if not raw:
        return None
    res = parse_results(unlzh(raw).decode("cp932", errors="replace"))
    log(f"競走成績 {d:%Y-%m-%d}: {len(res)}レースの結果")
    return res


# ---------------------------------------------------------------- 蓄積（data/history）
HIST = os.path.join(os.path.dirname(OUT), "history")


def hist_path(ymd):
    return os.path.join(HIST, ymd + ".json")


def hist_load(ymd):
    try:
        with open(hist_path(ymd), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def hist_save(h):
    os.makedirs(HIST, exist_ok=True)
    h["r"].sort(key=lambda x: (x[0], x[1]))
    with open(hist_path(h["d"]), "w", encoding="utf-8") as f:
        json.dump(h, f, ensure_ascii=False, separators=(",", ":"))


def hist_from_program(day, old, st_map=None):
    """番組表を蓄積用の小さな形にする: [場, R, 締切, [[勝率,当地,モーター,ST,登録番号]x6], 結果]
    ST は st_map（そのレース日に使われていた期別成績）から入れる。"""
    keep = {(r[0], r[1]): r[4] for r in (old or {}).get("r", [])}
    rows = []
    for v in day["venues"]:
        for r in v["races"]:
            boats = [[b["w"], b["l"], b["m"], (st_map.get(b.get("reg")) if st_map is not None else b["st"]), b.get("reg")] for b in r["boats"]]
            rows.append([v["jcd"], r["no"], r["close"], boats, keep.get((v["jcd"], r["no"]))])
    return {"d": day["date"], "r": rows}


# ---------------------------------------------------------------- 未来の情報を混ぜない期別成績
# 期別成績 fanYYMM は、算出期間（例 fan2410 = 2024/5/1〜10/31）のあと11月下旬ごろ公開され、
# 公式の級別は翌年1〜6月に使われる（fanYY04 は同年7〜12月）。過去のレースには
# 「そのレースの日に使われていた期」のファイルだけを使う。公開前のファイルは絶対に使わない。
FAN_DIR = os.path.join(os.path.dirname(OUT), "fan")
FAN_CACHE = {}


def fan_code_for(d):
    """レース日 d に使われていた期別成績のコード（1〜6月→前年10月、7〜12月→同年4月）"""
    return f"{(d.year - 1) % 100:02d}10" if d.month <= 6 else f"{d.year % 100:02d}04"


def fan_parse(data, code):
    """期別成績 -> {登録番号: [平均ST, 登録期, 級別, コース別[[進入回数,2連対率,平均ST]x6] or None]}"""
    out, meta = {}, None
    for line in data.split(b"\r\n"):
        if len(line) != FAN_ROW or not line[:4].isdigit():
            continue
        v = line[FAN_ST_AT:FAN_ST_AT + 3]
        st = int(v) / 100 if v.isdigit() and 3 <= int(v) <= 45 else None
        ki = int(line[195:198]) if line[195:198].isdigit() else None
        out[str(int(line[:4]))] = [st, ki, line[39:41].decode("cp932", "replace"), fan_course(line)]
        if meta is None and line[174:178].isdigit():
            meta = {"year": int(line[174:178]), "half": int(line[178:179]), "from": line[179:187].decode(), "to": line[187:195].decode()}
    # 形式の確認: 例 fan2410 は 2025年前期（算出 2024/5/1〜10/31）
    yy, mm = int(code[:2]), int(code[2:])
    want = (2000 + yy + 1, 1) if mm == 10 else (2000 + yy, 2)
    if not meta or (meta["year"], meta["half"]) != want or sum(1 for x in out.values() if x[0]) < len(out) * 0.6:
        raise ValueError(f"fan{code} の形式が想定と違います {meta}")
    return {"code": "fan" + code, "meta": meta, "r": out}


def fan_load(code):
    """期別成績を data/fan/ の保存分から読む。無ければ公式から1回だけ取って保存する。"""
    if code in FAN_CACHE:
        return FAN_CACHE[code]
    path = os.path.join(FAN_DIR, "fan" + code + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            FAN_CACHE[code] = json.load(f)
            return FAN_CACHE[code]
    except (OSError, ValueError):
        pass
    raw = fetch(["https://www.boatrace.jp/static_extra/pc_static/download/data/kibetsu/fan" + code + ".lzh"])
    if not raw:
        FAN_CACHE[code] = None
        return None
    fan = fan_parse(unlzh(raw), code)
    os.makedirs(FAN_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(fan, f, ensure_ascii=False, separators=(",", ":"))
    log(f"期別成績 fan{code} を保存: {len(fan['r'])}人（算出 {fan['meta']['from']}〜{fan['meta']['to']}）")
    FAN_CACHE[code] = fan
    return fan


def fan_st_for(d):
    """レース日 d の時点で使えた平均ST {登録番号: ST}、とその出どころ"""
    fan = fan_load(fan_code_for(d))
    if not fan:
        return {}, None
    return {int(k): v[0] for k, v in fan["r"].items() if v[0]}, fan["code"]


# ---------------------------------------------------------------- 結果ファイルの追加項目（天候・風・波・各艇の展示/進入/ST/着順）
RE_K_RACE = re.compile(r"^\s*(\d{1,2})R\s+.*?H\s*\d{3,4}m\s+(\S+)\s+風\s+(\S+)\s+(\d+)m\s+波\s+(\d+)cm")
RE_K_BOAT = re.compile(r"^\s{1,3}(0[1-6]|[SFLK]\d?|欠)\s+([1-6])\s+(\d{4})\s")
RE_K_TAIL = re.compile(r"(\d{1,3})\s+(\d{1,3})\s+(\d\.\d\d|K\s*\.|\.)\s+([1-6]|K\s*\.|\.)?\s*([FL]?\d?\.\d\d|K\s*\.|\.|L)?")
RE_POP = {"t3": r"3連単\s+\S+\s+\d+\s+人気\s+(\d+)", "f3": r"3連複\s+\S+\s+\d+\s+人気\s+(\d+)",
          "t2": r"2連単\s+\S+\s+\d+\s+人気\s+(\d+)", "f2": r"2連複\s+\S+\s+\d+\s+人気\s+(\d+)"}


def parse_results_ex(text):
    """競走成績 -> {(場, R): {"wx":天候,"wd":風向,"ws":風速m,"wv":波cm,"b":{艇:[着,展示,進入,ST]},"pop":{券種:人気}}}"""
    out, cur = {}, None
    rk = None
    for raw_line in text.splitlines():
        if "KBGN" in raw_line:
            m = re.match(r"\s*(\d{1,2})", raw_line)
            cur, rk = (int(m.group(1)) if m else None), None
            continue
        if "KEND" in raw_line:
            cur, rk = None, None
            continue
        if cur is None:
            continue
        l = hankaku(raw_line).replace("\u3000", " ")
        m = RE_K_RACE.match(l)
        if m:
            rk = (cur, int(m.group(1)))
            out[rk] = {"wx": m.group(2), "wd": m.group(3), "ws": int(m.group(4)), "wv": int(m.group(5)), "b": {}, "pop": {}}
            continue
        if rk is None:
            continue
        b = RE_K_BOAT.match(l)
        if b:
            t = RE_K_TAIL.search(l, b.end())
            fin = b.group(1)
            ex = crs = st = None
            if t:
                ex = float(t.group(3)) if re.match(r"\d\.\d\d$", t.group(3)) else None
                crs = int(t.group(4)) if t.group(4) and t.group(4).isdigit() else None
                stv = (t.group(5) or "").replace(" ", "")
                st = stv if re.match(r"^[FL]?\d?\.\d\d$", stv) else None
            out[rk]["b"][int(b.group(2))] = [fin, ex, crs, st]
            continue
        for k, rx in RE_POP.items():
            pm = re.search(rx, l)
            if pm:
                out[rk]["pop"][k] = int(pm.group(1))
    return out


# ---------------------------------------------------------------- 追加項目の保存（data/history_ex、アプリは読まない）
HIST_EX = os.path.join(os.path.dirname(OUT), "history_ex")
DATA_DIR = os.path.dirname(OUT)
EX_KEYS = {"b": ["年齢", "支部", "体重", "級別", "全国2連率", "当地2連率", "モーター番号", "ボート番号", "ボート2連率", "今節成績", "早見", "登録期"],
           "k": ["着", "展示タイム", "進入コース", "スタートタイミング"],
           "race": ["レース名", "距離", "番組表の追加項目(艇1〜6)", "結果の追加項目"]}


def ex_load(ymd):
    try:
        with open(os.path.join(HIST_EX, ymd + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ex_save(ex):
    os.makedirs(HIST_EX, exist_ok=True)
    ex["r"].sort(key=lambda x: (x[0], x[1]))
    with open(os.path.join(HIST_EX, ex["d"] + ".json"), "w", encoding="utf-8") as f:
        json.dump(ex, f, ensure_ascii=False, separators=(",", ":"))


def ex_merge(ymd, fan_code, day=None, kex=None):
    """番組表(day)や結果(kex)の追加項目を、その日の history_ex に足す"""
    ex = ex_load(ymd) or {"d": ymd, "keys": EX_KEYS, "r": []}
    if fan_code:
        ex["fan"] = fan_code
    rows = {(r[0], r[1]): r for r in ex["r"]}
    fan = FAN_CACHE.get(fan_code[3:]) if fan_code else None
    if day:
        for v in day["venues"]:
            for r in v["races"]:
                row = rows.setdefault((v["jcd"], r["no"]), [v["jcd"], r["no"], None, None, None, None])
                row[2], row[3] = r["title"], r["dist"]
                bx = []
                for b in r["boats"]:
                    f = fan and fan["r"].get(str(b.get("reg")))
                    bx.append((b.get("x") or []) + [f[1] if f else None])
                row[4] = bx
    if kex:
        for key, k in kex.items():
            row = rows.setdefault(key, [key[0], key[1], None, None, None, None])
            row[5] = {"wx": k["wx"], "wd": k["wd"], "ws": k["ws"], "wv": k["wv"], "pop": k["pop"],
                      "b": [k["b"].get(i) for i in range(1, 7)]}
    ex["r"] = list(rows.values())
    ex_save(ex)


def write_index(now):
    if os.path.isdir(HIST):
        dates = sorted(fn[:8] for fn in os.listdir(HIST) if re.match(r"^\d{8}\.json$", fn))
        with open(os.path.join(HIST, "index.json"), "w", encoding="utf-8") as f:
            json.dump({"updated": now.strftime("%Y-%m-%dT%H:%M+09:00"), "dates": dates}, f)
        log(f"蓄積: {len(dates)}日分")


def maybe_tune(now):
    """週に1回、貯まった結果で予想の計算式を調整する（tune.py）。失敗してもデータ更新には影響させない。"""
    data_dir = os.path.dirname(OUT)
    last = None
    for name, key in (("params_log.json", None), ("params.json", "fitted")):
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8") as f:
                j = json.load(f)
            d = (j[-1]["date"] if key is None else j[key])
            d = dt.date.fromisoformat(d)
            last = d if last is None or d > last else last
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    if last is not None and (now.date() - last).days < 7:
        return
    log("予想の計算式を自動調整します（週1回）")
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "numpy", "scipy"])
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import tune
    tune.run(data_dir, now.date(), log)
    # 段階C: 手がかりの候補を1つ試し、採用済みを確かめ直し、当たる確率のずれを点検する（learn.py）
    try:
        import learn
        learn.run(data_dir, now.date(), log)
    except Exception as e:  # noqa: BLE001
        log("自動の学習でエラー（データ更新と調整は完了しています）:", type(e).__name__, e)


def main():
    now = dt.datetime.now(JST)
    today = now.date()
    st_map, fan = load_avg_st(today)

    # 1) 今日・明日の番組表（アプリの「レースを選ぶ」用）
    # アプリの予想と蓄積は、どちらも「その日に使われていた期の平均ST」で揃える（学習と同じ条件）
    days = []
    for add in (0, 1):
        d = today + dt.timedelta(days=add)
        hst, hfan = fan_st_for(d)
        day = load_day(d, hst or st_map)
        if day:
            days.append(day)
            hist_save(hist_from_program(day, hist_load(day["date"]), hst or None))
            ex_merge(day["date"], hfan, day=day)
    if days:
        import cands
        APP = cands.appearances(DATA_DIR, upto=None, days=400)
        for day in days:
            for v in day["venues"]:
                for r in v["races"]:
                    for bi, b in enumerate(r["boats"]):
                        xb = b.pop("x", None)
                        # 段階C の手がかり用（支部・登録期・級別・コース別2連対率・前節の平均着・ボート2連率・年齢・体重）
                        try:
                            b["x"] = cands.boat_extra(DATA_DIR, day["date"], v["jcd"], b.get("reg"), xb, APP,
                                                      cands.race_type(r.get("title"), r.get("close")) if bi == 0 else None)
                        except Exception as e:  # noqa: BLE001
                            log("追加項目の作成に失敗:", e)
        out = {"updated": now.strftime("%Y-%m-%dT%H:%M+09:00"), "st_source": "fan" + fan_code_for(today), "days": days}
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        log("保存しました:", OUT, os.path.getsize(OUT), "bytes")
    else:
        log("今日・明日の番組表が取れませんでした。前回のデータをそのまま残します。")

    # 1.5) 選手ごとのコース別成績（出走表の表示用。最新の期別成績）
    if COURSE:
        with open(os.path.join(os.path.dirname(OUT), "racers.json"), "w", encoding="utf-8") as f:
            json.dump({"src": fan, "updated": now.strftime("%Y-%m-%d"), "r": {str(k): v for k, v in sorted(COURSE.items())}},
                      f, separators=(",", ":"))
        log("保存しました: racers.json", len(COURSE), "人")

    # 2) 結果の取り込み（昨日・今日）。過去2年分のさかのぼりは backfill.py が別に行う
    for back in (1, 0):
        d = today - dt.timedelta(days=back)
        ymd = d.strftime("%Y%m%d")
        h = hist_load(ymd)
        if not h or all(r[4] for r in h["r"]):
            continue
        ym, ymd6 = d.strftime("%Y%m"), d.strftime("%y%m%d")
        path = f"/od2/K/{ym}/k{ymd6}.lzh"
        raw = fetch(["https://www1.mbrace.or.jp" + path, "http://www1.mbrace.or.jp" + path])
        if not raw:
            continue
        text = unlzh(raw).decode("cp932", errors="replace")
        res = parse_results(text)
        log(f"競走成績 {d:%Y-%m-%d}: {len(res)}レースの結果")
        for r in h["r"]:
            if not r[4] and (r[0], r[1]) in res:
                r[4] = res[(r[0], r[1])]
        hist_save(h)
        ex_merge(ymd, None, kex=parse_results_ex(text))

    # 3) 目次
    write_index(now)

    try:
        maybe_tune(now)
    except Exception as e:  # noqa: BLE001
        log("自動調整でエラー（データ更新は完了しています）:", type(e).__name__, e)

    if not days and not os.path.exists(OUT):
        sys.exit(1)


if __name__ == "__main__":
    main()
