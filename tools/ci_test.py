"""暫時：測試 GitHub 能不能讀到華航官網的票價頁。"""
import json, re, time, urllib.request, urllib.error
for city in ("seoul", "singapore", "seattle", "vancouver"):
    url = f"https://flights.china-airlines.com/zh-tw/flights-from-taipei-to-{city}"
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tickets-fare-watch/1.0 (+https://github.com/105294cm/tickets)"})
        with urllib.request.urlopen(req, timeout=60) as r:
            html, code = r.read().decode("utf-8", "replace"), r.status
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        fares = []
        def walk(o):
            if isinstance(o, dict):
                if "totalPrice" in o and "departureDate" in o:
                    fares.append((o["totalPrice"], o.get("originAirportCode"), o.get("destinationAirportCode"), o["departureDate"], o.get("returnDate"), o.get("flightType"), o.get("travelClass"), o.get("currencyCode")))
                for v in o.values(): walk(v)
            elif isinstance(o, list):
                for v in o: walk(v)
        if m: walk(json.loads(m[1]))
        msg = f"{city} HTTP {code} {len(html)//1024}KB {time.time()-t0:.1f}s 票價 {len(fares)} 筆 最低 {min(fares) if fares else None}"
    except Exception as e:
        body = ""
        if isinstance(e, urllib.error.HTTPError): body = e.read()[:200]
        msg = f"{city} 失敗 {type(e).__name__} {e} {body}"
    print(msg)
    time.sleep(3)
