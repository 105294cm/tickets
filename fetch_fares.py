#!/usr/bin/env python3
"""抓 2027 年華航票價，寫進 data/fares.json（給 index.html 讀）。

只用 Python 標準函式庫。金鑰從環境變數 SERPAPI_KEY 讀取，不會寫進檔案或記錄。

- 首爾、新加坡：固定一班去程和一班回程，一次查詢拿約兩個月「週五去、週日回」的實際總價
- 西雅圖：逐週查「週四晚上 桃園→西雅圖、隔週六凌晨 溫哥華→桃園」
- 票價通常整批一起變，所以每天中午先抽查：每條航線只查一次，和上次差 1% 以上才把整條查完。
  每天抽查幾條，由 SerpApi 剩餘額度和離重置還有幾天決定，不會超過免費額度
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---- 設定 --------------------------------------------------------------
# 要查的年份、航線、促銷檔期都寫在 config.json，換地點只要改那個檔案
CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
AIRLINE = "CI"
ADULTS = 1
TRAVEL_CLASS = 1          # 1 經濟艙、2 豪華經濟艙、3 商務艙
HOME = "TPE"              # 沒寫 from 就從桃園出發
HORIZON_DAYS = 328        # Google 航班大約只能查到 330 天內
MAX_PER_RUN = 45          # 免費方案每小時上限 50 次
MAX_FAILS_IN_A_ROW = 3
MAX_EMPTY = 4             # 同一段月曆空白這麼多次，才相信真的沒有票價
TIMES_REFRESH_DAYS = 60   # 航班時刻隔幾天重新確認
MEMBER_DAY = 16           # 每月會員日，只用來在網頁上標示
CHANGE = 0.01             # 抽查和上次差這麼多，就把整條航線查完
NEAR_LOW = 0.015          # 和最低價差這麼多以內算便宜日期；抽查便宜日期最多的那一段
PICK_RANGE = 0.08         # 逐日查的航線，抽查的日期在最低價加這麼多以內輪流
FULL_AGE = 14             # 整條超過這麼多天沒查，額度夠就重查，找出個別日期自己的變動
SPARE = 10                # 每期留這麼多次不用，手動執行或臨時要查時才不會沒額度
REF_AGE = 28              # 重點月份（focus）以外的日期，大約隔這麼多天整批查一次當參考
NOON = ("17 4 * * *", "47 5 * * *")   # 這兩個排程才查票價（和 fares.yml 一致），其他時段只看華航官網
NOTIFY_DROP = 0.01        # 比歷史低價再便宜 1% 以上才通知，避免差幾塊錢也跳出來
# 連假降價通知：行程碰到連假的日期，票價比追蹤以來的高點低 25% 以上就通知
HOLIDAY_DROP = 0.25
HOLIDAY_AGAIN = 0.05      # 通知過之後，要再便宜 5% 才會再通知一次
# 連假從政府辦公日曆自動整理（資料：github.com/ruyut/TaiwanCalendar，整理自人事行政總處）
CALENDAR_URL = "https://raw.githubusercontent.com/ruyut/TaiwanCalendar/master/data/{}.json"
HOLIDAY_NAMES = [("開國", "元旦"), ("小年夜", "春節"), ("除夕", "春節"), ("春節", "春節"),
                 ("和平", "228"), ("兒童", "清明"), ("清明", "清明"), ("勞動", "勞動節"),
                 ("端午", "端午"), ("中秋", "中秋"), ("教師", "教師節"), ("國慶", "國慶"),
                 ("光復", "光復節"), ("行憲", "行憲紀念日")]
# ------------------------------------------------------------------------

WEEK = "一二三四五六日"
PART_OF_DAY = {"凌晨": "0,5", "早上": "6,11", "上午": "6,11", "中午": "11,13",
               "下午": "12,17", "傍晚": "16,19", "晚上": "18,23"}


class ConfigError(Exception):
    pass


def parse_day(text, field, name):
    """「週五」「星期四晚上」→ (星期幾, 起飛時段)。週一是 0。"""
    t = str(text or "").strip()
    for w in ("週", "周", "星期", "禮拜"):
        t = t.replace(w, "", 1) if t.startswith(w) else t
    if not t or t[0] not in WEEK + "天":
        raise ConfigError(f"{name} 的 {field} 要寫成「週五」或「週四晚上」這樣，現在是「{text}」")
    rest = t[1:].strip()
    if rest and rest not in PART_OF_DAY:
        raise ConfigError(f"{name} 的 {field} 時段只能寫 {'、'.join(PART_OF_DAY)}，現在是「{rest}」")
    return WEEK.index(t[0]) if t[0] in WEEK else 6, PART_OF_DAY.get(rest)


def read_config(path=CONFIG):
    with open(path, encoding="utf-8") as f:
        try:
            cfg = json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(f"config.json 格式有誤，第 {e.lineno} 行附近：常見原因是少了逗號、多了逗號，或引號不成對") from None
    year = cfg.get("year")
    if not isinstance(year, int) or not 2025 <= year <= 2100:
        raise ConfigError("config.json 的 year 要寫西元年，例如 2028")
    routes = {}
    for i, c in enumerate(cfg.get("routes") or []):
        name = str(c.get("name") or f"第 {i + 1} 條航線").strip()
        code = lambda k, v: (v or "").strip().upper()
        to = code("to", c.get("to"))
        frm = code("from", c.get("from")) or HOME
        back_from = code("back_from", c.get("back_from")) or to
        for k, v in (("to", to), ("from", frm), ("back_from", back_from)):
            if len(v) != 3 or not v.isalpha():
                raise ConfigError(f"{name} 的 {k} 要寫三個英文字母的機場代碼，例如 HND")
        wd, out_hours = parse_day(c.get("out"), "out", name)
        bd, back_hours = parse_day(c.get("back"), "back", name)
        days = c.get("days") or ((bd - wd) % 7 or 7)
        if not isinstance(days, int) or not 1 <= days <= 30 or (wd + days) % 7 != bd:
            raise ConfigError(f"{name} 的 days 是 {days} 天，但{c.get('out')}出發、{c.get('back')}回來對不上")
        fix = [str(x).strip().upper().replace("CI", "CI ").replace("  ", " ") for x in c.get("flights") or []]
        openjaw = back_from != to
        if fix and len(fix) != 2:
            raise ConfigError(f"{name} 的 flights 要寫兩班：先寫去程，再寫回程")
        if fix and openjaw:
            raise ConfigError(f"{name} 去回是不同機場，不能指定 flights，請改用 out、back 的時段（例如「週四晚上」）")
        focus = c.get("focus") or []
        focus = [focus] if isinstance(focus, int) else focus
        if not isinstance(focus, list) or any(type(m) is not int or not 1 <= m <= 12 for m in focus):
            raise ConfigError(f"{name} 的 focus 要寫成 [9, 10, 11] 這樣")
        key = f"{frm}-{to}" + (f"-{back_from}" if openjaw else "") + f"-{wd}{days}"
        if key.lower() in routes:
            raise ConfigError(f"{name} 和另一條航線重複了")
        routes[key.lower()] = {
            "name": name, "from": frm, "to": to, "back_from": back_from,
            "kind": "openjaw" if openjaw else "calendar", "weekday": wd, "days": days,
            "fix": fix, "out_hours": out_hours, "back_hours": back_hours,
            "focus": sorted(set(focus)),
            "label": f"{c.get('out')}出發、{c.get('back')}回來"}
    if not routes:
        raise ConfigError("config.json 裡沒有任何航線")
    promos = []
    for p in cfg.get("promos") or []:
        try:
            a, b = d(p["from"]), d(p.get("to") or p["from"])
        except (KeyError, ValueError, TypeError):
            raise ConfigError(f"促銷檔期「{p.get('name')}」的日期要寫成 2027-05-14 這樣") from None
        promos.append((p.get("name") or "促銷", str(a), str(b), bool(p.get("est"))))
    deals = None
    c = cfg.get("deals")
    if c:
        try:
            start = str(d(c.get("start") or "2000-01-01"))
        except ValueError:
            raise ConfigError("deals 的 start 要寫成 2027-01-19 這樣") from None
        days = sorted({parse_day(x, "deals 的 days", "特價查詢")[0] for x in c.get("days") or ["週一", "週四"]})
        frm = (c.get("from") or HOME).strip().upper()
        if len(frm) != 3 or not frm.isalpha():
            raise ConfigError("deals 的 from 要寫三個英文字母的機場代碼，例如 TPE")
        deals = {"from": frm, "start": start, "weekdays": days}
    return year, routes, promos, deals


def last_weekday(y, m, wd):
    x = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return x - dt.timedelta(days=(x.weekday() - wd) % 7)


def setup(path=CONFIG):
    global YEAR, ROUTES, PROMOS, SUMMER, DEALS
    YEAR, ROUTES, PROMOS, DEALS = read_config(path)
    # 航空公司的班表分夏季（三月最後一個週日起）、冬季，起飛時間可能不同
    SUMMER = (last_weekday(YEAR, 3, 6), last_weekday(YEAR, 10, 5))


def d(s):
    return dt.date.fromisoformat(s)


API = "https://serpapi.com/search.json"
ACCOUNT = "https://serpapi.com/account.json"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "fares.json")
OFFICIAL = os.path.join(os.path.dirname(OUT), "official.json")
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


def wanted(route, trips):
    """只留重點月份（focus）；沒設定就是整年。其他月份只偶爾查一次當參考。"""
    return {x: t for x, t in trips.items() if not route["focus"] or int(x[5:7]) in route["focus"]}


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
    """每個 job 等於一次 SerpApi 查詢。ref 是重點月份以外、只偶爾查一次的。"""
    jobs = []
    for key, route in ROUTES.items():
        rd = data["routes"][key]
        ref = lambda days: bool(route["focus"]) and not any(x.month in route["focus"] for x in days)
        if route["kind"] == "openjaw":
            jobs += [{"id": f"{key}:{x}", "route": key, "dates": [x], "ref": ref([x])}
                     for x in departures(route, today)]
            continue
        if route["fix"]:
            hours = [fixed_hours(rd, side, no) for side, no in zip(("out", "back"), route["fix"])]
            if not all(hours):
                print(f"{route['name']} 的班表裡找不到 {'、'.join(route['fix'])}，先不查")
                continue
        else:                                   # 沒指定航班：查全部班次，可用時段篩選
            hours = [route["out_hours"], route["back_hours"]]
        visible, days = set(departures(route, today)), all_departures(route)
        for i in range(0, len(days), 9):        # 一次查詢最多約兩個月
            part = [x for x in days[i:i + 9] if x in visible]
            if part:
                jobs.append({"id": f"{key}:{tag(route['fix'])}:{i // 9}", "route": key,
                             "dates": part, "hours": hours, "ref": ref(part)})
    return jobs


def outlook(data, today, left):
    """到額度重置前還有幾天、還要查幾次特價，以及平均每天能用幾次（先扣掉 SPARE）。"""
    days = max(1, (d(data["cycle_start"]) + dt.timedelta(days=30) - today).days)
    deals = sum(deal_day(today + dt.timedelta(days=i)) for i in range(1, days))
    return days, deals, (left - SPARE - deals) / days


def watch_count(data, today, left):
    """今天抽查幾條航線。額度充裕時每條都查；快用完時兩天查一條。"""
    per = outlook(data, today, left)[2]
    if per < 1:
        return int(left > SPARE and today.toordinal() % 2 == 0)
    return min(len(ROUTES), max(1, round(per / 1.7)))      # 抽查 1 次，平均還要留 0.7 次給整條查


def afford(data, today, left, cost, drop=False):
    """整條查完後，額度還夠不夠之後每天抽查一次。降價是最想知道的，可以動用 SPARE。"""
    days, deals, _ = outlook(data, today, left)
    return left - cost >= (2 if drop else SPARE + days + deals)


def official_prices(route):
    """華航官網目前的最低價（official.py 記的），用來決定先抽查哪條航線。"""
    try:
        with open(OFFICIAL, encoding="utf-8") as f:
            cities = json.load(f)["cities"]
    except (OSError, ValueError, KeyError):
        return {}
    keys = dict.fromkeys(f"{route['from']}-{to}" for to in (route["to"], route["back_from"]))
    return {k: cities[k]["price"] for k in keys if cities.get(k, {}).get("price")}


def pick_routes(data, today, left, hits, noon):
    """今天要抽查哪幾條。官網剛降價的一定查；其餘先查官網價格有變的，再查最久沒查的。"""
    def ago(key):
        rd = data["routes"][key]
        return (today - d(max(rd.get("watch", {}).get("on") or "2000-01-01", rd.get("full") or "2000-01-01"))).days

    def moved(key):
        was = data["routes"][key].get("watch", {}).get("off") or {}
        return any(was.get(c) and abs(p / was[c] - 1) >= CHANGE for c, p in official_prices(ROUTES[key]).items())

    first = [k for k in ROUTES if k in hits]
    if not noon:
        return first
    due = [k for k in ROUTES if ago(k) > 0 and k not in first]
    done = len(ROUTES) - len(due) - len(first)              # 今天已經查過的也算在今天的條數裡
    # 逐日查的航線一次只看得到一個日期，所以抽查得比較勤
    due.sort(key=lambda k: (not moved(k), -ago(k) * (2 if ROUTES[k]["kind"] == "openjaw" else 1), -ago(k)))
    return first + due[:max(0, watch_count(data, today, left) - done - len(first))]


def watch_job(route, rd, jobs, empty):
    """抽查用哪一次查詢：便宜日期最多的那段月曆；逐日查的航線則在便宜日期之間輪流。上次空白的先避開。"""
    known = {x: t["price"] for x, t in wanted(route, rd["trips"]).items() if t["price"]}
    jobs = [j for j in jobs if any(str(x) in known for x in j["dates"])]
    jobs = [j for j in jobs if not j["ref"]]
    if not jobs:
        return None
    low = min(known[str(x)] for j in jobs for x in j["dates"] if str(x) in known)
    if route["kind"] == "openjaw":
        near = [j for j in jobs if known[str(j["dates"][0])] <= low * (1 + PICK_RANGE)]
        return min(near, key=lambda j: (j["id"] in empty, rd["trips"][str(j["dates"][0])]["checked"],
                                        known[str(j["dates"][0])], j["dates"][0]))
    count = lambda j: sum(known.get(str(x), 10**9) <= low * (1 + NEAR_LOW) for x in j["dates"])
    return max(jobs, key=lambda j: (j["id"] not in empty, count(j), -j["dates"][0].toordinal()))


def shift(old, new):
    """抽查結果和先前相比漲跌多少；沒有變動是 0，沒有可以比的日期是 None。"""
    both = [(old[x], new[x]) for x in new if new[x] and old.get(x)]
    if not both:
        return None
    a, b = min(p for p, _ in both), min(q for _, q in both)
    if abs(b / a - 1) >= CHANGE:
        return b / a - 1
    near = [q / p - 1 for p, q in both if p <= a * (1 + NEAR_LOW)]
    big = sorted(x for x in near if abs(x) >= CHANGE)
    return big[len(big) // 2] if len(big) * 2 > len(near) else 0.0


def query_calendar(route, j, key, fresh=False):
    """固定去回航班（用起飛時段篩選）在一段日期內，每組來回的實際總價。"""
    dates = j["dates"]
    res = http_json(API, {
        "engine": "google_flights_calendar", "type": 1, "api_key": key,
        "departure_id": route["from"], "arrival_id": route["to"],
        "date_range_start": dates[0], "date_range_end": dates[-1], "round_trip_days": route["days"],
        **{k: h for k, h in zip(("outbound_times", "return_times"), j["hours"]) if h}, **COMMON, **({"no_cache": "true"} if fresh else {})})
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
        return {"engine": "google_flights", "type": 1, "departure_id": route["from"],
                "arrival_id": route["to"], "outbound_date": str(x), "return_date": str(back),
                "show_hidden": "true", **COMMON}
    legs = [
        {"departure_id": route["from"], "arrival_id": route["to"], "date": str(x),
         "times": route["out_hours"]},
        {"departure_id": route["back_from"], "arrival_id": route["from"], "date": str(back),
         "times": route["back_hours"]},
    ]
    legs = [{k: v for k, v in leg.items() if v} for leg in legs]
    return {"engine": "google_flights", "type": 3, "multi_city_json": json.dumps(legs),
            "show_hidden": "true", **COMMON}


def price_insight(res, today):
    """Google 價格洞察：這段日期的一般價格範圍、價格等級，以及 Google 記錄的價格變化。"""
    pi = res.get("price_insights") or {}
    rng = pi.get("typical_price_range")
    if isinstance(rng, dict):
        rng = [rng.get("low_price"), rng.get("high_price")]
    hist = []
    for h in pi.get("price_history") or []:
        ts, price = (h[0], h[1]) if isinstance(h, list) else (h.get("timestamp"), h.get("price"))
        if not ts or not price:
            continue
        day = str(dt.datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, TAIPEI).date())
        if hist and hist[-1][0] == day:
            hist[-1][1] = int(price)
        elif not hist or hist[-1][1] != int(price):
            hist.append([day, int(price)])
    if not (rng and all(rng)) and not hist and not pi.get("price_level"):
        return None
    return {"on": str(today), "level": pi.get("price_level"), "low": pi.get("lowest_price"),
            "range": [int(x) for x in rng] if rng and all(rng) else None, "hist": hist}


def query_flights(params, key, info=None, today=None):
    """回傳這一段所有華航直飛班次，便宜的在前面。price 是整趟票價。

    有給 info 時，順便把 Google 價格洞察存進 info["gi"]，不另外花查詢次數。"""
    res = http_json(API, {**params, "api_key": key})
    try:
        check_error(res)
    except NoResult:
        return []
    if info is not None:
        info["gi"] = price_insight(res, today)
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


def query_openjaw(route, j, key, today):
    x = j["dates"][0]
    info = {}
    fl = query_flights(itinerary(route, x), key, info, today)
    j["gi"] = info.get("gi")
    return {str(x): fl[0]["price"] if fl else None}


def times_todo(data, today, rich):
    """哪些航線、哪一季的航班時刻要查：沒查過的全部查，過期的等額度充裕時查，一天最多一個。"""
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
            elif rich and (today - d(t["on"])).days >= (TIMES_REFRESH_DAYS if t["out"] else 3):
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
    return {k: min((t["min"][0] for t in wanted(r, data["routes"][k]["trips"]).values() if t.get("min")),
                   default=None) for k, r in ROUTES.items()}


def baselines(data):
    """上次通知時的歷史低價。每次小跌也會累積，跌滿門檻就通知。"""
    lows = route_lows(data)
    for k, rd in data["routes"].items():
        if k in lows and lows[k] and not rd.get("notified"):
            rd["notified"] = lows[k]
    return {k: data["routes"][k].get("notified") for k in ROUTES}


def md(x):
    return f"{int(x[5:7])}/{int(x[8:])}"


def fetch_calendar(year):
    try:
        with urllib.request.urlopen(CALENDAR_URL.format(year), timeout=30) as r:
            return {x["date"][:4] + "-" + x["date"][4:6] + "-" + x["date"][6:]: x for x in json.load(r)}
    except Exception:
        return None


def long_weekends(year, this, nxt):
    """三天以上的連假：[名稱, 第一天, 最後一天]。隔年元旦還沒公布時，先假設元旦放假。"""
    if nxt is None:
        nxt = {}
        for i in range(10):
            x = dt.date(year + 1, 1, 1) + dt.timedelta(days=i)
            nxt[str(x)] = {"isHoliday": i == 0 or x.weekday() >= 5, "description": "開國紀念日" * (i == 0)}
    days = {**this, **nxt}
    out, run = [], []
    for x in sorted(days) + ["9999-12-31"]:
        if x in days and days[x]["isHoliday"] and (not run or d(x) - d(run[-1]) == dt.timedelta(days=1)):
            run.append(x)
            continue
        if len(run) >= 3 and run[0][:4] == str(year):
            notes = [days[y]["description"] for y in run if days[y]["description"]]
            names = [n for t in notes for k, n in HOLIDAY_NAMES if k in t]
            name = "跨年" if run[-1][:4] != run[0][:4] else (names or notes or ["連假"])[0]
            out.append([name, run[0], run[-1]])
        run = [x] if x in days and days[x]["isHoliday"] else []
    return out


def refresh_holidays(data):
    """把今年的連假存進 fares.json，網頁和連假通知都用這份。抓不到就沿用上次的。"""
    this = fetch_calendar(YEAR)
    if this is None:
        print(f"讀不到 {YEAR} 年的政府辦公日曆，連假先沿用上次的資料")
        return
    found = long_weekends(YEAR, this, fetch_calendar(YEAR + 1))
    if found != data.get("holidays"):
        print("連假：", "、".join(f"{n} {md(a)}～{md(b)}" for n, a, b in found))
    data["holidays"] = found


def holiday_of(dep, ret, data):
    return next((n for n, a, b in data.get("holidays", []) if a <= ret and b >= dep), None)


def holiday_drops(data, today):
    """今天查到、比高點低 HOLIDAY_DROP 以上的連假行程。

    高點只看實際查到的價格，不算換航班時推算的起點。
    通知過的價格記在 alert；票價回到高點的八成以上才重新計算，避免在門檻附近來回時一直通知。"""
    out = []
    for k in ROUTES:
        for dep, t in sorted(data["routes"][k]["trips"].items()):
            name, price = holiday_of(dep, t["ret"], data), t["price"]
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


def send_notice(title, lines, name="notice"):
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    page = f"https://{owner}.github.io/{repo}/" if repo else ""
    body = ([f"@{owner}"] if owner else []) + ["", *lines, f"[打開票價網頁]({page})",
            "", "價格隨時會變動，下單前請到華航官網確認。"]
    folder = os.environ.get("RUNNER_TEMP", ".")
    with open(os.path.join(folder, f"{name}_title.txt"), "w", encoding="utf-8") as f:
        f.write(title)
    with open(os.path.join(folder, f"{name}_body.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(body))
    print("通知：", title)


def switch_flights(route, rd):
    """換成固定航班時，把先前的記錄收進 old，並用已知價格推算出起點。

    推算：去程那班的最低總價 + 回程那班的最低總價 - 不分時段的最低總價。
    推算的價格在變動記錄和歷史低價裡多一個 1，網頁會標「約」。"""
    fix = list(route["fix"])
    if (rd.get("fix") or []) == fix:
        return
    old = rd.setdefault("old", {})
    if rd["trips"]:
        old[tag(rd.get("fix"))] = {"trips": rd["trips"], "flights": rd.get("flights", {}), "best": rd["best"]}
    rd.pop("notified", None)
    back = old.pop(tag(fix), None)
    if back:                                    # 換回以前追蹤過的組合，接著記錄
        rd.update(fix=fix, trips=back["trips"], best=back["best"], flights=back.get("flights", {}))
        return
    if not fix:
        rd.update(fix=[], trips={}, best=[], flights={})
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


def tag(fix):
    return "+".join(fix or []) or "all"


DEALS_KEEP = 30            # 特價記錄保留最近幾次，用來看 Google 多久換一批
DEALS_RESERVE = 15         # 額度剩這麼少時，特價先不查，留給固定航線


def deal_day(day):
    """這天要不要查特價。start 之前每週只查 days 裡的第一天，之後照 days 查。"""
    return bool(DEALS) and day.weekday() in DEALS["weekdays"][:None if str(day) >= DEALS["start"] else 1]


def deals_due(data, today, left):
    if not DEALS:
        return False
    checked = data.get("deals", {}).get("checked") or ""
    last = next((x for x in (today - dt.timedelta(days=i) for i in range(8)) if deal_day(x)), None)
    # 該查的那天漏跑時，下次會補查
    if os.environ.get("DEALS_NOW") != "true" and (not last or checked >= str(last)):
        return False
    if checked == str(today):
        return False
    if left < DEALS_RESERVE:
        print("額度不多，這次先不查特價")
        return False
    return True


def query_deals(key):
    """Google 航班特價：從出發機場飛往各地、比平常便宜的來回票，一次最多約 30 筆。"""
    res = http_json(API, {"engine": "google_flights_deals", "departure_id": DEALS["from"],
                          "currency": "TWD", "gl": "tw", "hl": "zh-tw", "api_key": key})
    check_error(res)
    keep = ("name", "country", "price", "average_price", "discount_percentage", "outbound_date",
            "return_date", "arrival_airport_code", "stops", "airline", "flight_duration", "flight_link")
    return [{k: x.get(k) for k in keep} for x in res.get("deals", []) if x.get("price")]


def save_deals(data, items, today):
    data["deals"] = {"checked": str(today), "from": DEALS["from"], "items": items}
    log = data.setdefault("deals_log", [])
    log.append([str(today), [[x["name"], x["price"], x["outbound_date"], x["return_date"]] for x in items]])
    del log[:-DEALS_KEEP]


def best_history(trips):
    """用每個日期的變動記錄，推回每次查價當天的最低價。換了重點月份時用。"""
    out = []
    for day in sorted({h[0] for t in trips.values() for h in t["hist"]}):
        now = []
        for dep, t in trips.items():
            seen = [h[1] for h in t["hist"] if h[0] <= day]
            if seen and seen[-1] and dep > day:
                now.append((seen[-1], dep))
        if now:
            out.append([day, *min(now)])
    return out


def update_best(route, route_data, today):
    live = [(t["price"], dep) for dep, t in wanted(route, route_data["trips"]).items()
            if t["price"] and dep > str(today)]
    if not live:
        return
    price, dep = min(live)
    b = route_data["best"]
    if b and b[-1][0] == str(today):
        b.pop()
    b.append([str(today), price, dep])


LOADED = ""


def load():
    global LOADED
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    LOADED = json.dumps(data, sort_keys=True)
    data.setdefault("jobs", {})
    data.setdefault("empty", {})
    data.setdefault("routes", {})
    arrange(data)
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
        if rd.get("focus", []) != r["focus"]:       # 換了重點月份：最低價走勢和通知的基準重新算
            rd["best"] = best_history(wanted(r, rd["trips"]))
            for k in ("notified", "full", "scan", "late", "ref_on", "ref_scan"):
                rd.pop(k, None)
        rd.pop("update_days", None)
        rd.pop("hold", None)
        rd.update(name=r["name"], to=r["to"], back_from=r["back_from"], days=r["days"], focus=r["focus"],
                  **{"from": r["from"]}, weekday=r["weekday"], label=r["label"])
    data["order"] = list(ROUTES)
    data["year"] = YEAR
    return data


def weekday_of(rd):
    if "weekday" in rd:
        return rd["weekday"]
    first = min(rd.get("trips") or {"": 0}) or None
    return d(first).weekday() if first else None


def arrange(data):
    """照 config.json 整理航線。換年份或拿掉的航線收進 archive，換回來時接著用。"""
    global CHANGED
    before = json.dumps([data.get("year"), sorted(data["routes"])])
    arch = data.setdefault("archive", {})
    if data.get("year") and data["year"] != YEAR:
        print(f"年份從 {data['year']} 換成 {YEAR}，舊資料收進 archive")
        arch.setdefault(str(data["year"]), {}).update(data["routes"])
        data.update(routes={}, jobs={}, empty={})
        data.pop("holidays", None)
    shelf = arch.setdefault(str(YEAR), {})
    for key, r in ROUTES.items():
        if key in data["routes"]:
            continue
        pool = [(k, data["routes"]) for k in data["routes"] if k not in ROUTES] + [(k, shelf) for k in shelf]
        same = lambda rd: (rd.get("to"), rd.get("back_from"), rd.get("days"), rd.get("from", HOME),
                           weekday_of(rd)) == (r["to"], r["back_from"], r["days"], r["from"], r["weekday"])
        hit = next(((k, box) for k, box in pool if same(box[k])), None)
        if hit:                                 # 同一條航線換了名字或從 archive 拿回來
            old, box = hit
            data["routes"][key] = box.pop(old)
            for group in (data["jobs"], data["empty"]):
                for j in [j for j in group if j.startswith(old + ":")]:
                    group[key + j[len(old):]] = group.pop(j)
    for k in [k for k in data["routes"] if k not in ROUTES]:
        print(f"{data['routes'][k].get('name', k)} 不在 config.json 裡，記錄收進 archive")
        shelf[k] = data["routes"].pop(k)
    arch = {y: v for y, v in arch.items() if v}
    data["archive"] = arch
    CHANGED = before != json.dumps([YEAR, sorted(data["routes"])]) or data.get("order") != list(ROUTES)


def estimate(today):
    """每個月大約會用掉的查詢次數：每條每天抽查一次，重點月份整條約查三輪，其他月份一輪，加上特價。"""
    n = 0
    for r in ROUTES.values():
        days = [x for x in all_departures(r) if today < x <= today + dt.timedelta(days=HORIZON_DAYS)]
        main_ = [x for x in days if not r["focus"] or x.month in r["focus"]]
        cost = lambda k: k if r["kind"] == "openjaw" else -(-k // 9)
        n += 30 + 3 * cost(len(main_)) + cost(len(days) - len(main_))
    return n + (round(len(DEALS["weekdays"]) * 52 / 12) if DEALS else 0)


def read_hits():
    """official.py 這次發現降價的航線。"""
    try:
        with open(os.path.join(os.environ["RUNNER_TEMP"], "official_hits.json"), encoding="utf-8") as f:
            return [k for k in json.load(f) if k in ROUTES]
    except (KeyError, OSError, ValueError):
        return []


def save(data):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)


CHANGED = False


def new_cycle(data, today, left):
    """SerpApi 額度重置了沒。重置日只能從剩餘次數變多看出來。"""
    before, start = data.get("left", 0), data.get("cycle_start")
    old = (today - d(start)).days if start else 99
    if left > before + 20 or (left > before and old >= 28) or old >= 33:
        data["cycle_start"] = str(today)
        return True
    return False


def main():
    try:
        setup()
    except (ConfigError, OSError) as e:
        print("設定檔有問題：", e)
        return 1
    if os.environ.get("TEST_NOTICE") == "true":
        send_notice("測試通知", ["看到這則通知，代表通知設定成功。這次沒有查詢票價。", ""])
        return 0
    hits, cron = read_hits(), os.environ.get("CRON", "")
    noon = not cron or cron in NOON             # 手動執行也算
    if not noon and not hits:
        print("這個時段只看華航官網，不查票價")
        return 0
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        print("找不到 SERPAPI_KEY，請到 GitHub 的 Settings → Secrets and variables → Actions 新增")
        return 1
    now = dt.datetime.now(TAIPEI)
    today = now.date()
    data = load()
    use = estimate(today)
    print(f"航線：{'、'.join(r['name'] for r in ROUTES.values())}，每月大約會查 {use} 次"
          + ("（含特價查詢）" if DEALS else ""))
    if use > 250:
        print("注意：超過免費方案每月 250 次，額度不夠時會自動減少抽查")
    if CHANGED or not data.get("holidays"):
        refresh_holidays(data)

    try:
        acc = http_json(ACCOUNT, {"api_key": key})
    except (FatalError, RuntimeError) as e:
        print("讀不到 SerpApi 帳號資料：", e)
        return 1
    left = int(acc.get("total_searches_left") or 0)
    lows = baselines(data)
    renewed = new_cycle(data, today, left)
    data["left"] = left
    days, _, per = outlook(data, today, left)
    print(f"SerpApi 剩 {left} 次，離重置約 {days} 天，平均每天 {per:.1f} 次")
    st = {"used": 0, "ok": 0, "fails": 0, "row": 0, "stop": False, "blank": 0, "good": set()}
    # 每小時有上限（免費方案 50 次），同一小時剛查過的要扣掉
    hour = [acc.get("account_rate_limit_per_hour"), acc.get("this_hour_searches")]
    cap = min(MAX_PER_RUN, left, max(0, hour[0] - hour[1] - 2) if all(type(x) is int for x in hour) else MAX_PER_RUN)
    errors = []
    rest = lambda: left - st["used"]
    full_up = lambda: st["stop"] or st["used"] >= cap

    def checkpoint(rkey):
        update_best(ROUTES[rkey], data["routes"][rkey], today)
        data.update(updated_at=now.isoformat(timespec="minutes"), left=rest())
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
        for rkey, sea, x, *mode in times_todo(data, today, per >= 3):
            if st["stop"] or st["used"] + 2 > cap:
                return
            route, rd = ROUTES[rkey], data["routes"][rkey]
            label = f"{route['name']} {x} 航班時刻"
            params, info = itinerary(route, x), {}
            if mode:                                # 只補價格洞察
                if attempt(label + "（價格洞察）", lambda: query_flights(params, key, info, today)) is not None:
                    rd["times"][sea]["gi"] = {**(info.get("gi") or {}), "date": str(x)}
                    print("完成：", label, "價格洞察", info.get("gi") and info["gi"].get("range"))
                    checkpoint(rkey)
                continue
            out = attempt(label, lambda: query_flights(params, key, info, today))
            if out is None:
                continue
            back = None
            # 用固定的去程來查回程，順便得到這個組合的實際總價，拿來核對月曆查詢
            want = (route["fix"] or [None])[0]
            via = next((f for f in out if f["no"] == want), out[0] if out else {})
            if via.get("token"):
                back = attempt(label + "（回程）", lambda: query_flights(
                    {**params, "departure_token": via["token"]}, key))
            if not out and rd["times"].get(sea, {}).get("out"):
                out, back = rd["times"][sea]["out"], rd["times"][sea]["back"]   # 查不到就沿用
            rd["times"][sea] = {"on": str(today), "date": str(x), "out": strip(out),
                                "back": strip(back or []), "via": via.get("no"),
                                "gi": {**(info.get("gi") or {}), "date": str(x)}}
            print("完成：", label, " ".join(f"{f['no']} {f['dep']}" for f in out + (back or [])))
            checkpoint(rkey)

    def run_job(j, note=""):
        """做一次票價查詢並記錄，回傳（先前的價格, 這次的價格）；失敗或空白時回傳 None。"""
        route, rd = ROUTES[j["route"]], data["routes"][j["route"]]
        label = f"{route['name']} {j['dates'][0]}" + (
            f"～{j['dates'][-1]}" + (f"（{'＋'.join(route['fix'])}）" if route["fix"] else "") if "hours" in j else "") + note
        old = {str(x): rd["trips"].get(str(x), {}).get("price") for x in j["dates"]}
        blank = object()

        def call(fresh):
            try:
                return query_calendar(route, j, key, fresh)
            except EmptyCalendar:
                return blank

        if "hours" in j:
            got = attempt(label, lambda: call(False))
            if got is blank and not full_up():      # 空白就馬上重查一次
                got = attempt(label + "（重查）", lambda: call(True))
        else:
            got = attempt(label, lambda: query_openjaw(route, j, key, today))
            if got and not any(got.values()):
                got = blank                         # 沒有票價：可能賣完，也可能只是暫時沒回資料
        if got is None:
            return None
        if got is blank:
            n = data["empty"][j["id"]] = data["empty"].get(j["id"], 0) + 1
            st["blank"] += 1
            print("空白：", label, f"第 {n} 次")
            # 同一條航線這次有查到別的票價，才相信真的沒票；不然多半是 Google 暫時沒回資料
            if j["route"] not in st["good"]:
                if st["blank"] >= 2:
                    print("連續空白，先停下來，避免浪費額度")
                    st["stop"] = True
                return None
            if n < (MAX_EMPTY if "hours" in j else 2):
                return None
            # 一直空白：逐日查的就是沒有票了；整段月曆空白的，只把原本就沒票價的日期記成沒有
            got = {x: None for x, p in old.items() if not p or "hours" not in j}
        else:
            st["blank"] = 0
            st["good"].add(j["route"])
        data["empty"].pop(j["id"], None)
        for dep, price in got.items():
            record(rd["trips"], dep, str(d(dep) + dt.timedelta(days=route["days"])), price, today)
            if j.get("gi"):
                rd["trips"][dep]["gi"] = j["gi"]
        data["jobs"][j["id"]] = str(today)
        print("完成：", label, " ".join(f"{k[5:]}={v}" for k, v in got.items()))
        for t in rd["times"].values() if "hours" in j and route["fix"] else []:     # 兩種查法互相核對
            one = next((f["price"] for f in t["back"] if f["no"] == route["fix"][1]), None)
            if one and t.get("via") == route["fix"][0] and t["date"] in got:
                print(f"  核對 {t['date']}：{t['on']} 單日查詢 {one}，這次月曆 {got[t['date']]}")
        checkpoint(j["route"])
        return old, got

    jobs = {k: [] for k in ROUTES}
    for j in build_jobs(data, today):
        jobs[j["route"]].append(j)
    main_jobs = lambda rkey: [j for j in jobs[rkey] if not j["ref"]]

    def run_all(rkey, field, mine, why):
        """把一批查詢做完，全部完成才回傳 True。沒做完的記在 field，下次接著做。"""
        rd, ids = data["routes"][rkey], {j["id"]: j for j in mine}
        todo = rd.setdefault(field, list(ids))
        known = rd["trips"]
        # 先查目前最便宜的日期，中途停下時才不會漏掉重點；上次空白的放最後
        todo = rd[field] = sorted((x for x in todo if x in ids), key=lambda x: (x in data["empty"], min(
            known.get(str(y), {}).get("price") or 10**9 for y in ids[x]["dates"])))
        print(f"{ROUTES[rkey]['name']}：{why}，還要查 {len(todo)} 次")
        for x in list(todo):
            if full_up():
                return False
            if run_job(ids[x]) is not None:
                todo.remove(x)
        if todo:
            return False
        rd.pop(field)
        return True

    def finish(rkey, why, skip=()):
        """把重點月份整條查完。"""
        if run_all(rkey, "scan", [j for j in main_jobs(rkey) if j["id"] not in skip], why):
            data["routes"][rkey]["full"] = str(today)
            data["routes"][rkey].pop("late", None)

    def watch(rkey):
        """抽查一次；和先前差 CHANGE 以上，就把整條查完。"""
        route, rd = ROUTES[rkey], data["routes"][rkey]
        j = watch_job(route, rd, jobs[rkey], data["empty"])
        got = j and run_job(j, "（抽查）")
        if j and not got and "hours" not in j and data["empty"].get(j["id"]) and not full_up():
            # 逐日查的航線，一個日期查不到可能是賣完，也可能是暫時沒回資料：換一天再查一次
            j = watch_job(route, rd, [x for x in jobs[rkey] if x["id"] != j["id"]], data["empty"])
            got = j and run_job(j, "（換一天抽查）")
        if not got:
            return
        move = shift(*got) or 0
        rd["watch"] = {"on": str(today), "move": round(move, 4), "off": official_prices(route)}
        if not move:
            print(f"{route['name']}：抽查沒有變動")
            return
        why = f"抽查{'漲' if move > 0 else '降'}了 {abs(move):.1%}"
        others = [x for x in main_jobs(rkey) if x["id"] != j["id"]]
        if afford(data, today, rest(), len(others), move < 0):
            rd.pop("scan", None)
            finish(rkey, why, {j["id"]})
        else:
            before = rd.get("late", {}).get("move", 0)          # 額度回來之前可能又變，累計起來
            rd["late"] = {"on": str(today), "move": round((1 + before) * (1 + move) - 1, 4)}
            print(f"{route['name']}：{why}，但額度不夠，整條之後再查")

    if noon:
        if deals_due(data, today, rest()):
            got = attempt("特價查詢", lambda: query_deals(key))
            if got is not None:
                save_deals(data, got, today)
                print(f"完成：特價查詢，{len(got)} 筆")
                checkpoint(next(iter(ROUTES)))
        run_times()
        for rkey, rd in ((k, data["routes"][k]) for k in ROUTES):
            mine = main_jobs(rkey)
            new = [j for j in mine if j["id"] not in data["jobs"]]
            if rd.get("scan"):
                finish(rkey, "接著上次沒查完的")
            elif mine and len(new) == len(mine):
                finish(rkey, "第一次查")
            elif rd.get("late") and afford(data, today, rest(), len(mine), rd["late"]["move"] < 0):
                finish(rkey, "補查上次抽查到的變動")
            else:
                if mine and not rd.get("full"):
                    rd["full"] = min(data["jobs"][j["id"]] for j in mine if j["id"] in data["jobs"])
                for j in new:                       # 剛開放訂票的日期
                    if not full_up():
                        run_job(j, "（新開放）")
    for rkey in pick_routes(data, today, rest(), hits, noon):
        if not full_up() and (rkey in hits or data["routes"][rkey].get("full") != str(today)):
            watch(rkey)
    if noon:
        for rkey, rd in ((k, data["routes"][k]) for k in ROUTES):
            mine, age = main_jobs(rkey), (today - d(rd.get("full") or str(today))).days
            spare = outlook(data, today, rest() - len(mine))[2]
            if not full_up() and not rd.get("scan") and spare >= 2 and age >= (FULL_AGE // 2 if spare >= 8 else FULL_AGE):
                finish(rkey, f"整條 {age} 天沒查", {j["id"] for j in mine if data["jobs"].get(j["id"]) == str(today)})
        for rkey, rd in ((k, data["routes"][k]) for k in ROUTES):
            far = [j for j in jobs[rkey] if j["ref"]]           # 重點月份以外：大約每月整批查一次
            if not far or full_up():
                continue
            last = rd.get("ref_on") or min(data["jobs"].get(j["id"], "2000-01-01") for j in far)
            if rd.get("ref_scan") or ((today - d(last)).days >= REF_AGE
                                      and outlook(data, today, rest() - len(far))[2] >= 3):
                if run_all(rkey, "ref_scan", far, "其他月份的參考價"):
                    rd["ref_on"] = str(today)

    left = rest()
    ok, fails = st["ok"], st["fails"]
    live = {j["id"] for js in jobs.values() for j in js}
    data["jobs"] = {k: v for k, v in data["jobs"].items() if k in live}
    data["empty"] = {k: v for k, v in data["empty"].items() if k in live}
    data.pop("spent", None)
    if (today.day in (1, 15) and st["used"]) or not data.get("holidays"):
        refresh_holidays(data)                  # 政府公布新年度日曆後自動更新
    if DEALS:
        data["deals_plan"] = {"from": DEALS["from"], "start": DEALS["start"], "weekdays": DEALS["weekdays"]}
    else:
        data.pop("deals_plan", None)
    data.update(left=left, year=YEAR, promos=promo_list())
    if not st["used"] and not fails and not renewed and json.dumps(data, sort_keys=True) == LOADED:
        print("今天已經查過，沒有要更新的")
        return 0
    data.update(errors=errors[:5], last_run=now.isoformat(timespec="minutes"),
                horizon=str(today + dt.timedelta(days=HORIZON_DAYS)))
    write_notice(lows, data, today)
    save(data)
    print(f"結束：成功 {ok}、失敗 {fails}，剩餘額度約 {left} 次")
    return 1 if fails and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
