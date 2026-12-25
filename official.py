#!/usr/bin/env python3
"""一天看幾次華航官網，不使用 SerpApi 的查詢次數。

1. 票價頁的最低價：明顯降價時通知，並讓 fetch_fares.py 馬上抽查這條航線的指定航班。
   官網列的是不分班次、不限天數的來回最低價，所以只當「促銷可能開始了」的提醒。
2. 小花GO 限時優惠：出現 config.json 裡的航線、而且還來得及出發時通知。

只記錄每個城市的最低價數字，以及通知過哪些優惠的編號，不保存官網的內容。結果寫進 data/official.json。
"""
import datetime as dt
import hashlib
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.request

import fetch_fares as ff

URL = "https://flights.china-airlines.com/zh-tw/flights-from-{}-to-{}"
GO_URL = "https://flights.china-airlines.com/zh-tw/limited-time_seats_sale"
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
    """要看的城市：代號 → (出發機場, 目的地機場, 路線名稱, 是不是只能參考, 哪些航線用到)。"""
    out = {}
    for rkey, r in ff.ROUTES.items():
        openjaw = r["to"] != r["back_from"]
        for to in dict.fromkeys((r["to"], r["back_from"])):
            if r["from"] not in HOME_CITY or to not in CITY:
                print(f"官網票價頁沒有設定 {r['from']} 到 {to}，略過")
                continue
            out.setdefault(f"{r['from']}-{to}", (r["from"], to, r["name"], openjaw, []))[4].append(rkey)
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


def fetch(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": AGENT.format(os.environ.get("GITHUB_REPOSITORY", "105294cm/tickets"))})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def page(home, to):
    return URL.format(HOME_CITY[home], CITY[to][1])


def update(rec, day, low):
    """記下今天的最低價；比最近的價位低 DROP 以上時，回傳原本的價位。

    ref 是「最近的價位」：連續 SETTLE 天都比較貴才往上調，通知後改成新的低價。
    小幅度的下跌不會改變 ref，所以分幾次慢慢跌也會累積到門檻。"""
    price = low[0]
    hist = rec.setdefault("hist", [])
    if hist and hist[-1][0] == day:             # 一天看好幾次，記當天最低的
        hist[-1][1] = min(hist[-1][1], price)
    else:
        hist.append([day, price])
    del hist[:-KEEP]
    if price != rec.get("price") or rec.get("checked") != day:
        rec.update(dep=low[1], ret=low[2])
    rec.update(price=price, checked=day)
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


def dates_in(text):
    """「2027/01/07-01/09、2027/01/11」→ 裡面寫到的日期；沒寫年份的沿用前一個。"""
    out, year = [], None
    for y, m, day in re.findall(r"(?<![\d/])(?:(\d{4})/)?(\d{1,2})/(\d{1,2})(?![\d/])", text):
        year = int(y) if y else year
        try:
            if year:
                out.append(str(dt.date(year, int(m), int(day))))
        except ValueError:
            pass
    return out


def go_items(html):
    """小花GO 頁面上的每一檔優惠，只取航線、班次、日期和價格。"""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    text = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text)))
    out = []
    for m in re.finditer(r"\b([A-Z]{3}) [^A-Z⇄]{1,16}⇄ ?([A-Z]{3}) [^A-Z⇄]{1,16}?(?:適用|指定)航班((?:(?!⇄).){1,800}?)立即購票", text):
        home, to, body = m[1], m[2], m[3]
        when, _, sale = body.partition("銷售期間")
        nos = []
        for a, b in re.findall(r"CI ?(\d{2,4})(?: ?- ?(\d{2,4}))?", body):
            nos += [f"CI {x}" for x in (a, b) if x]
        fly = dates_in(when)
        out.append({"home": home, "to": to, "flights": list(dict.fromkeys(nos)), "dates": fly,
                    "now": "即日起" in when, "last": max(fly, default=None), "until": max(dates_in(sale), default=None),
                    "prices": [f"{k} {p} 元" for k, p in re.findall(
                        r"(單程未稅|來回未稅|單程含稅|來回含稅|單程|來回) ?(?:TWD|NT\$) ?([\d,]+)", body)],
                    "miles": "哩程放大" in body})
    return out


