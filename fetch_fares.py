#!/usr/bin/env python3
"""抓 2027 年華航票價，寫進 data/fares.json（給 index.html 讀）。

只用 Python 標準函式庫。金鑰從環境變數 SERPAPI_KEY 讀取，不會寫進檔案或記錄。

- 首爾、新加坡：月曆查詢，一次拿兩個月，只留「週五去、週日回」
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
              "weekday": 4, "days": 2, "refresh_days": 3.5},
    "singapore": {"name": "新加坡", "kind": "calendar", "to": "SIN", "back_from": "SIN",
                  "weekday": 4, "days": 2, "refresh_days": 3.5},
    "seattle": {"name": "西雅圖", "kind": "openjaw", "to": "SEA", "back_from": "YVR",
                "weekday": 3, "days": 9, "refresh_days": 10,
                "out_hours": "18,23", "back_hours": "0,5"},
}
HORIZON_DAYS = 328        # Google 航班大約只能查到 330 天內
MAX_PER_RUN = 45          # 免費方案每小時上限 50 次
MAX_FAILS_IN_A_ROW = 3
# ------------------------------------------------------------------------

API = "https://serpapi.com/search.json"
ACCOUNT = "https://serpapi.com/account.json"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "fares.json")
TAIPEI = dt.timezone(dt.timedelta(hours=8))
COMMON = {"currency": "TWD", "gl": "tw", "hl": "zh-tw", "adults": ADULTS,
          "travel_class": TRAVEL_CLASS, "stops": 1, "include_airlines": AIRLINE}


class FatalError(Exception):
    """金鑰錯誤或額度用完：再試也沒用。"""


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


def departures(route, today):
    """這條航線現在可以查的所有出發日。"""
    day = max(dt.date(YEAR, 1, 1), today + dt.timedelta(days=1))
    day += dt.timedelta(days=(route["weekday"] - day.weekday()) % 7)
    last_return = today + dt.timedelta(days=HORIZON_DAYS)
    out = []
    while day.year == YEAR and day + dt.timedelta(days=route["days"]) <= last_return:
        out.append(day)
        day += dt.timedelta(days=7)
    return out


def build_jobs(today):
    """每個 job 等於一次 SerpApi 查詢。"""
    jobs = []
    for key, route in ROUTES.items():
        days = departures(route, today)
        if route["kind"] == "openjaw":
            jobs += [{"id": f"{key}:{x}", "route": key, "dates": [x]} for x in days]
        else:
            windows = {}
            for x in days:
                windows.setdefault((x.month + 1) // 2, []).append(x)
            jobs += [{"id": f"{key}:w{w}", "route": key, "dates": v}
                     for w, v in sorted(windows.items())]
    return jobs


def pick_jobs(jobs, data, today, left, renewal):
    """從沒查過的先查；其餘按「過期程度」排，並把額度平均分到續期日。"""
    tried = data["jobs"]
    fresh = [j for j in jobs if j["id"] not in tried
             or not set(map(str, j["dates"])) <= set(data["routes"][j["route"]]["trips"])]
    days_left = 30
    if renewal:
        days_left = max(1, (d(renewal[:10]) - today).days)
    elif data.get("cycle_start"):
        days_left = max(1, 30 - (today - d(data["cycle_start"])).days)
    pace = max(1, left // days_left) if left > 0 else 0
    budget = min(MAX_PER_RUN, left, max(pace, len(fresh)))

    fresh_ids = {j["id"] for j in fresh}

    def overdue(j):
        age = (today - d(tried[j["id"]])).days
        return age / ROUTES[j["route"]]["refresh_days"]

    old = [j for j in jobs if j["id"] not in fresh_ids and d(tried[j["id"]]) < today]
    old.sort(key=overdue, reverse=True)
    return (fresh + old)[:budget]


def query_calendar(route, dates, key):
    res = http_json(API, {
        "engine": "google_flights_calendar", "type": 1, "api_key": key,
        "departure_id": ORIGIN, "arrival_id": route["to"],
        "date_range_start": dates[0], "date_range_end": dates[-1],
        "round_trip_days": route["days"], **COMMON})
    try:
        check_error(res)
    except NoResult:
        raise RuntimeError("整段日期都沒有票價") from None
    prices = {p["outbound_date"]: p for p in res.get("prices", []) if p.get("price")}
    if not prices:
        raise RuntimeError("整段日期都沒有票價")
    out = {}
    for x in dates:
        p = prices.get(str(x))
        back = str(x + dt.timedelta(days=route["days"]))
        ok = p and p.get("return_date", back) == back
        out[str(x)] = {"price": int(p["price"]) if ok else None}
    return out


def query_openjaw(route, dates, key):
    x = dates[0]
    legs = [
        {"departure_id": ORIGIN, "arrival_id": route["to"], "date": str(x),
         "times": route["out_hours"]},
        {"departure_id": route["back_from"], "arrival_id": ORIGIN,
         "date": str(x + dt.timedelta(days=route["days"])), "times": route["back_hours"]},
    ]
    res = http_json(API, {"engine": "google_flights", "type": 3, "api_key": key,
                          "multi_city_json": json.dumps(legs), **COMMON})
    try:
        check_error(res)
    except NoResult:
        return {str(x): {"price": None}}
    best = None
    for o in res.get("best_flights", []) + res.get("other_flights", []):
        segs = o.get("flights", [])
        if (o.get("price") and len(segs) == 1
                and segs[0].get("flight_number", "").startswith(AIRLINE + " ")
                and (best is None or o["price"] < best["price"])):
            best = o
    return {str(x): {"price": int(best["price"]) if best else None}}


def record(trips, dep, ret, price, today):
    t = trips.setdefault(dep, {"ret": ret, "price": None, "checked": None, "hist": []})
    t["price"], t["checked"], t["ret"] = price, str(today), ret
    h = t["hist"]
    if h and h[-1][0] == str(today):
        h.pop()
    if not h or h[-1][1] != price:      # 只在價格變動時多記一筆
        h.append([str(today), price])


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
    data.setdefault("routes", {})
    for key, r in ROUTES.items():
        rd = data["routes"].setdefault(key, {"trips": {}, "best": []})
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

    try:
        acc = http_json(ACCOUNT, {"api_key": key})
    except (FatalError, RuntimeError) as e:
        print("讀不到 SerpApi 帳號資料：", e)
        return 1
    left = int(acc.get("total_searches_left") or 0)
    if left > data.get("left", 0) or not data.get("cycle_start"):
        data["cycle_start"] = str(today)        # 額度變多，代表新的一期開始
    jobs = build_jobs(today)
    todo = pick_jobs(jobs, data, today, left, acc.get("plan_renewal_date"))
    print(f"SerpApi 剩 {left} 次，全部 {len(jobs)} 個查詢，這次做 {len(todo)} 個")

    ok = fails = row = 0
    errors = []
    for j in todo:
        route, rd = ROUTES[j["route"]], data["routes"][j["route"]]
        ask = query_calendar if route["kind"] == "calendar" else query_openjaw
        label = f"{route['name']} {j['dates'][0]}" + (
            f"～{j['dates'][-1]}" if len(j["dates"]) > 1 else "")
        try:
            got = ask(route, j["dates"], key)
        except FatalError as e:
            errors.append(str(e))
            print("停止：", e)
            fails += 1
            break
        except Exception as e:
            fails, row = fails + 1, row + 1
            errors.append(f"{label}：{e}")
            print("失敗：", label, e)
            if row >= MAX_FAILS_IN_A_ROW:
                print("連續失敗太多次，先停下來，避免浪費額度")
                break
            continue
        ok, row = ok + 1, 0
        for dep, v in got.items():
            record(rd["trips"], dep, str(d(dep) + dt.timedelta(days=route["days"])),
                   v["price"], today)
        data["jobs"][j["id"]] = str(today)
        left -= 1
        print("完成：", label, " ".join(f"{k[5:]}={v['price']}" for k, v in got.items()))
        update_best(rd, today)
        data.update(updated_at=now.isoformat(timespec="minutes"), left=left)
        save(data)                              # 每查一次就存，中途失敗也不會白費

    live = {j["id"] for j in jobs}
    data["jobs"] = {k: v for k, v in data["jobs"].items() if k in live}
    data.update(errors=errors[:5], left=left, year=YEAR,
                last_run=now.isoformat(timespec="minutes"),
                horizon=str(today + dt.timedelta(days=HORIZON_DAYS)))
    save(data)
    print(f"結束：成功 {ok}、失敗 {fails}，剩餘額度約 {left} 次")
    return 1 if todo and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
