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

import lhafile

JST = dt.timezone(dt.timedelta(hours=9))
UA = "Mozilla/5.0 (funaken-board data updater; personal use)"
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
                time.sleep(2)
                if body[2:5] == b"-lh" or body[2:4] == b"-l":
                    return body
                log("  LZHではない応答:", url, body[:40])
                break
            except urllib.error.HTTPError as e:
                time.sleep(2)
                if e.code == 404:
                    log("  まだ公開されていません:", url)
                    break
                log("  HTTPエラー", e.code, url)
            except Exception as e:  # noqa: BLE001
                time.sleep(2)
                log("  取得失敗", type(e).__name__, url)
    return None


def unlzh(raw):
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
        cls, rest = m.group(7), m.group(8)
    n = RE_NUMS.match(rest)
    if not n:
        return None
    return {"lane": lane, "reg": reg, "name": name, "cls": cls,
            "w": float(n.group(1)), "l": float(n.group(3)), "m": float(n.group(6))}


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
                                        "w": r["w"], "l": r["l"], "m": r["m"], "st": st}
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


def hist_from_program(day, old):
    """番組表を蓄積用の小さな形にする: [場, R, 締切, [[勝率,当地,モーター,ST,登録番号]x6], 結果]"""
    keep = {(r[0], r[1]): r[4] for r in (old or {}).get("r", [])}
    rows = []
    for v in day["venues"]:
        for r in v["races"]:
            boats = [[b["w"], b["l"], b["m"], b["st"], b.get("reg")] for b in r["boats"]]
            rows.append([v["jcd"], r["no"], r["close"], boats, keep.get((v["jcd"], r["no"]))])
    return {"d": day["date"], "r": rows}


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


def main():
    now = dt.datetime.now(JST)
    today = now.date()
    backfill = max(0, min(60, int(os.environ.get("BACKFILL_DAYS") or 0)))
    st_map, fan = load_avg_st(today)

    # 1) 今日・明日の番組表（アプリの「レースを選ぶ」用）
    days = []
    for add in (0, 1):
        day = load_day(today + dt.timedelta(days=add), st_map)
        if day:
            days.append(day)
            hist_save(hist_from_program(day, hist_load(day["date"])))
    if days:
        out = {"updated": now.strftime("%Y-%m-%dT%H:%M+09:00"), "st_source": fan, "days": days}
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        log("保存しました:", OUT, os.path.getsize(OUT), "bytes")
    else:
        log("今日・明日の番組表が取れませんでした。前回のデータをそのまま残します。")

    # 1.5) 選手ごとのコース別成績（展開予想用）
    if COURSE:
        with open(os.path.join(os.path.dirname(OUT), "racers.json"), "w", encoding="utf-8") as f:
            json.dump({"src": fan, "updated": now.strftime("%Y-%m-%d"), "r": {str(k): v for k, v in sorted(COURSE.items())}},
                      f, separators=(",", ":"))
        log("保存しました: racers.json", len(COURSE), "人")

    # 2) 過去分の番組表（さかのぼり取得を指定したときだけ）
    for back in range(backfill, 0, -1):
        d = today - dt.timedelta(days=back)
        ymd = d.strftime("%Y%m%d")
        old = hist_load(ymd)
        if old and all(len(b) >= 5 for r in old["r"] for b in r[3]):
            continue
        day = load_day(d, st_map)
        if not day:
            continue
        if not old:
            hist_save(hist_from_program(day, None))
            continue
        # 以前の形式（登録番号なし）の日は、成績の数字はそのままに登録番号だけ足す
        regs = {(v["jcd"], r["no"]): [b.get("reg") for b in r["boats"]] for v in day["venues"] for r in v["races"]}
        for r in old["r"]:
            g = regs.get((r[0], r[1]))
            if g and len(g) == len(r[3]):
                r[3] = [b[:4] + [g[i]] for i, b in enumerate(r[3])]
        hist_save(old)

    # 3) 結果の取り込み（昨日・今日、さかのぼり分）
    for back in range(max(backfill, 1), -1, -1):
        d = today - dt.timedelta(days=back)
        h = hist_load(d.strftime("%Y%m%d"))
        if not h or all(r[4] for r in h["r"]):
            continue
        res = load_results(d)
        if not res:
            continue
        for r in h["r"]:
            if not r[4] and (r[0], r[1]) in res:
                r[4] = res[(r[0], r[1])]
        hist_save(h)

    # 4) 目次
    if os.path.isdir(HIST):
        dates = sorted(fn[:8] for fn in os.listdir(HIST) if re.match(r"^\d{8}\.json$", fn))
        with open(os.path.join(HIST, "index.json"), "w", encoding="utf-8") as f:
            json.dump({"updated": now.strftime("%Y-%m-%dT%H:%M+09:00"), "dates": dates}, f)
        log(f"蓄積: {len(dates)}日分")

    try:
        maybe_tune(now)
    except Exception as e:  # noqa: BLE001
        log("自動調整でエラー（データ更新は完了しています）:", type(e).__name__, e)

    if not days and not os.path.exists(OUT):
        sys.exit(1)


if __name__ == "__main__":
    main()