def go_new(html, seen, day):
    """config.json 裡的航線、還來得及出發、而且沒通知過的優惠。通知過的編號記在 seen。"""
    out = []
    for x in go_items(html):
        routes = [r for r in ff.ROUTES.values() if x["home"] == r["from"] and x["to"] in (r["to"], r["back_from"])]
        if not routes or not x["last"] or x["last"] <= day or (x["until"] and x["until"] < day):
            continue
        code = hashlib.sha1(json.dumps([x[k] for k in ("home", "to", "flights", "dates", "prices")],
                                       ensure_ascii=False).encode()).hexdigest()[:12]
        if code not in seen:
            seen[code] = day
            mine = [no for r in routes for no in r["fix"] if no in x["flights"]]
            first = min(y for y in x["dates"] if y > day)
            out.append({**x, "city": CITY[x["to"]][0] if x["to"] in CITY else routes[0]["name"], "mine": mine,
                        "jaw": any(r["to"] != r["back_from"] for r in routes),
                        "span": (f"{ff.md(x['last'])} 以前" if x["now"] else ff.md(first) if first == x["last"]
                                 else f"{ff.md(first)} 到 {ff.md(x['last'])} 之間")})
    for code in [c for c, on in seen.items() if (ff.d(day) - ff.d(on)).days > 200]:
        del seen[code]
    return out


def notice(drops, offers):
    title, lines = [], []
    if drops:
        title.append("華航官網降價：" + "、".join(f"{x['city']} {x['price']:,} 元" for x in drops))
        lines += ["官網的最低價明顯下降，可能是促銷開始，也可能是燃油附加費調降。", ""]
    for x in drops:
        lines += [f"### {x['city']}來回 {x['price']:,} 元起",
                  f"比最近的 {x['was']:,} 元便宜 {x['was'] - x['price']:,} 元，"
                  f"例如 {ff.md(x['dep'])} 去、{ff.md(x['ret'])} 回。",
                  f"[看官網票價]({x['url']})"]
        if x["ref_only"]:
            lines.append(f"（{x['route']}的行程去回不同機場，官網沒有這種票價，只能當參考）")
        lines.append("")
    if drops:
        lines += ["這是不分班次的最低價。你的航班會接著抽查，結果看票價網頁。", ""]
    if offers:
        title.append("小花GO 限時優惠：" + "、".join(dict.fromkeys(x["city"] for x in offers)))
    for x in offers:
        lines += [f"### 小花GO：{x['city']}",
                  f"出發日：{x['span']}（不一定每天都有，以官網為準）",
                  "適用航班：" + ("、".join(x["flights"]) or "看官網") + ("，包含你指定的班次" if x["mine"] else "")]
        lines.append("、".join(x["prices"]) + " 起" if x["prices"]
                     else "沒有列出票價" + ("，優惠是哩程折抵加碼" if x["miles"] else ""))
        lines.append(f"賣到 {ff.md(x['until'])}" if x["until"] else "賣完為止")
        if x["jaw"]:
            lines.append("你的行程去回不同機場，這檔不一定適用，先看官網條件")
        lines += [f"[看官網的小花GO]({GO_URL})", ""]
    ff.send_notice("；".join(title), lines, "official")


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
    before = json.dumps(data, sort_keys=True)
    if data.get("year") != ff.YEAR:             # 換年份就重新開始記
        data = {"year": ff.YEAR, "cities": {}, "go": data.get("go", {})}
    cities, drops, hits, broken = data["cities"], [], [], []
    for key, (home, to, route, openjaw, rkeys) in targets().items():
        rec = cities.setdefault(key, {})
        try:
            low = lowest(fetch(page(home, to)), home, to, ff.YEAR)
        except Exception as e:
            print(f"讀不到 {CITY[to][0]}：{type(e).__name__} {e}")
            fail = rec.setdefault("fail", {"since": day})
            if not fail.get("told") and (ff.d(day) - ff.d(fail["since"])).days >= FAIL_DAYS:
                fail["told"] = True
                broken.append(CITY[to][0])
            low = False
        time.sleep(3)
        if low is False:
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
            hits += rkeys
            drops.append({"city": CITY[to][0], "route": route, "ref_only": openjaw, "was": was, "price": low[0],
                          "dep": low[1], "ret": low[2], "url": page(home, to)})
    offers = []
    try:
        html = fetch(GO_URL)
        offers = go_new(html, data.setdefault("go", {}), day)
        print(f"小花GO：頁面上 {len(go_items(html))} 檔，有你的航線 {len(offers)} 檔新的")
    except Exception as e:
        print(f"讀不到小花GO：{type(e).__name__} {e}")
    if drops or offers:
        notice(drops, offers)
    elif broken:
        ff.send_notice("華航官網票價頁讀不到", [
            f"已經 {FAIL_DAYS} 天讀不到 {'、'.join(broken)} 的官網最低價，官網可能改版了。",
            "指定航班的查價不受影響。", ""], "official")
    if hits:                                    # 讓接下來的 fetch_fares.py 馬上抽查這些航線
        with open(os.path.join(os.environ.get("RUNNER_TEMP", "."), "official_hits.json"), "w") as f:
            json.dump(list(dict.fromkeys(hits)), f)
    if json.dumps(data, sort_keys=True) != before:
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(OUT + ".tmp", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
