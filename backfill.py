# -*- coding: utf-8 -*-
"""過去約2年分の公式データを、少しずつさかのぼって取り込む（GitHub Actions「過去データ取り込み」から実行）。

- 1回の実行で DAYS_PER_RUN 日分だけ取る。ファイルの間は3秒あける（公式サーバーに負担をかけない）。
- 進み具合は data/backfill_state.json に記録し、次の実行で続きから再開する。終わったら何もしない。
- 新しい日から古い日へ進む。すでにある日も取り直す（平均STを「その日に使われていた期」に揃え、追加項目を足すため）。
- 平均STなどの期別成績は、レース日に使われていた期のファイルだけを使う（update_data.fan_code_for）。
- 保存先:
    data/history/YYYYMMDD.json     アプリと tune.py が読む形（今までと同じ）
    data/history_ex/YYYYMMDD.json  段階2以降の分析用の追加項目（アプリは読まない）
"""
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update_data as U  # noqa: E402

DAYS_PER_RUN = int(os.environ.get("BACKFILL_DAYS_PER_RUN") or 30)
TIME_LIMIT = 14 * 60          # これを超えたら、その日で区切って次回へ（Actions の20分制限より前に終える）
STATE = os.path.join(os.path.dirname(U.OUT), "backfill_state.json")
START = "20241218"            # ここまでさかのぼる（約2年）
END = "20261216"              # ここから始める（これより新しい日は毎日の更新が取る）


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"start": START, "end": END, "next": END, "done_days": 0, "missing": [], "runs": []}


def save_state(st):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def get_text(kind, d):
    ym, ymd = d.strftime("%Y%m"), d.strftime("%y%m%d")
    path = f"/od2/{kind}/{ym}/{kind.lower()}{ymd}.lzh"
    raw = U.fetch(["https://www1.mbrace.or.jp" + path])
    return U.unlzh(raw).decode("cp932", errors="replace") if raw else None


def one_day(d):
    """1日分を取り込む。戻り値: (レース数, 結果のあるレース数) / 取れなければ None"""
    ymd = d.strftime("%Y%m%d")
    st_map, code = U.fan_st_for(d)
    if not code:
        U.log(f"  {ymd}: 期別成績 fan{U.fan_code_for(d)} が取れないため、平均STなしで保存します")
    b = get_text("B", d)
    if not b:
        return None
    venues = U.parse_program(b, st_map)
    day = {"date": ymd, "venues": venues}
    old = U.hist_load(ymd)
    h = U.hist_from_program(day, old, st_map)
    k = get_text("K", d)
    kex = None
    if k:
        res = U.parse_results(k)
        for r in h["r"]:
            if (r[0], r[1]) in res:
                r[4] = res[(r[0], r[1])]
        kex = U.parse_results_ex(k)
    if not h["r"]:
        return None
    U.hist_save(h)
    U.ex_merge(ymd, code, day=day, kex=kex)
    return len(h["r"]), sum(1 for r in h["r"] if r[4])


def main():
    U.DELAY = 3
    now = dt.datetime.now(U.JST)
    st = load_state()
    if st["next"] < st["start"]:
        U.log("過去データの取り込みは完了しています。")
        return
    t0 = time.time()
    d = dt.datetime.strptime(st["next"], "%Y%m%d").date()
    start = dt.datetime.strptime(st["start"], "%Y%m%d").date()
    n_days = n_races = n_res = 0
    while n_days < DAYS_PER_RUN and d >= start and time.time() - t0 < TIME_LIMIT:
        ymd = d.strftime("%Y%m%d")
        try:
            r = one_day(d)
        except Exception as e:  # noqa: BLE001
            U.log(f"  {ymd}: 取り込みでエラー {type(e).__name__} {e}")
            r = None
        if r is None:
            if ymd not in st["missing"]:
                st["missing"].append(ymd)
            U.log(f"{ymd}: 取れませんでした（休場日か未公開）")
        else:
            n_races += r[0]
            n_res += r[1]
            U.log(f"{ymd}: {r[0]}レース（結果 {r[1]}）")
        n_days += 1
        d -= dt.timedelta(days=1)
        st["next"] = d.strftime("%Y%m%d")
        st["done_days"] = st.get("done_days", 0) + 1
        save_state(st)
    st["runs"] = (st.get("runs", []) + [{"at": now.strftime("%Y-%m-%dT%H:%M+09:00"), "days": n_days, "races": n_races,
                                          "results": n_res, "sec": round(time.time() - t0)}])[-40:]
    save_state(st)
    U.write_index(now)
    U.log(f"今回 {n_days}日・{n_races}レース（{round(time.time() - t0)}秒）。次は {st['next']} から")


if __name__ == "__main__":
    main()
