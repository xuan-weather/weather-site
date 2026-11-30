#!/usr/bin/env python3
"""Append one validated CWA observation sample per station to the historical trend file."""
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
SOURCE = DATA / "cwa-O-A0003-001.json"
OUT = DATA / "history" / "cwa-o-a0003-001-history.json"

def number(value):
    try:
        n = float(value)
        return n if n == n and abs(n) != float("inf") and n > -90 else None
    except (TypeError, ValueError):
        return None

def deep_pick(obj, keys):
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] not in (None, "", "-99", "X"):
                return obj[key]
        for value in obj.values():
            found = deep_pick(value, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = deep_pick(value, keys)
            if found is not None:
                return found
    return None

def main():
    raw = json.loads(SOURCE.read_text(encoding="utf-8"))
    stations = raw.get("records", {}).get("Station", [])
    if not isinstance(stations, list) or not stations:
        raise RuntimeError("CWA O-A0003-001 has no station records")
    payload = {"source": "中央氣象署 O-A0003-001", "updatedAt": None, "stations": {}}
    if OUT.exists():
        try:
            payload = json.loads(OUT.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    payload.setdefault("stations", {})
    added = 0
    for station in stations:
        sid = str(station.get("StationId") or station.get("StationID") or "").strip()
        obs = station.get("ObsTime", {})
        stamp = obs.get("DateTime") if isinstance(obs, dict) else obs
        if not sid or not stamp:
            continue
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            ts = int(dt.timestamp() * 1000)
        except ValueError:
            continue
        weather = station.get("WeatherElement") or {}
        gust = (weather.get("GustInfo") or {}).get("PeakGustSpeed")
        max10 = ((weather.get("Max10MinAverage") or {}).get("WindSpeed"))
        rainfall = deep_pick(station.get("RainfallElement") or {}, (
            "Past24hr", "Past24Hours", "Precipitation24hr", "Precipitation24Hours",
            "Past24HourPrecipitation", "Rainfall24hr"
        ))
        point = {
            "ts": ts,
            "temp": number(weather.get("AirTemperature")),
            "rain24h": number(rainfall),
            "windGust": number(gust),
            "max10MinWind": number(max10)
        }
        points = payload["stations"].setdefault(sid, [])
        if not points or points[-1].get("ts") != ts:
            points.append(point)
            added += 1
        # Keep 30 days of 10-minute observations per station.
        cutoff = ts - 30 * 24 * 60 * 60 * 1000
        payload["stations"][sid] = [p for p in points if int(p.get("ts", 0)) >= cutoff][-4320:]
    if not any(payload["stations"].values()):
        raise RuntimeError("No historical points could be generated")
    if added == 0:
        print(f"History unchanged: no new official observation timestamps; stations: {len(payload['stations'])}")
        return
    payload["updatedAt"] = datetime.now().astimezone().isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(OUT)
    print(f"History samples appended: {added}; stations: {len(payload['stations'])}")

if __name__ == "__main__":
    main()
