#!/usr/bin/env python3
"""Fetch official WRA hydrology and CWA lightning observations with strict validation."""
import io, json, os, re, time, urllib.request, zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/"data"
DATA.mkdir(parents=True,exist_ok=True)
NOW=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

def request_bytes(url, headers=None, attempts=3):
    last=None
    for n in range(attempts):
        try:
            req=urllib.request.Request(url,headers={
                "User-Agent":"Mozilla/5.0 (compatible; XuanWeather/1.0)",
                "Accept":"application/json,application/vnd.google-earth.kmz,application/zip,application/octet-stream,*/*",
                "Cache-Control":"no-cache",
                **(headers or {})
            })
            with urllib.request.urlopen(req,timeout=45) as response:
                raw=response.read()
                if response.status != 200: raise RuntimeError("HTTP "+str(response.status))
                if not raw: raise ValueError("empty response")
                return raw
        except Exception as e:
            last=e
            if n+1<attempts: time.sleep(2*(n+1))
    raise last

def get_json(url):
    raw=request_bytes(url)
    try:
        payload=json.loads(raw.decode("utf-8-sig"))
    except Exception as e:
        preview=raw[:180].decode("utf-8",errors="replace").replace("\\n"," ")
        raise ValueError("response is not JSON: "+preview) from e
    if not isinstance(payload,(dict,list)): raise ValueError("unexpected JSON root")
    return payload

def write(path,payload):
    tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(payload,ensure_ascii=False,separators=(",",":"))+"\\n",encoding="utf-8")
    tmp.replace(path)

def rows_of(payload):
    if isinstance(payload,list): return [x for x in payload if isinstance(x,dict)]
    preferred=("records","data","result","items","reservoirs","stations")
    for key in preferred:
        value=payload.get(key)
        if isinstance(value,list) and value and isinstance(value[0],dict): return value
        if isinstance(value,dict):
            for nested in ("records","data","items","Data","Record"):
                v=value.get(nested)
                if isinstance(v,list) and v and isinstance(v[0],dict): return v
    found=[]
    def walk(x,depth=0):
        if depth>6:return
        if isinstance(x,list):
            if x and isinstance(x[0],dict): found.append(x)
            for item in x[:10000]:
                if isinstance(item,(dict,list)):walk(item,depth+1)
        elif isinstance(x,dict):
            for value in x.values():
                if isinstance(value,(dict,list)):walk(value,depth+1)
    walk(payload)
    return max(found,key=len) if found else []

def pick(row,*keys):
    values={str(k).lower():v for k,v in row.items()}
    for key in keys:
        v=values.get(key.lower())
        if v not in (None,"","-99","X","-"): return v

def num(v):
    try:
        x=float(str(v).replace(",",""))
        return x if x==x and abs(x)!=float("inf") else None
    except (TypeError,ValueError): return None

def hydrology():
    # Official WRA open-data resource IDs listed by data.gov.tw.
    endpoints={
        "reservoir":"https://data.wra.gov.tw/Service/OpenData.aspx?format=json&id=1602CA19-B224-4CC3-AA31-11B1B124530F",
        "river":"https://data.wra.gov.tw/Service/OpenData.aspx?format=json&id=2D09DB8B-6A1B-485E-88B5-923A462F475C"
    }
    out={"source":"經濟部水利署開放資料","fetchedAt":NOW,"reservoirs":[],"rivers":[],"warnings":[]}
    for kind,url in endpoints.items():
        try:
            payload=get_json(url)
            rows=rows_of(payload)
            if not rows: raise ValueError("JSON has no record array")
            for row in rows:
                if kind=="reservoir":
                    code=pick(row,"ReservoirIdentifier","reservoirid","stationid","id")
                    name=pick(row,"ReservoirName","reservoirname","name") or code
                    if not name: continue
                    storage=num(pick(row,"EffectiveWaterStorageCapacity","effectivewaterstoragecapacity","effectivecapacity","storage"))
                    percent=num(pick(row,"PercentageOfEffectiveCapacity","percentageofeffectivecapacity","storagepercentage","percentage","percent"))
                    if percent is None and storage is not None:
                        total=num(pick(row,"TotalCapacity","DesignedEffectiveCapacity","DesignedCapacity"))
                        if total and total>0: percent=storage/total*100
                    out["reservoirs"].append({
                        "name":str(name),"county":str(pick(row,"County","CountyName","Area","area") or ""),
                        "time":pick(row,"ObservationTime","observationtime","RecordTime","datetime"),
                        "level":num(pick(row,"WaterLevel","waterlevel")),
                        "fullLevel":num(pick(row,"FullWaterLevel","fullwaterlevel","NWLMax")),
                        "storage":storage,"percent":percent,
                        "inflow":num(pick(row,"InflowDischarge","inflowdischarge","Inflow")),
                        "outflow":num(pick(row,"TotalOutflow","totaloutflow","OutflowTotal"))
                    })
                else:
                    level=num(pick(row,"WaterLevel","waterlevel"))
                    if level is None: continue
                    sid=pick(row,"StationIdentifier","ObservatoryIdentifier","ST_NO","StationId","StationID","stationid")
                    out["rivers"].append({
                        "name":str(pick(row,"StationName","ObservatoryName","Name","stationname") or sid or "水位站"),
                        "stationId":str(sid or ""),
                        "county":str(pick(row,"County","CountyName","City","Town") or ""),
                        "time":pick(row,"RecordTime","DateTime","datetime","observationtime"),
                        "level":level
                    })
            key="reservoirs" if kind=="reservoir" else "rivers"
            if not out[key]: raise ValueError("records found but no usable "+("reservoir" if kind=="reservoir" else "water-level")+" values")
            print("WRA",kind,"records:",len(out[key]))
        except Exception as e:
            out["warnings"].append(kind+":"+type(e).__name__)
            print("::warning::WRA",kind,"fetch failed:",repr(e))
    path=DATA/"hydrology-monitoring.json"
    if out["reservoirs"] or out["rivers"]:
        write(path,out)
    elif path.exists():
        print("No valid WRA rows; preserving last valid data")
    else:
        write(path,out)

