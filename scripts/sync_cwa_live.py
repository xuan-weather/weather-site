#!/usr/bin/env python3
import json, urllib.request
from datetime import datetime, timezone
from pathlib import Path
BASE = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/"
PRODUCTS = {"ten_min":"O-A0003-001.json","hourly":"O-A0001-001.json","rain":"O-A0002-001.json"}
INVALID = {"","X","-99","-98","-990","--","-"}
def get_json(url):
    req=urllib.request.Request(url,headers={"User-Agent":"WeatherJournal-CWA/1.0","Cache-Control":"no-cache"})
    with urllib.request.urlopen(req,timeout=45) as r: return json.load(r)
def rows_of(data):
    paths=[data.get("records",{}).get("Station"),data.get("cwaopendata",{}).get("dataset",{}).get("Station"),data.get("cwaopendata",{}).get("Station"),data.get("dataset",{}).get("Station")]
    return next((x for x in paths if isinstance(x,list)),[])
def val(x):
    if x is None or str(x).strip().upper() in INVALID:return None
    try:return float(x)
    except (TypeError,ValueError):return None
def stamp(s):
    x=s.get("ObsTime",{})
    return x.get("DateTime","") if isinstance(x,dict) else str(x or "")
def coords(s):
    arr=s.get("GeoInfo",{}).get("Coordinates",[])
    for c in sorted(arr,key=lambda x:0 if x.get("CoordinateName")=="WGS84" else 1):
        try:
            lat,lon=float(c["StationLatitude"]),float(c["StationLongitude"])
            if 5<=lat<=35 and 110<=lon<=130:return lat,lon
        except (KeyError,TypeError,ValueError):pass
    return None,None
def main():
    datasets={k:rows_of(get_json(BASE+v)) for k,v in PRODUCTS.items()}
    merged={}
    for key in ("hourly","ten_min","rain"):
        for s in datasets[key]:
            sid=str(s.get("StationId") or "")
            if not sid:continue
            merged.setdefault(sid,{"stationId":sid,"name":s.get("StationName",""),"county":s.get("GeoInfo",{}).get("CountyName",""),"town":s.get("GeoInfo",{}).get("TownName",""),"latitude":None,"longitude":None,"observedAt":None,"temperature":None,"humidity":None,"windSpeed":None,"windDirection":None,"pressure":None,"weather":None,"rain10m":None,"rain1h":None,"rain24h":None,"gust":None,"visibility":None})
            d=merged[sid];lat,lon=coords(s)
            if lat is not None:d["latitude"],d["longitude"]=lat,lon
            t=stamp(s)
            if t and (not d["observedAt"] or t>d["observedAt"]):d["observedAt"]=t
            w=s.get("WeatherElement",{})
            if key in ("hourly","ten_min"):
                for target,source in (("temperature","AirTemperature"),("humidity","RelativeHumidity"),("windSpeed","WindSpeed"),("windDirection","WindDirection"),("pressure","AirPressure"),("weather","Weather")):
                    v=w.get(source) if source=="Weather" else val(w.get(source))
                    if v is not None and v!="":d[target]=v
                gust=val(w.get("GustInfo",{}).get("PeakGustSpeed"))
                if gust is not None:d["gust"]=gust
                d["visibility"]=w.get("VisibilityDescription") or d["visibility"]
            if key=="rain":
                rw=s.get("RainfallElement",w)
                for target,source in (("rain10m","Past10Min"),("rain1h","Past1hr"),("rain24h","Past24hr")):
                    v=val(rw.get(source,{}).get("Precipitation") if isinstance(rw.get(source),dict) else None)
                    if v is not None:d[target]=v
    stations=[x for x in merged.values() if x["latitude"] is not None and x["longitude"] is not None]
    latest=max((x["observedAt"] or "" for x in stations),default="")
    out={"success":True,"source":"中央氣象署 CWA Open Data","generatedAt":datetime.now(timezone.utc).isoformat(),"latestObservationAt":latest,"stationCount":len(stations),"stations":stations}
    Path("data").mkdir(exist_ok=True)
    Path("data/cwa-live.json").write_text(json.dumps(out,ensure_ascii=False,separators=(",",":"))+"\n",encoding="utf-8")
    print(f"Published {len(stations)} CWA stations; newest observation {latest}")
if __name__=="__main__":main()
