#!/usr/bin/env python3
"""每天看一次華航官網票價頁的最低價，明顯降價時通知，不使用 SerpApi 的查詢次數。

官網列的是不分班次、不限天數的來回最低價，看不到指定航班，所以只當「促銷可能開始了」的提醒。
只記錄每個城市的最低價數字，不保存官網的內容。結果寫進 data/official.json。
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request

import fetch_fares as ff

URL = "https://flights.china-airlines.com/zh-tw/flights-from-{}-to-{}"
AGENT = "tickets-fare-watch/1.0 (+https://github.com/{})"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "official.json")
DROP = 0.03               # 比最近的價位低 3% 以上才通知
SETTLE = 3                # 漲價要連續 3 天才算新的價位，避免官網偶爾少列便宜日期時誤報
KEEP = 400                # 每個城市保留幾天的記錄
FAIL_DAYS = 7             # 連續這麼多天讀不到就通知一次

HOME_CITY = {"TPE": "taipei", "TSA": "taipei", "KHH": "kaohsiung", "RMQ": "taichung"}
CITY = {
    "ICN": ("首爾", "seoul"), "GMP": ("首爾", "seoul"), "PUS": ("釜山", "busan"),
    "NRT": ("東京", "tokyo"), "HND": ("東京", "tokyo"), "KIX": ("大阪", "osaka-"),
    "FUK": ("福岡", "fukuoka"), "NGO": ("名古屋", "nagoya"), "CTS": ("札幌", "sapporo"),
    "OKA": ("沖繩", "okinawa"), "HIJ": ("廣島", "hiroshima"), "KMJ": ("熊本", "kumamoto"),
    "TAK": ("高松", "takamatsu"), "TOY": ("富山", "toyama"), "KOJ": ("鹿兒島", "kagoshima"),
    "HKG": ("香港", "hong-kong"), "PVG": ("上海", "shanghai"), "PEK": ("北京", "beijing"),
    "SIN": ("新加坡", "singapore"), "BKK": ("曼谷", "bangkok"), "CNX": ("清邁", "chiang-mai"),
    "KUL": ("吉隆坡", "kuala-lumpur"), "PEN": ("檳城", "penang"), "CGK": ("雅加達", "jakarta"),
    "DPS": ("峇里島", "bali-denpasar"), "SGN": ("胡志明市", "ho-chi-minh-city"),
    "HAN": ("河內", "hanoi"), "DAD": ("峴港", "da-nang"), "MNL": ("馬尼拉", "manila"),
    "CEB": ("宿霧", "cebu"), "ROR": ("帛琉", "koror"), "SEA": ("西雅圖", "seattle"),
    "YVR": ("溫哥華", "vancouver"), "SFO": ("舊金山", "san-francisco"), "ONT": ("安大略", "ontario"),
    "PHX": ("鳳凰城", "phoenix"), "JFK": ("紐約", "new-york"), "LHR": ("倫敦", "london"),
    "FRA": ("法蘭克福", "frankfurt"), "AMS": ("阿姆斯特丹", "amsterdam"), "VIE": ("維也納", "vienna"),
    "PRG": ("布拉格", "prague"), "FCO": ("羅馬", "rome"), "SYD": ("雪梨", "sydney"),
    "BNE": ("布里斯本", "brisbane"), "MEL": ("墨爾本", "melbourne-"), "AKL": ("奧克蘭", "auckland"),
}


def targets():
    """要看的城市：[代號, 出發機場, 目的地機場, 路線名稱, 是不是只能參考]。"""
    out = {}
    for r in ff.ROUTES.values():
        openjaw = r["to"] != r["back_from"]
        for to in dict.fromkeys((r["to"], r["back_from"])):
            if r["from"] not in HOME_CITY or to not in CITY:
                print(f"官網票價頁沒有設定 {r['from']} 到 {to}，略過")
                continue
            out.setdefault(f"{r['from']}-{to}", (r["from"], to, r["name"], openjaw))
    return out


def lowest(html, home, to, year):
    """頁面上這條航線最便宜的來回票：(價格, 去, 回)。整頁讀不到票價時丟出錯誤。"""
    found = [(int(p.replace(",", "")), a.replace("/", "-"), b.replace("/", "-")) for p, a, b in
             ((m[3], m[1], m[2]) for m in re.finditer(
                 re.escape(home) + r"\W{1,12}" + re.escape(to)
                 + r", \w+ \d{4}, ([\d/]{10}) \W ([\d/]{10}): 從 TWD ?([\d,]+)", html))]

    def walk(x):
        if isinstance(x, dict):
            if (x.get("originAirportCode") == home and x.get("destinationAirportCode") == to
                    and x.get("flightType") == "ROUND_TRIP" and x.get("currencyCode") == "TWD"
                    and x.get("totalPrice") and x.get("departureDate") and x.get("returnDate")):
                found.append((int(x["totalPrice"]), x["departureDate"], x["returnDate"]))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if m:
        walk(json.loads(m[1]))
    if not found:
        raise ValueError("頁面上找不到票價")
    return min((x for x in found if x[1][:4] == str(year)), default=None)


def fetch(home, to):
    req = urllib.request.Request(
        URL.format(HOME_CITY[home], CITY[to][1]),
        headers={"User-Agent": AGENT.format(os.environ.get("GITHUB_REPOSITORY", "105294cm/tickets"))})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def update(rec, day, low):
    """記下今天的最低價；比最近的價位低 DROP 以上時，回傳原本的價位。

    ref 是「最近的價位」：連續 SETTLE 天都比較貴才往上調，通知後改成新的低價。
    小幅度的下跌不會改變 ref，所以分幾次慢慢跌也會累積到門檻。"""
    price = low[0]
    hist = rec.setdefault("hist", [])
    if hist and hist[-1][0] == day:
        hist.pop()
    hist.append([day, price])
    del hist[:-KEEP]
    rec.update(price=price, dep=low[1], ret=low[2], checked=day)
    rec.pop("fail", None)
    ref = rec.get("ref")
    if not ref:
        rec["ref"] = price
        return None
    if price <= ref * (1 - DROP):
        rec["ref"] = price
        return ref
    recent = [p for _, p in hist[-SETTLE:]]
    if len(recent) == SETTLE and min(recent) > ref:
        rec["ref"] = min(recent)
    return None


def notice(drops):
    title = "華航官網降價：" + "、".join(f"{x['city']} {x['price']:,} 元" for x in drops)
    lines = ["官網的最低價明顯下降，可能是促銷開始，也可能是燃油附加費調降。", ""]
    for x in drops:
        lines += [f"### {x['city']}來回 {x['price']:,} 元起",
                  f"比最近的 {x['was']:,} 元便宜 {x['was'] - x['price']:,} 元，"
                  f"例如 {ff.md(x['dep'])} 去、{ff.md(x['ret'])} 回。",
                  f"[看官網票價]({x['url']})"]
        if x["ref_only"]:
            lines.append(f"（{x['route']}的行程去回不同機場，官網沒有這種票價，只能當參考）")
        lines.append("")
    lines += ["這是不分班次的最低價。你指定的航班要等票價網頁下次更新，或直接到官網查。", ""]
    ff.send_notice(title, lines, "official")


def main():
    try:
        ff.setup()
    except (ff.ConfigError, OSError) as e:
        print("設定檔有問題：", e)
        return 1
    day = str(dt.datetime.now(ff.TAIPEI).date())
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if data.get("year") != ff.YEAR:             # 換年份就重新開始記
        data = {"year": ff.YEAR, "cities": {}}
    cities, drops, broken = data["cities"], [], []
    for n, (key, (home, to, route, openjaw)) in enumerate(targets().items()):
        rec = cities.setdefault(key, {})
        if rec.get("checked") == day:           # 同一天的第二批排程不用再看
            continue
        if n:
            time.sleep(3)
        try:
            low = lowest(fetch(home, to), home, to, ff.YEAR)
        except Exception as e:
            print(f"讀不到 {CITY[to][0]}：{type(e).__name__} {e}")
            fail = rec.setdefault("fail", {"since": day})
            if not fail.get("told") and (ff.d(day) - ff.d(fail["since"])).days >= FAIL_DAYS:
                fail["told"] = True
                broken.append(CITY[to][0])
            continue
        if low is None:
            print(f"{CITY[to][0]}：官網還沒有 {ff.YEAR} 年的票價")
            rec["checked"] = day
            rec.pop("fail", None)
            continue
        was = update(rec, day, low)
        print(f"{CITY[to][0]}：{low[0]:,} 元（{low[1]} 去、{low[2]} 回），最近的價位 {rec['ref']:,} 元"
              + (f"，比 {was:,} 元降了" if was else ""))
        if was:
            drops.append({"city": CITY[to][0], "route": route, "ref_only": openjaw, "was": was, "price": low[0],
                          "dep": low[1], "ret": low[2], "url": URL.format(HOME_CITY[home], CITY[to][1])})
    if drops:
        notice(drops)
    elif broken:
        ff.send_notice("華航官網票價頁讀不到", [
            f"已經 {FAIL_DAYS} 天讀不到 {'、'.join(broken)} 的官網最低價，官網可能改版了。",
            "指定航班的查價不受影響。", ""], "official")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(OUT + ".tmp", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
