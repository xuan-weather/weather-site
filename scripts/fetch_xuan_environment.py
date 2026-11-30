#!/usr/bin/env python3
"""Fetch supplemental WRA hydrology and CWA lightning observations."""
import io,json,os,re,urllib.request,zipfile
from datetime import datetime,timezone,timedelta
from pathlib import Path
from xml.etree import ElementTree as ET
ROOT=Path(__file__).resolve().parents[1];DATA=ROOT/"data";DATA.mkdir(parents=True,exist_ok=True)
NOW=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
def get_json(url,headers=None):
 req=urllib.request.Request(url,headers={"User-Agent":"XuanWeather/1.0","Accept":"application/json",**(headers or {})})
 with urllib.request.urlopen(req,timeout=35) as r:return json.loads(r.read().decode("utf-8-sig"))
def write(path,payload):
 tmp=path.with_suffix(path.suffix+".tmp");tmp.write_text(json.dumps(payload,ensure_ascii=False,separators=(",",":"))+"\n",encoding="utf-8");tmp.replace(path)
def rows_of(payload):
 found=[]
 def walk(x,d=0):
  if d>7:return
  if isinstance(x,list):
   if x and all(isinstance(i,dict) for i in x):
    keys={str(k).lower() for i in x[:20] for k in i}
    if keys&{"reservoirname","stationname","waterlevel","reservoiridentifier","stationid"}:found.append(x)
   for i in x[:20000]:
    if isinstance(i,(dict,list)):walk(i,d+1)
  elif isinstance(x,dict):
   for v in x.values():
    if isinstance(v,(dict,list)):walk(v,d+1)
 walk(payload);return max(found,key=len) if found else []
def pick(r,*keys):
 m={str(k).lower():v for k,v in r.items()}
 for k in keys:
  v=m.get(k.lower())
  if v not in (None,"","-99","X","-"):return v
def num(v):
 try:
  x=float(str(v).replace(",",""));return x if x==x and abs(x)!=float("inf") else None
 except (TypeError,ValueError):return None
def hydrology():
 urls={"reservoir":"https://opendata.wra.gov.tw/api/v2/2be9044c-6e44-4856-aad5-dd108c2e6679?format=JSON&sort=_importdate%20desc","river":"https://opendata.wra.gov.tw/api/v2/73c4c3de-4045-4765-abeb-89f9f9cd5ff0?format=JSON&sort=_importdate%20desc"}
 out={"source":"經濟部水利署開放資料","fetchedAt":NOW,"reservoirs":[],"rivers":[],"warnings":[]}
 for kind,url in urls.items():
  try:
   rows=rows_of(get_json(url,{"Cache-Control":"no-cache"}))
   if not rows:raise ValueError("no recognized records")
   for r in rows:
    if kind=="reservoir":
     name=pick(r,"reservoirname","reservoir_name","name")
     if name:out["reservoirs"].append({"name":str(name),"county":str(pick(r,"county","countyname","area") or ""),"time":pick(r,"observationtime","recordtime","datetime","_importdate"),"level":num(pick(r,"waterlevel","water_level")),"fullLevel":num(pick(r,"fullwaterlevel","nwl","nwlmax")),"storage":num(pick(r,"effectivewaterstoragecapacity","effectivecapacity","storage")),"percent":num(pick(r,"percentageofeffectivecapacity","percentage","percent","storagepercentage","effectivecapacitypercentage")),"inflow":num(pick(r,"inflowdischarge","inflowvolume","inflow")),"outflow":num(pick(r,"totaloutflow","outflowtotal","outflow"))})
    else:
     level=num(pick(r,"waterlevel","water_level"))
     if level is not None:out["rivers"].append({"name":str(pick(r,"stationname","station_name","name","observatoryname","stationid") or "水位站"),"stationId":str(pick(r,"stationid","station_id","observatoryidentifier") or ""),"county":str(pick(r,"county","countyname","city","town") or ""),"time":pick(r,"datetime","observationtime","recordtime"),"level":level})
   if not out["reservoirs" if kind=="reservoir" else "rivers"]:raise ValueError("no usable values")
  except Exception as e:out["warnings"].append(kind+":"+type(e).__name__);print("::warning::WRA "+kind+" fetch failed: "+type(e).__name__)
 path=DATA/"hydrology-monitoring.json"
 if out["reservoirs"] or out["rivers"]:write(path,out);print("WRA rows:",len(out["reservoirs"]),len(out["rivers"]))
 elif not path.exists():write(path,out)
 else:print("No valid WRA rows; preserving previous data")
def lightning():
 key=os.environ.get("CWA_API_KEY","").strip()
 if not key:raise RuntimeError("CWA_API_KEY missing")
 req=urllib.request.Request("https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0039-001?format=KMZ",headers={"Authorization":key,"Accept":"application/vnd.google-earth.kmz,application/zip,application/octet-stream,*/*","User-Agent":"XuanWeather/1.0"})
 with urllib.request.urlopen(req,timeout=45) as r:raw=r.read()
 if raw[:2]==b"PK":
  with zipfile.ZipFile(io.BytesIO(raw)) as z:
   name=next((n for n in z.namelist() if n.lower().endswith(".kml")),None)
   if not name:raise ValueError("KML missing")
   raw=z.read(name)
 root=ET.fromstring(raw);ns={"k":"http://www.opengis.net/kml/2.2"};strikes=[]
 for p in root.findall(".//k:Placemark",ns):
  name=(p.findtext("k:name",default="",namespaces=ns) or "").strip();desc=(p.findtext("k:description",default="",namespaces=ns) or "").strip()
  c=p.findtext(".//k:Point/k:coordinates",default="",namespaces=ns)
  if not c:
   node=p.find(".//{http://www.opengis.net/kml/2.2}coordinates");c=node.text if node is not None else ""
  if not c:continue
  a=c.strip().split(",")
  if len(a)<2:continue
  lon,lat=num(a[0]),num(a[1])
  if lat is None or lon is None or not(17<=lat<=30 and 115<=lon<=125):continue
  label=name+" "+desc;kind="對地閃電" if re.search(r"對地|ground",label,re.I) else ("雲間閃電" if re.search(r"雲間|雲內|cloud",label,re.I) else "閃電")
  m=re.search(r"(20\d{2})[-/](\d{2})[-/](\d{2})[ T](\d{2}):(\d{2})",label);stamp=None
  if m:
   dt=datetime(*(int(x) for x in m.groups()),tzinfo=timezone.utc);stamp=dt.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="minutes")
  strikes.append({"type":kind,"lat":round(lat,3),"lon":round(lon,3),"time":stamp,"label":name[:120]})
 path=DATA/"lightning-observations.json";old={}
 if path.exists():
  try:old=json.loads(path.read_text(encoding="utf-8"))
  except Exception:pass
 payload={"source":"CWA O-A0039-001","fetchedAt":NOW,"windowHours":1,"strikes":strikes,"note":"資料涵蓋近一小時；時間依 KMZ 標記解析"}
 if old.get("strikes")!=strikes:write(path,payload)
 print("CWA lightning strikes:",len(strikes))
if __name__=="__main__":
 hydrology()
 try:lightning()
 except Exception as e:
  print("::warning::Lightning fetch failed: "+type(e).__name__)
  p=DATA/"lightning-observations.json"
  if not p.exists():write(p,{"source":"CWA O-A0039-001","fetchedAt":NOW,"windowHours":1,"strikes":[],"note":"首次同步尚未成功，請檢查 CWA_API_KEY 與資料服務"})
