#!/usr/bin/env python3
"""抓 2027 年華航票價，寫進 data/fares.json（給 index.html 讀）。

只用 Python 標準函式庫。金鑰從環境變數 SERPAPI_KEY 讀取，不會寫進檔案或記錄。

- 首爾、新加坡：固定一班去程和一班回程，一次查詢拿約兩個月「週五去、週日回」的實際總價
- 西雅圖：逐週查「週四晚上 桃園→西雅圖、隔週六凌晨 溫哥華→桃園」
- 每條航線在固定的日期（update_days）一次全部更新，同一條航線的價格都是同一天查的
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---- 可以調整的設定 ----------------------------------------------------
YEAR = 2027
ORIGIN = "TPE"
AIRLINE = "CI"
ADULTS = 1
TRAVEL_CLASS = 1          # 1 經濟艙、2 豪華經濟艙、3 商務艙
ROUTES = {
    # fix：固定追蹤的去程、回程航班。改成別班時，舊航班的記錄會另外保留
    # update_days：每個月哪幾天更新。首爾、新加坡一輪各 5～6 次查詢，西雅圖一輪約 43 次
    "seoul": {"name": "首爾", "kind": "calendar", "to": "ICN", "back_from": "ICN",
              "weekday": 4, "days": 2, "fix": ("CI 160", "CI 161"),
              "update_days": (2, 6, 9, 13, 16, 20, 23, 27)},
    "singapore": {"name": "新加坡", "kind": "calendar", "to": "SIN", "back_from": "SIN",
                  "weekday": 4, "days": 2, "fix": ("CI 753", "CI 754"),
                  "update_days": (2, 6, 9, 13, 16, 20, 23, 27)},
    "seattle": {"name": "西雅圖", "kind": "openjaw", "to": "SEA", "back_from": "YVR",
                "weekday": 3, "days": 9, "update_days": (4, 16, 25),
                "out_hours": "18,23", "back_hours": "0,5"},
}
HORIZON_DAYS = 328        # Google 航班大約只能查到 330 天內
MAX_PER_RUN = 45          # 免費方案每小時上限 50 次
MAX_FAILS_IN_A_ROW = 3
MAX_EMPTY = 4             # 同一段月曆空白這麼多次，才相信真的沒有票價
TIMES_REFRESH_DAYS = 60   # 航班時刻隔幾天重新確認
# 華航促銷檔期（名稱、開始、結束、是否為預估）。官方公布後把日期改掉、True 改成 False
PROMOS = [
    ("週年慶", "2026-12-11", "2026-12-18", False),
    ("春季線上旅展", "2027-05-14", "2027-06-06", True),
    ("秋季線上旅展", "2027-10-15", "2027-11-10", True),
    ("週年慶", "2027-12-11", "2027-12-18", True),
]
MEMBER_DAY = 16           # 每月會員日；有時早上 10 點才開賣，所以當天改在 11 點多查
NOTIFY_DROP = 0.01        # 比歷史低價再便宜 1% 以上才通知，避免差幾塊錢也跳出來
# 連假降價通知：行程碰到連假的日期，票價比追蹤以來的高點低 25% 以上就通知
HOLIDAY_DROP = 0.25
HOLIDAY_AGAIN = 0.05      # 通知過之後，要再便宜 5% 才會再通知一次
HOLIDAYS = [              # 和 index.html 的 HOL 相同（人事行政總處公告的 2027 年連假）
    ("元旦", "2027-01-01", "2027-01-03"), ("春節", "2027-02-04", "2027-02-10"),
    ("228", "2027-02-27", "2027-03-01"), ("清明", "2027-04-03", "2027-04-06"),
    ("勞動節", "2027-04-30", "2027-05-02"), ("國慶", "2027-10-09", "2027-10-11"),
    ("光復節", "2027-10-23", "2027-10-25"), ("行憲紀念日", "2027-12-24", "2027-12-26"),
    ("跨年", "2027-12-31", "2028-01-02"),
]
# 航空公司的班表分夏季、冬季，起飛時間可能不同
SUMMER = (dt.date(2027, 3, 28), dt.date(2027, 10, 30))
# ------------------------------------------------------------------------

API = "https://serpapi.com/search.json"
ACCOUNT = "https://serpapi.com/account.json"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "fares.json")
TAIPEI = dt.timezone(dt.timedelta(hours=8))
COMMON = {"currency": "TWD", "gl": "tw", "hl": "zh-tw", "adults": ADULTS,
          "travel_class": TRAVEL_CLASS, "stops": 1, "include_airlines": AIRLINE}


class FatalError(Exception):
    """金鑰錯誤或額度用完：再試也沒用。"""


class EmptyCalendar(Exception):
    """月曆查詢整段空白。多半是 Google 暫時沒回資料，不能當成沒有航班。"""


class NoResult(Exception):
    """查詢成功，但這個日期沒有符合的航班。"""


def http_json(url, params, tries=3):
    """GET JSON。錯誤訊息一律不含網址，避免金鑰外洩到公開的執行記錄。"""
    full = url + "?" + urllib.parse.urlencode(params)
    last = "未知錯誤"
    for n in range(tries):
        try:
            with urllib.request.urlopen(full, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                msg = json.load(e).get("error", "")
            except Exception:
                msg = ""
            if e.code in (401, 403):
                raise FatalError("SerpApi 不接受這組金鑰，請檢查 SERPAPI_KEY") from None
            if e.code == 429:
                raise FatalError("SerpApi 額度或每小時上限用完了") from None
            last = f"HTTP {e.code} {msg}".strip()
            if e.code < 500:
                break
        except Exception as e:
            last = type(e).__name__
        if n < tries - 1:
            time.sleep(5 * (n + 1))
    raise RuntimeError(last)


def check_error(res):
    err = res.get("error")
    if not err:
        return
    if "any results" in err:
        raise NoResult(err)
    if "run out of searches" in err:
        raise FatalError("SerpApi 這個月的額度用完了")
    raise RuntimeError(err)


def d(s):
    return dt.date.fromisoformat(s)


def promo_list():
    days = [("會員日", f"{YEAR}-{m:02d}-{MEMBER_DAY}", f"{YEAR}-{m:02d}-{MEMBER_DAY}", False)
            for m in range(1, 13)]
    return [{"name": n, "from": a, "to": b, "est": e} for n, a, b, e in PROMOS + days]


def season(day):
    return "w1" if day < SUMMER[0] else "s" if day <= SUMMER[1] else "w2"


def departures(route, today):
    """這條航線現在可以查的所有出發日。"""
    last_return = today + dt.timedelta(days=HORIZON_DAYS)
    return [x for x in all_departures(route)
            if today < x and x + dt.timedelta(days=route["days"]) <= last_return]


def all_departures(route):
    day = dt.date(YEAR, 1, 1)
    day += dt.timedelta(days=(route["weekday"] - day.weekday()) % 7)
    out = []
    while day.year == YEAR:
        out.append(day)
        day += dt.timedelta(days=7)
    return out


def fixed_hours(rd, side, no):
    """固定航班的起飛小時範圍。冬夏班表時間不同，所以取涵蓋兩季的範圍。"""
    lists = [t.get(side, []) for t in rd["times"].values()]
    mine = [int(f["dep"][:2]) for fs in lists for f in fs if f["no"] == no]
    if not mine:
        return None
    lo, hi = min(mine), max(mine)
    mixed = {f["no"] for fs in lists for f in fs if lo <= int(f["dep"][:2]) <= hi} - {no}
    if mixed:
        print(f"注意：{no} 的時段裡還有 {'、'.join(sorted(mixed))}，價格可能是其中較便宜的一班")
    return f"{lo},{hi}"


def build_jobs(data, today):
    """每個 job 等於一次 SerpApi 查詢。"""
    jobs = []
    for key, route in ROUTES.items():
        rd = data["routes"][key]
        if route["kind"] == "openjaw":
            jobs += [{"id": f"{key}:{x}", "route": key, "dates": [x]}
                     for x in departures(route, today)]
            continue
        hours = [fixed_hours(rd, side, no) for side, no in zip(("out", "back"), route["fix"])]
        if not all(hours):
            print(f"{route['name']} 的班表裡找不到 {'、'.join(route['fix'])}，先不查")
            continue
        visible, days = set(departures(route, today)), all_departures(route)
        for i in range(0, len(days), 9):        # 一次查詢最多約兩個月
            part = [x for x in days[i:i + 9] if x in visible]
            if part:
                jobs.append({"id": f"{key}:{'+'.join(route['fix'])}:{i // 9}", "route": key,
                             "dates": part, "hours": hours})
    return jobs


def last_update_day(route, today):
    """最近一個應該更新的日子（含今天）。"""
    return next(x for x in (today - dt.timedelta(days=i) for i in range(62))
                if x.day in route["update_days"])


def due_jobs(jobs, data, today, left):
    """到了更新日還沒更新的航線。沒跑完或 GitHub 漏跑時，下次會自動接著做。"""
    tried, out = data["jobs"], []
    cost = {k: sum(j["route"] == k for j in jobs) for k in ROUTES}
    # 額度重置前還會遇到會員日的話，先留一輪給會員日
    reset = d(data["cycle_start"]) + dt.timedelta(days=30)
    ahead = any((today + dt.timedelta(days=i)).day == MEMBER_DAY
                for i in range(1, max(1, (reset - today).days)))
    keep = sum(cost[k] for k, r in ROUTES.items() if MEMBER_DAY in r["update_days"]) + 4 if ahead else 0
    for key, route in ROUTES.items():
        mark = last_update_day(route, today)
        if mark.day != MEMBER_DAY:
            mark -= dt.timedelta(days=1)        # 前一天剛手動跑過就不重複查
        mine = [j for j in jobs if j["route"] == key]
        todo = [j for j in mine if j["id"] not in tried or d(tried[j["id"]]) < mark]
        # 先查目前最便宜的日期，額度不夠時才不會漏掉重點
        known = data["routes"][key]["trips"]
        todo.sort(key=lambda j: min((known.get(str(x), {}).get("price") or 10**9) for x in j["dates"]))
        started = len(todo) < len(mine)         # 已經做到一半的，要把它做完
        first = not any(j["id"] in tried for j in mine)
        if (todo and not started and not first and today.day != MEMBER_DAY
                and left - len(todo) < keep):
            print(f"{route['name']} 先不更新，把額度留給 {MEMBER_DAY} 日會員日")
            data["routes"][key]["hold"] = str(next(
                x for x in (today + dt.timedelta(days=i) for i in range(1, 32)) if x.day == MEMBER_DAY))
            continue
        data["routes"][key].pop("hold", None)
        left -= len(todo)
        out += todo
    return out


def query_calendar(route, j, key, fresh=False):
    """固定去回航班（用起飛時段篩選）在一段日期內，每組來回的實際總價。"""
    dates = j["dates"]
    res = http_json(API, {
        "engine": "google_flights_calendar", "type": 1, "api_key": key,
        "departure_id": ORIGIN, "arrival_id": route["to"],
        "date_range_start": dates[0], "date_range_end": dates[-1],
        "round_trip_days": route["days"], "outbound_times": j["hours"][0],
        "return_times": j["hours"][1], **COMMON, **({"no_cache": "true"} if fresh else {})})
    try:
        check_error(res)
    except NoResult:
        raise EmptyCalendar from None
    prices = {p["outbound_date"]: p for p in res.get("prices", []) if p.get("price")}
    if not prices:
        raise EmptyCalendar
    out = {}
    for x in dates:
        p = prices.get(str(x))
        back = str(x + dt.timedelta(days=route["days"]))
        out[str(x)] = int(p["price"]) if p and p.get("return_date", back) == back else None
    return out


def itinerary(route, x):
    """整趟行程的查詢參數。"""
    back = x + dt.timedelta(days=route["days"])
    if route["kind"] == "calendar":
        return {"engine": "google_flights", "type": 1, "departure_id": ORIGIN,
                "arrival_id": route["to"], "outbound_date": str(x), "return_date": str(back),
                "show_hidden": "true", **COMMON}
    legs = [
        {"departure_id": ORIGIN, "arrival_id": route["to"], "date": str(x),
         "times": route["out_hours"]},
        {"departure_id": route["back_from"], "arrival_id": ORIGIN, "date": str(back),
         "times": route["back_hours"]},
    ]
    return {"engine": "google_flights", "type": 3, "multi_city_json": json.dumps(legs),
            "show_hidden": "true", **COMMON}


def query_flights(params, key):
    """回傳這一段所有華航直飛班次，便宜的在前面。price 是整趟票價。"""
    res = http_json(API, {**params, "api_key": key})
    try:
        check_error(res)
    except NoResult:
        return []
    out = {}
    for o in res.get("best_flights", []) + res.get("other_flights", []):
        segs = o.get("flights", [])
        if not o.get("price") or len(segs) != 1:
            continue
        no = segs[0].get("flight_number", "")
        if not no.startswith(AIRLINE + " "):
            continue
        # 時間格式是 "2027-03-12 08:05"，都是當地時間
        t0 = segs[0].get("departure_airport", {}).get("time", "")
        t1 = segs[0].get("arrival_airport", {}).get("time", "")
        plus = (d(t1[:10]) - d(t0[:10])).days if t0 and t1 else 0
        f = {"no": no, "dep": t0[11:16], "arr": t1[11:16], "plus": plus,
             "price": int(o["price"]), "token": o.get("departure_token")}
        if no not in out or f["price"] < out[no]["price"]:
            out[no] = f
    return sorted(out.values(), key=lambda f: (f["price"], f["dep"]))


def strip(flights):
    return [{k: v for k, v in f.items() if k != "token"} for f in flights]


def query_openjaw(route, j, key):
    x = j["dates"][0]
    fl = query_flights(itinerary(route, x), key)
    return {str(x): fl[0]["price"] if fl else None}


def times_todo(data, today):
    """哪些航線、哪一季的航班時刻要查：沒查過的全部查，過期的在更新日查，一天最多一個。"""
    new, stale = [], []
    for key, route in ROUTES.items():
        rd, groups = data["routes"][key], {}
        for x in departures(route, today):
            groups.setdefault(season(x), []).append(x)
        for sea, days in groups.items():
            t = rd["times"].get(sea)
            # 換季那個週末去回班表不同，不拿來當樣本
            days = [x for x in days if season(x + dt.timedelta(days=route["days"])) == sea] or days
            priced = [(rd["trips"][str(x)]["price"], x) for x in days
                      if rd["trips"].get(str(x), {}).get("price")]
            sample = min(priced)[1] if priced else days[len(days) // 2]
            if not t:
                new.append((key, sea, sample))
            elif (today.day in route["update_days"] and today.day != MEMBER_DAY
                  and (today - d(t["on"])).days >= (TIMES_REFRESH_DAYS if t["out"] else 3)):
                stale.append((t["on"], key, sea, sample))
    return new + [x[1:] for x in sorted(stale)[:1]]


def record(trips, dep, ret, price, today):
    t = trips.setdefault(dep, {"ret": ret, "price": None, "checked": None, "hist": []})
    t["price"], t["checked"], t["ret"] = price, str(today), ret
    t.pop("est", None)
    h = t["hist"]
    if h and h[-1][0] == str(today):
        h.pop()
    if not h or h[-1][1] != price or len(h[-1]) > 2:    # 只在價格變動時多記一筆
        h.append([str(today), price])
    # 歷史低價另外保存，同一天查很多次也不會漏掉低點
    if price and (not t.get("min") or price < t["min"][0]
                  or (price == t["min"][0] and len(t["min"]) > 2)):
        t["min"] = [price, str(today)]


def route_lows(data):
    """每條航線目前的歷史低價。"""
    return {k: min((t["min"][0] for t in data["routes"][k]["trips"].values() if t.get("min")),
                   default=None) for k in ROUTES}


def baselines(data):
    """上次通知時的歷史低價。每次小跌也會累積，跌滿門檻就通知。"""
    lows = route_lows(data)
    for k, rd in data["routes"].items():
        if k in lows and lows[k] and not rd.get("notified"):
            rd["notified"] = lows[k]
    return {k: data["routes"][k].get("notified") for k in ROUTES}


def md(x):
    return f"{int(x[5:7])}/{int(x[8:])}"


def holiday_of(dep, ret):
    return next((n for n, a, b in HOLIDAYS if a <= ret and b >= dep), None)


def holiday_drops(data, today):
    """今天查到、比高點低 HOLIDAY_DROP 以上的連假行程。

    高點只看實際查到的價格，不算換航班時推算的起點。
    通知過的價格記在 alert；票價回到高點的八成以上才重新計算，避免在門檻附近來回時一直通知。"""
    out = []
    for k in ROUTES:
        for dep, t in sorted(data["routes"][k]["trips"].items()):
            name, price = holiday_of(dep, t["ret"]), t["price"]
            if not name or not price or t["checked"] != str(today) or dep <= str(today):
                continue
            real = [(h[1], h[0]) for h in t["hist"] if h[1] and len(h) == 2]
            if not real:
                continue
            top = max(real)[0]
            since = min(day for p, day in real if p == top)
            if price > top * (1 - HOLIDAY_DROP + 0.05):
                t.pop("alert", None)
            if price > top * (1 - HOLIDAY_DROP):
                continue
            if t.get("alert") and price > t["alert"] * (1 - HOLIDAY_AGAIN):
                continue
            t["alert"] = price
            out.append({"route": ROUTES[k]["name"], "name": name, "dep": dep, "ret": t["ret"],
                        "price": price, "top": top, "since": since,
                        "off": int((1 - price / top) * 100 + 1e-9)})
    return sorted(out, key=lambda x: -x["off"])


def write_notice(before, data, today):
    """有新低價或連假降價就寫出通知內容，由 workflow 在 repo 開一則 issue。"""
    heads, lines = [], []
    for k, low in route_lows(data).items():
        if not (low and before.get(k) and low <= before[k] * (1 - NOTIFY_DROP)):
            continue
        name = ROUTES[k]["name"]
        data["routes"][k]["notified"] = low
        heads.append(f"{name} {low:,} 元")
        hits = sorted((t["price"], dep, t["ret"]) for dep, t in data["routes"][k]["trips"].items()
                      if t["checked"] == str(today) and t["price"]
                      and t["price"] <= before[k] * (1 - NOTIFY_DROP))
        lines += [f"### {name}：{low:,} 元", f"先前的低價是 {before[k]:,} 元，便宜了 {before[k] - low:,} 元。", ""]
        lines += [f"- {md(dep)} 去，{md(ret)} 回：{price:,} 元" for price, dep, ret in hits[:10]]
        lines += ([f"- 還有 {len(hits) - 10} 個日期"] if len(hits) > 10 else []) + [""]
    title = ["新低價：" + "、".join(heads)] if heads else []
    drops = holiday_drops(data, today)
    if drops:
        title.insert(0, "連假降價：" + "、".join(
            f"{x['route']}{x['name']} {x['price']:,} 元（降 {x['off']}%）" for x in drops[:3])
            + (f"等 {len(drops)} 個日期" if len(drops) > 3 else ""))
        lines = ["### 連假降價", ""] + [
            f"- {x['route']}{x['name']}，{md(x['dep'])} 去，{md(x['ret'])} 回：**{x['price']:,} 元**，"
            f"比 {md(x['since'])} 的高點 {x['top']:,} 元便宜 {x['top'] - x['price']:,} 元（降 {x['off']}%）"
            for x in drops] + [""] + lines
    if title:
        send_notice("；".join(title), lines)


def send_notice(title, lines):
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    page = f"https://{owner}.github.io/{repo}/" if repo else ""
    body = ([f"@{owner}"] if owner else []) + ["", *lines, f"[打開票價網頁]({page})",
            "", "價格隨時會變動，下單前請到華航官網確認。"]
    folder = os.environ.get("RUNNER_TEMP", ".")
    with open(os.path.join(folder, "notice_title.txt"), "w", encoding="utf-8") as f:
        f.write(title)
    with open(os.path.join(folder, "notice_body.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(body))
    print("通知：", title)


def switch_flights(route, rd):
    """換成固定航班時，把先前的記錄收進 old，並用已知價格推算出起點。

    推算：去程那班的最低總價 + 回程那班的最低總價 - 不分時段的最低總價。
    推算的價格在變動記錄和歷史低價裡多一個 1，網頁會標「約」。"""
    fix = list(route["fix"])
    if rd.get("fix") == fix:
        return
    old = rd.setdefault("old", {})
    old["+".join(rd["fix"]) if rd.get("fix") else "all"] = {
        "trips": rd["trips"], "flights": rd.get("flights", {}), "best": rd["best"]}
    rd.pop("notified", None)
    back = old.pop("+".join(fix), None)
    if back:                                    # 換回以前追蹤過的組合，接著記錄
        rd.update(fix=fix, trips=back["trips"], best=back["best"], flights={})
        return
    base, trips = old.get("all", {}), {}
    fl = base.get("flights", {})
    for dep, a in base.get("trips", {}).items():
        o, b = (fl.get(no, {}).get("trips", {}).get(dep) for no in fix)
        if not (a and o and b and a["price"] and o["price"] and b["price"]):
            continue
        price = max(o["price"] + b["price"] - a["price"], o["price"], b["price"])
        day = min(o["checked"], b["checked"], a["checked"])
        trips[dep] = {"ret": a["ret"], "price": price, "checked": day, "est": 1,
                      "hist": [[day, price, 1]], "min": [price, day, 1]}
    rd.update(fix=fix, trips=trips, best=[], flights={})
    if trips:
        low = min((t["price"], dep) for dep, t in trips.items())
        rd["best"] = [[min(t["checked"] for t in trips.values()), *low]]


def update_best(route_data, today):
    live = [(t["price"], dep) for dep, t in route_data["trips"].items()
            if t["price"] and dep > str(today)]
    if not live:
        return
    price, dep = min(live)
    b = route_data["best"]
    if b and b[-1][0] == str(today):
        b.pop()
    b.append([str(today), price, dep])


def load():
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    data.setdefault("jobs", {})
    data.setdefault("empty", {})
    data.setdefault("routes", {})
    for key, r in ROUTES.items():
        rd = data["routes"].setdefault(key, {"trips": {}, "best": []})
        rd.setdefault("times", {})
        rd.setdefault("flights", {})
        for group in [rd["trips"]] + [f["trips"] for f in rd["flights"].values()]:
            for t in group.values():            # 舊版沒有存歷史低價，從變動記錄補
                seen = [(h[1], h[0]) for h in t["hist"] if h[1]]
                if seen and not t.get("min"):
                    t["min"] = list(min(seen))
        for t in rd["trips"].values():          # 舊版欄位
            t.pop("fl", None)
            t.pop("fl_try", None)
        if r["kind"] == "calendar":
            switch_flights(r, rd)
        rd.update(update_days=list(r["update_days"]), name=r["name"], to=r["to"], back_from=r["back_from"], days=r["days"])
    return data


def save(data):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)


def main():
    if os.environ.get("TEST_NOTICE") == "true":
        send_notice("測試通知", ["看到這則通知，代表通知設定成功。這次沒有查詢票價。", ""])
        return 0
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        print("找不到 SERPAPI_KEY，請到 GitHub 的 Settings → Secrets and variables → Actions 新增")
        return 1
    now = dt.datetime.now(TAIPEI)
    today = now.date()
    data = load()
    if (today.day == MEMBER_DAY and now.hour < 10
            and os.environ.get("GITHUB_EVENT_NAME") == "schedule"):
        print("今天是會員日，等 11 點多促銷開賣後再查")
        return 0

    try:
        acc = http_json(ACCOUNT, {"api_key": key})
    except (FatalError, RuntimeError) as e:
        print("讀不到 SerpApi 帳號資料：", e)
        return 1
    left = int(acc.get("total_searches_left") or 0)
    lows = baselines(data)
    renewed = False
    if left > data.get("left", 0) or not data.get("cycle_start"):
        data["cycle_start"] = str(today)        # 額度變多，代表新的一期開始
        renewed = True
    print(f"SerpApi 剩 {left} 次")
    st = {"used": 0, "ok": 0, "fails": 0, "row": 0, "stop": False}
    cap = min(MAX_PER_RUN, left)
    errors = []

    def checkpoint(key_):
        update_best(data["routes"][key_], today)
        data.update(updated_at=now.isoformat(timespec="minutes"), left=left - st["used"])
        save(data)                              # 每查一次就存，中途失敗也不會白費

    def attempt(label, fn):
        """執行一次查詢；失敗只記錄，不影響其他查詢。"""
        try:
            got = fn()
        except FatalError as e:
            errors.append(str(e))
            print("停止：", e)
            st.update(fails=st["fails"] + 1, stop=True)
            return None
        except Exception as e:
            errors.append(f"{label}：{e}")
            print("失敗：", label, e)
            st.update(fails=st["fails"] + 1, row=st["row"] + 1)
            if st["row"] >= MAX_FAILS_IN_A_ROW:
                print("連續失敗太多次，先停下來，避免浪費額度")
                st["stop"] = True
            return None
        st.update(used=st["used"] + 1, ok=st["ok"] + 1, row=0)
        return got

    def run_times():
        for rkey, sea, x in times_todo(data, today):
            if st["stop"] or st["used"] + 2 > cap:
                return
            route, rd = ROUTES[rkey], data["routes"][rkey]
            label = f"{route['name']} {x} 航班時刻"
            params = itinerary(route, x)
            out = attempt(label, lambda: query_flights(params, key))
            if out is None:
                continue
            back = None
            # 用固定的去程來查回程，順便得到這個組合的實際總價，拿來核對月曆查詢
            want = route.get("fix", [None])[0]
            via = next((f for f in out if f["no"] == want), out[0] if out else {})
            if via.get("token"):
                back = attempt(label + "（回程）", lambda: query_flights(
                    {**params, "departure_token": via["token"]}, key))
            if not out and rd["times"].get(sea, {}).get("out"):
                out, back = rd["times"][sea]["out"], rd["times"][sea]["back"]   # 查不到就沿用
            rd["times"][sea] = {"on": str(today), "date": str(x), "out": strip(out),
                                "back": strip(back or []), "via": via.get("no")}
            print("完成：", label, " ".join(f"{f['no']} {f['dep']}" for f in out + (back or [])))
            checkpoint(rkey)

    def run_prices(todo):
        for j in todo:
            if st["stop"] or st["used"] >= cap:
                return
            route, rd = ROUTES[j["route"]], data["routes"][j["route"]]
            label = f"{route['name']} {j['dates'][0]}" + (
                f"～{j['dates'][-1]}（{'＋'.join(route['fix'])}）" if "hours" in j else "")
            blank = object()

            def call(fresh):
                try:
                    return query_calendar(route, j, key, fresh)
                except EmptyCalendar:
                    return blank

            if "hours" not in j:
                got = attempt(label, lambda: query_openjaw(route, j, key))
            else:
                got = attempt(label, lambda: call(False))
                if got is blank and st["used"] < cap:       # 空白就馬上重查一次
                    got = attempt(label + "（重查）", lambda: call(True))
            if got is None:
                continue
            if got is blank:
                n = data["empty"][j["id"]] = data["empty"].get(j["id"], 0) + 1
                print("空白：", label, f"第 {n} 次，之後再查")
                if n < MAX_EMPTY:
                    continue
                got = {str(x): None for x in j["dates"]}
            else:
                data["empty"].pop(j["id"], None)
            for dep, price in got.items():
                record(rd["trips"], dep, str(d(dep) + dt.timedelta(days=route["days"])),
                       price, today)
            data["jobs"][j["id"]] = str(today)
            print("完成：", label, " ".join(f"{k[5:]}={v}" for k, v in got.items()))
            for t in rd["times"].values() if "hours" in j else []:     # 兩種查法互相核對
                one = next((f["price"] for f in t["back"] if f["no"] == route["fix"][1]), None)
                if one and t.get("via") == route["fix"][0] and t["date"] in got:
                    print(f"  核對 {t['date']}：{t['on']} 單日查詢 {one}，這次月曆 {got[t['date']]}")
            checkpoint(j["route"])

    run_times()
    jobs = build_jobs(data, today)
    held = [rd.get("hold") for rd in data["routes"].values()]
    todo = due_jobs(jobs, data, today, left - st["used"])
    changed = renewed or held != [rd.get("hold") for rd in data["routes"].values()]
    room = cap - st["used"]
    print(f"今天要查 {len(todo)} 次" + (f"，這次先做 {room} 次" if len(todo) > room else ""))
    run_prices(todo)
    if not st["used"] and not st["fails"] and not changed:
        return 0                                # 今天不是更新日，不動資料
    left -= st["used"]
    ok, fails = st["ok"], st["fails"]

    live = {j["id"] for j in jobs}
    data["jobs"] = {k: v for k, v in data["jobs"].items() if k in live}
    data["empty"] = {k: v for k, v in data["empty"].items() if k in live}
    data.pop("spent", None)
    data.update(errors=errors[:5], left=left, year=YEAR, promos=promo_list(),
                last_run=now.isoformat(timespec="minutes"),
                horizon=str(today + dt.timedelta(days=HORIZON_DAYS)))
    write_notice(lows, data, today)
    save(data)
    print(f"結束：成功 {ok}、失敗 {fails}，剩餘額度約 {left} 次")
    return 1 if fails and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
