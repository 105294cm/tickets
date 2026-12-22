"""測試 Fli：查首爾、新加坡、西雅圖幾個日期，和現在 SerpApi 的資料比對。不用 SerpApi 額度。"""
import json, sys, time, traceback
from fli.models import (Airport, Airline, PassengerInfo, SeatType, MaxStops, SortBy, TripType,
                        FlightSegment, TimeRestrictions, FlightSearchFilters, DateSearchFilters)
from fli.search import SearchFlights, SearchDates

DRY = "--dry" in sys.argv
data = json.load(open("data/fares.json")) if not DRY else {"routes": {}}
out = {"tests": []}

def seg(a, b, day, h=None):
    return FlightSegment(departure_airport=[[Airport[a], 0]], arrival_airport=[[Airport[b], 0]], travel_date=day,
                         time_restrictions=TimeRestrictions(earliest_departure=h[0], latest_departure=h[1]) if h else None)

def legs(f):
    return [{"no": f"{l.airline.name.lstrip('_')} {l.flight_number}", "dep": l.departure_datetime.strftime("%m-%d %H:%M"),
             "from": l.departure_airport.name, "to": l.arrival_airport.name} for l in f.legs]

def flights(name, segs, trip, ours, top_n=2):
    t0 = time.time(); rec = {"name": name, "ours": ours}
    try:
        flt = FlightSearchFilters(trip_type=trip, passenger_info=PassengerInfo(adults=1), flight_segments=segs,
                                  stops=MaxStops.NON_STOP, seat_type=SeatType.ECONOMY, airlines=[Airline.CI], sort_by=SortBy.CHEAPEST)
        if DRY: print("建立成功", name); return
        res = SearchFlights().search(flt, top_n=top_n if trip != TripType.ONE_WAY else 5, currency="TWD", **LOC) if trip != TripType.ONE_WAY else SearchFlights().search(flt, currency="TWD", **LOC) or []
        rows = []
        for r in res[:6]:
            parts = r if isinstance(r, tuple) else (r,)
            rows.append({"price": [p.price for p in parts], "legs": [x for p in parts for x in legs(p)]})
        rec.update(ok=True, n=len(res), rows=rows)
    except Exception as e:
        rec.update(ok=False, error=f"{type(e).__name__}: {e}"[:400]); traceback.print_exc()
    rec["sec"] = round(time.time() - t0, 1); out["tests"].append(rec); print(json.dumps(rec, ensure_ascii=False))

def dates(name, a, b, frm, to, days, ours):
    t0 = time.time(); rec = {"name": name, "ours": ours}
    try:
        f = DateSearchFilters(trip_type=TripType.ROUND_TRIP, passenger_info=PassengerInfo(adults=1),
                              flight_segments=[seg(a, b, frm), seg(b, a, str(__import__("datetime").date.fromisoformat(frm) + __import__("datetime").timedelta(days=days)))],
                              stops=MaxStops.NON_STOP, seat_type=SeatType.ECONOMY, airlines=[Airline.CI], from_date=frm, to_date=to, duration=days)
        if DRY: print("建立成功", name); return
        res = SearchDates().search(f, currency="TWD", **LOC) or []
        rec.update(ok=True, rows=[[r.date[0].strftime("%Y-%m-%d"), r.price] for r in res])
    except Exception as e:
        rec.update(ok=False, error=f"{type(e).__name__}: {e}"[:400]); traceback.print_exc()
    rec["sec"] = round(time.time() - t0, 1); out["tests"].append(rec); print(json.dumps(rec, ensure_ascii=False))

R = data["routes"]
def our(key, dep):
    t = R.get(key, {}).get("trips", {}).get(dep, {})
    return {"price": t.get("price"), "min": t.get("min"), "checked": t.get("checked")}

import os
LOC = {} if os.environ.get("NOLOC") else {"language": "zh-TW", "country": "TW"}
print("版本", __import__("importlib.metadata").metadata.version("flights"), "語系", LOC or "預設")
flights("首爾 3/5–3/7 不限時段", [seg("TPE", "ICN", "2027-03-05"), seg("ICN", "TPE", "2027-03-07")], TripType.ROUND_TRIP, our("tpe-icn-42", "2027-03-05"), 3)
flights("首爾 3/5 單程", [seg("TPE", "ICN", "2027-03-05")], TripType.ONE_WAY, our("tpe-icn-42", "2027-03-05"), 1)
dates("首爾 3 月第一週每天出發、玩 2 天", "TPE", "ICN", "2027-03-01", "2027-03-07", 2, {})
json.dump(out, open("fli_test.json", "w"), ensure_ascii=False, indent=1)
