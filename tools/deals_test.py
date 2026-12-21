"""測試：從桃園出發的 Google 航班特價，只查 1 次。結果存成 deals_test.json（不含金鑰）。"""
import json, os, urllib.parse, urllib.request
key = os.environ["SERPAPI_KEY"].strip()
p = {"engine": "google_flights_deals", "departure_id": "TPE", "currency": "TWD", "gl": "tw", "hl": "zh-tw", "api_key": key}
with urllib.request.urlopen("https://serpapi.com/search.json?" + urllib.parse.urlencode(p), timeout=120) as r:
    raw = r.read().decode()
raw = raw.replace(key, "***")
res = json.loads(raw)
for k in ("search_metadata",):
    res.pop(k, None)
json.dump(res, open("deals_test.json", "w"), ensure_ascii=False, indent=1)
print("錯誤：", res.get("error"))
print("回傳欄位：", list(res))
deals = res.get("deals") or []
print("特價筆數：", len(deals))
for x in deals:
    print(json.dumps({k: v for k, v in x.items() if k not in ("thumbnail", "serpapi_link", "google_flights_link")}, ensure_ascii=False))