def lightning():
    key=os.environ.get("CWA_API_KEY","").strip()
    if not key: raise RuntimeError("CWA_API_KEY missing")
    # CWA's official file download endpoint requires Authorization as a query parameter.
    from urllib.parse import urlencode
    query=urlencode({"Authorization":key,"format":"KMZ"})
    url="https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/O-A0039-001?"+query
    raw=request_bytes(url,headers={"Referer":"https://opendata.cwa.gov.tw/dataset/observation/O-A0039-001"})
    if raw[:2]==b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            kml=next((name for name in archive.namelist() if name.lower().endswith(".kml")),None)
            if not kml: raise ValueError("KMZ archive contains no KML")
            raw=archive.read(kml)
    elif raw.lstrip().startswith(b"<?xml") or raw.lstrip().startswith(b"<"):
        # Some gateways return a KML document directly; reject HTML error pages.
        if b"<kml" not in raw[:1000].lower(): raise ValueError("CWA returned an XML/HTML error instead of KMZ")
    root=ET.fromstring(raw)
    ns={"k":"http://www.opengis.net/kml/2.2"}
    strikes=[]
    for placemark in root.findall(".//k:Placemark",ns):
        name=(placemark.findtext("k:name",default="",namespaces=ns) or "").strip()
        desc=(placemark.findtext("k:description",default="",namespaces=ns) or "").strip()
        coords=placemark.findtext(".//k:Point/k:coordinates",default="",namespaces=ns)
        if not coords:
            node=placemark.find(".//{http://www.opengis.net/kml/2.2}coordinates")
            coords=node.text if node is not None else ""
        if not coords: continue
        parts=coords.strip().split(",")
        if len(parts)<2: continue
        lon,lat=num(parts[0]),num(parts[1])
        if lat is None or lon is None or not (17<=lat<=30 and 115<=lon<=125): continue
        label=(name+" "+desc)
        kind="對地閃電" if re.search(r"對地|ground",label,re.I) else ("雲間閃電" if re.search(r"雲間|雲內|cloud",label,re.I) else "閃電")
        match=re.search(r"(20\\d{2})[-/](\\d{2})[-/](\\d{2})[ T](\\d{2}):(\\d{2})",label)
        stamp=None
        if match:
            dt=datetime(*(int(x) for x in match.groups()),tzinfo=timezone.utc)
            stamp=dt.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="minutes")
        strikes.append({"type":kind,"lat":round(lat,4),"lon":round(lon,4),"time":stamp,"label":name[:120]})
    payload={"source":"CWA O-A0039-001","fetchedAt":NOW,"windowHours":1,"strikes":strikes,"note":"官方 KMZ 近一小時閃電定位；資料每5分鐘更新"}
    write(DATA/"lightning-observations.json",payload)
    print("CWA lightning strikes:",len(strikes))

if __name__=="__main__":
    hydrology()
    try: lightning()
    except Exception as error:
        print("::warning::Lightning fetch failed:",repr(error))
        path=DATA/"lightning-observations.json"
        if not path.exists():
            write(path,{"source":"CWA O-A0039-001","fetchedAt":NOW,"windowHours":1,"strikes":[],"note":"資料擷取失敗，等待下一次同步"})
