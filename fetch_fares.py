#!/usr/bin/env python3
"""抓 2027 年華航票價，寫進 data/fares.json（給 index.html 讀）。

只用 Python 標準函式庫。金鑰從環境變數 SERPAPI_KEY 讀取，不會寫進檔案或記錄。

- 先查每條航線各季班表有哪些航班（去程、回程各算一次搜尋）
- 首爾、新加坡：每個航班各做月曆查詢，一次拿約兩個月，只留「週五去、週日回」
- 西雅圖：逐週查「週四晚上 桃園→西雅圖、隔週六凌晨 溫哥華→桃園」
- 每天能查幾次由 SerpApi 剩餘額度決定，最久沒更新的日期先查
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
    "seoul": {"name": "首爾", "kind": "calendar", "to": "ICN", "back_from": "ICN",
              "weekday": 4, "days": 2, "refresh_days": 7},
    "singapore": {"name": "新加坡", "kind": "calendar", "to": "SIN", "back_from": "SIN",
                  "weekday": 4, "days": 2, "refresh_days": 7},
    "seattle": {"name": "西雅圖", "kind": "openjaw", "to": "SEA", "back_from": "YVR",
                "weekday": 3, "days": 9, "refresh_days": 14,
                "out_hours": "18,23", "back_hours": "0,5"},
}
HORIZON_DAYS = 328        # Google 航班大約只能查到 330 天內
MAX_PER_RUN = 45          # 免費方案每小時上限 50 次
MAX_FAILS_IN_A_ROW = 3
MAX_EMPTY = 4             # 同一段月曆空白這麼多次，才相信真的沒有票價
TRACK_SIDES = ("out", "back")   # 逐航班追蹤去程和回程；只留 "out" 可以省一半查詢量
TIMES_REFRESH_DAYS = 30   # 航班時刻隔幾天重新確認
# 華航促銷檔期（名稱、開始、結束、是否為預估）。官方公布後把日期改掉、True 改成 False
PROMOS = [
    ("週年慶", "2026-12-11", "2026-12-18", False),
    ("春季線上旅展", "2027-05-14", "2027-06-06", True),
    ("秋季線上旅展", "2027-10-15", "2027-11-10", True),
    ("週年慶", "2027-12-11", "2027-12-18", True),
]
MEMBER_DAY = 16           # 每月會員日；有時早上 10 點才開賣，所以當天排在 11 點多查
PROMO_EXTRA_MEMBER = 14   # 會員日多查幾次
PROMO_EXTRA_SEASON = 6    # 大檔前 8 天，每天多查幾次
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


def promo_extra(today):
    """今天因為促銷要多查幾次。"""
    if today.day == MEMBER_DAY:
        return PROMO_EXTRA_MEMBER
    if any(0 <= (today - d(a)).days < 8 and today <= d(b) for _, a, b, _ in PROMOS):
        return PROMO_EXTRA_SEASON
    return 0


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


def windows(route, today, side):
    """把出發日切成同一季、最多 9 週的區段，一段等於一次月曆查詢。

    回程看的是回程那天屬於哪一季，因為換季那個週末去回的班表不同。"""
    shift = dt.timedelta(days=route["days"] if side == "back" else 0)
    visible = set(departures(route, today))
    by_season = {}
    for x in all_departures(route):
        by_season.setdefault(season(x + shift), []).append(x)
    out = []
    for sea, days in by_season.items():
        for i in range(0, len(days), 9):
            part = [x for x in days[i:i + 9] if x in visible]
            if part:
                out.append((f"{sea}{i // 9}", sea, part))
    return out


def build_jobs(data, today):
    """每個 job 等於一次 SerpApi 查詢。"""
    jobs = []
    for key, route in ROUTES.items():
        rd = data["routes"][key]
        if route["kind"] == "openjaw":
            jobs += [{"id": f"{key}:{x}", "route": key, "group": key, "dates": [x],
                      "trips": [rd["trips"]]} for x in departures(route, today)]
            continue
        for side in TRACK_SIDES:
            for wid, sea, days in windows(route, today, side):
                hours = {}          # 同一小時起飛的航班無法分開查，共用同一個結果
                for f in rd["times"].get(sea, {}).get(side, []):
                    hours.setdefault(int(f["dep"][:2]), []).append(f["no"])
                for h, nos in sorted(hours.items()):
                    jobs.append({
                        "id": f"{key}:{side}:{h}:{wid}", "route": key, "side": side,
                        "hour": h, "season": sea, "nos": nos, "dates": days,
                        "group": f"{key}:{side}:{nos[0]}",
                        "trips": [flight_trips(rd, no, side) for no in nos]})
    return jobs


def flight_trips(rd, no, side):
    return rd["flights"].setdefault(no, {"side": side, "trips": {}})["trips"]


def job_low(j):
    ps = [t[str(x)]["price"] for t in j["trips"] for x in j["dates"]
          if t.get(str(x), {}).get("price")]
    return min(ps) if ps else float("inf")


def pick_jobs(jobs, data, today, left, renewal):
    """沒查過的先查；其餘按「過期程度」排，有低價的區段查得比較勤。"""
    tried = data["jobs"]
    fresh = [j for j in jobs if j["id"] not in tried
             or any(not any(str(x) in t for x in j["dates"]) for t in j["trips"])]
    days_left = 30
    if renewal:
        days_left = max(1, (d(renewal[:10]) - today).days)
    elif data.get("cycle_start"):
        days_left = max(1, 30 - (today - d(data["cycle_start"])).days)
    # 這一期額度內還會遇到會員日的話，先把那天要多查的次數留下來
    ahead = any((today + dt.timedelta(days=i)).day == MEMBER_DAY for i in range(1, days_left))
    usable = left - (PROMO_EXTRA_MEMBER if ahead else 0)
    pace = max(1, usable // days_left) if usable > 0 else 0

    groups = {}
    for j in jobs:
        groups.setdefault(j["group"], []).append(j)
    cheap = set()
    for g in groups.values():
        g.sort(key=job_low)
        cheap |= {j["id"] for j in g[:max(1, len(g) // 3)]}

    fresh_ids = {j["id"] for j in fresh}

    def overdue(j):
        every = ROUTES[j["route"]]["refresh_days"] * (0.6 if j["id"] in cheap else 1.4)
        # 區段裡有剛開賣、還沒查過的日期就提前一些，但不特地為一天多花一次查詢
        new = any(str(x) not in t for t in j["trips"] for x in j["dates"])
        return (today - d(tried[j["id"]])).days / every * (1.5 if new else 1)

    old = [j for j in jobs if j["id"] not in fresh_ids and d(tried[j["id"]]) < today]
    old.sort(key=overdue, reverse=True)
    if promo_extra(today):
        # 促銷日先查各航班最便宜的區段，看有沒有降價
        wave = {}
        for g in groups.values():
            for i, j in enumerate(g):
                wave[j["id"]] = i if "nos" in j else i // 3
        old.sort(key=lambda j: wave[j["id"]])
    return fresh, old, pace, days_left


def query_calendar(route, j, key, fresh=False):
    """這個航班（以起飛的那一小時篩選）在一段日期內，每組來回的最低總價。"""
    dates = j["dates"]
    times = "outbound_times" if j["side"] == "out" else "return_times"
    res = http_json(API, {
        "engine": "google_flights_calendar", "type": 1, "api_key": key,
        "departure_id": ORIGIN, "arrival_id": route["to"],
        "date_range_start": dates[0], "date_range_end": dates[-1],
        "round_trip_days": route["days"], times: f"{j['hour']},{j['hour']}", **COMMON,
        **({"no_cache": "true"} if fresh else {})})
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
    """哪些航線、哪一季的航班時刻要查：沒查過的全部查，過期的一天最多一個。"""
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
            elif (today - d(t["on"])).days >= (TIMES_REFRESH_DAYS if t["out"] else 3):
                stale.append((t["on"], key, sea, sample))
    return new + [x[1:] for x in sorted(stale)[:1]]


def record(trips, dep, ret, price, today):
    t = trips.setdefault(dep, {"ret": ret, "price": None, "checked": None, "hist": []})
    t["price"], t["checked"], t["ret"] = price, str(today), ret
    h = t["hist"]
    if h and h[-1][0] == str(today):
        h.pop()
    if not h or h[-1][1] != price:      # 只在價格變動時多記一筆
        h.append([str(today), price])
    # 歷史低價另外保存，同一天查很多次也不會漏掉低點
    if price and (not t.get("min") or price < t["min"][0]):
        t["min"] = [price, str(today)]


def update_any(route, rd, dates, today):
    """不分時段的價格：當天所有去程航班裡最便宜的。

    有去程航班還沒查到時，改用去程、回程所有已知價格的最低價，它們都是整趟總價。"""
    for x in dates:
        nos = [f["no"] for f in rd["times"].get(season(x), {}).get("out", [])]
        got = [rd["flights"].get(no, {}).get("trips", {}).get(str(x)) for no in nos]
        if not got or not all(got):
            got = [f["trips"].get(str(x)) for f in rd["flights"].values()]
        got = [t for t in got if t]
        if got:
            ps = [t["price"] for t in got if t["price"]]
            record(rd["trips"], str(x), str(x + dt.timedelta(days=route["days"])),
                   min(ps) if ps else None, today)


def drop_false_empty(jobs, data):
    """清掉舊版把「整段空白」誤記成「沒有票價」的資料，讓它重新查。"""
    for j in jobs:
        if "nos" not in j or data["empty"].get(j["id"], 0) >= MAX_EMPTY:
            continue
        for t in j["trips"]:
            got = [t.get(str(x)) for x in j["dates"]]
            if any(got) and not any(p for g in got if g for _, p in g["hist"]):
                for x in j["dates"]:
                    t.pop(str(x), None)


def check_combos(route, rd, sea):
    """去回各選一班的估算價，和實際查到的組合價差多少（百分比）。

    估算方式：去程那班的最低總價 + 回程那班的最低總價 - 不分時段的最低總價。"""
    t = rd["times"].get(sea, {})
    dep, out = t.get("date"), rd["flights"].get(t.get("via"), {}).get("trips", {}).get(t.get("date"))
    base = rd["trips"].get(dep)
    diffs = []
    for f in t.get("back", []):
        back = rd["flights"].get(f["no"], {}).get("trips", {}).get(dep)
        parts = [out, back, base]
        if not all(p and p["price"] for p in parts) or any(
                abs((d(p["checked"]) - d(t["on"])).days) > 2 for p in parts):
            continue
        est = max(out["price"] + back["price"] - base["price"], out["price"], back["price"])
        diffs.append(abs(est - f["price"]) / f["price"] * 100)
        print(f"  核對組合 {route['name']} {dep} {t['via']}+{f['no']}：實際 {f['price']}，估算 {est}")
    return diffs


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
                seen = [(p, day) for day, p in t["hist"] if p]
                if seen and not t.get("min"):
                    t["min"] = list(min(seen))
        for t in rd["trips"].values():          # 舊版欄位
            t.pop("fl", None)
            t.pop("fl_try", None)
        rd.update(name=r["name"], to=r["to"], back_from=r["back_from"], days=r["days"])
    return data


def save(data):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)


def main():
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
    if left > data.get("left", 0) or not data.get("cycle_start"):
        data["cycle_start"] = str(today)        # 額度變多，代表新的一期開始
    print(f"SerpApi 剩 {left} 次")
    # 同一天重複執行時，扣掉今天已經用過的份量，避免把額度提早用完
    spent = data["spent"][1] if data.get("spent", [""])[0] == str(today) else 0
    st = {"used": 0, "ok": 0, "fails": 0, "row": 0, "stop": False}
    cap = min(MAX_PER_RUN, left)
    errors = []

    def checkpoint(key_):
        update_best(data["routes"][key_], today)
        data.update(updated_at=now.isoformat(timespec="minutes"), left=left - st["used"],
                    spent=[str(today), spent + st["used"]])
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
            via = out[-1] if out else {}
            if via.get("token"):
                # 搭配最貴的去程來查回程，可以拿來核對「去回各選一班」的估算價
                back = attempt(label + "（回程）", lambda: query_flights(
                    {**params, "departure_token": via["token"]}, key))
            if not out and rd["times"].get(sea, {}).get("out"):
                out, back = rd["times"][sea]["out"], rd["times"][sea]["back"]   # 查不到就沿用
            rd["times"][sea] = {"on": str(today), "date": str(x), "out": strip(out),
                                "back": strip(back or []), "via": via.get("no")}
            print("完成：", label, " ".join(f"{f['no']} {f['dep']}" for f in out + (back or [])))
            checkpoint(rkey)

    def run_prices(todo, limit):
        for j in todo:
            if st["stop"] or st["used"] >= min(limit, cap):
                return
            route, rd = ROUTES[j["route"]], data["routes"][j["route"]]
            label = f"{route['name']} {j['dates'][0]}" + (
                f"～{j['dates'][-1]}（{'、'.join(j['nos'])}）" if "nos" in j else "")
            blank = object()

            def call(fresh):
                try:
                    return query_calendar(route, j, key, fresh)
                except EmptyCalendar:
                    return blank

            if "nos" not in j:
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
            for trips in j["trips"]:
                for dep, price in got.items():
                    record(trips, dep, str(d(dep) + dt.timedelta(days=route["days"])),
                           price, today)
            data["jobs"][j["id"]] = str(today)
            print("完成：", label, " ".join(f"{k[5:]}={v}" for k, v in got.items()))
            if "nos" in j:
                t = rd["times"][j["season"]]        # 兩種查法互相核對
                one = min((f["price"] for f in t[j["side"]] if f["no"] in j["nos"]), default=None)
                if j["side"] == "out" and t["on"] == str(today) and t["date"] in got:
                    print(f"  核對 {t['date']}：單日查詢 {one}，月曆查詢 {got[t['date']]}")
                if j["side"] == "out":
                    update_any(route, rd, j["dates"], today)
            checkpoint(j["route"])

    # 1. 航班時刻  2. 沒查過的日期  3. 剩下的額度輪流更新
    run_times()
    jobs = build_jobs(data, today)
    drop_false_empty(jobs, data)
    fresh, old, pace, days_left = pick_jobs(jobs, data, today, left, acc.get("plan_renewal_date"))
    extra = promo_extra(today)
    if today.day != MEMBER_DAY:
        extra = min(extra, left // 8)
    if extra:
        print(f"促銷期間，今天多查 {extra} 次")
    pace = max(0, pace + extra - spent)
    print(f"全部 {len(jobs)} 個查詢，其中 {len(fresh)} 個還沒查過")
    # 補新日期時也留一點額度，免得到下次續期前完全不能更新
    run_prices(fresh, max(pace, left - 2 * days_left))
    run_prices(old, pace)
    for rkey, route in ROUTES.items():
        rd = data["routes"][rkey]
        for sea, t in rd["times"].items():
            if route["kind"] == "calendar" and "diff" not in t:
                got = check_combos(route, rd, sea)
                if got:
                    t["diff"] = [round(x, 1) for x in got]
    left -= st["used"]
    ok, fails = st["ok"], st["fails"]

    live = {j["id"] for j in jobs}
    data["jobs"] = {k: v for k, v in data["jobs"].items() if k in live}
    data["empty"] = {k: v for k, v in data["empty"].items() if k in live}
    data.update(errors=errors[:5], left=left, year=YEAR, promos=promo_list(),
                last_run=now.isoformat(timespec="minutes"),
                horizon=str(today + dt.timedelta(days=HORIZON_DAYS)))
    save(data)
    print(f"結束：成功 {ok}、失敗 {fails}，剩餘額度約 {left} 次")
    return 1 if fails and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
