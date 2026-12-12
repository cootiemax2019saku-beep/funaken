# -*- coding: utf-8 -*-
"""舟券予想ボード用のデータ更新スクリプト。

GitHub Actions から1日数回動き、ボートレース公式の公開データを読み込んで
data/races.json を作る。

  番組表   : https://www1.mbrace.or.jp/od2/B/YYYYMM/bYYMMDD.lzh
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
        st, rows = {}, 0
        for line in data.split(b"\r\n"):
            if len(line) != FAN_ROW or not line[:4].isdigit():
                continue
            rows += 1
            v = line[FAN_ST_AT:FAN_ST_AT + 3]
            if v.isdigit() and 3 <= int(v) <= 45:
                st[int(line[:4])] = int(v) / 100
        if rows and len(st) >= rows * 0.6:
            log(f"期別成績 fan{code}: {rows}人中 {len(st)}人の平均STを取得")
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


def main():
    now = dt.datetime.now(JST)
    today = now.date()
    st_map, fan = load_avg_st(today)
    days = []
    for add in (0, 1):
        day = load_day(today + dt.timedelta(days=add), st_map)
        if day:
            days.append(day)
    if not days:
        log("今日・明日の番組表が取れませんでした。前回のデータをそのまま残します。")
        sys.exit(0 if os.path.exists(OUT) else 1)
    out = {"updated": now.strftime("%Y-%m-%dT%H:%M+09:00"), "st_source": fan, "days": days}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    log("保存しました:", OUT, os.path.getsize(OUT), "bytes")


if __name__ == "__main__":
    main()
