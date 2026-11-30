import json
import os
import sys
import time
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CWA_KEY = os.environ.get("CWA_API_KEY", "").strip()
MOENV_KEY = os.environ.get("MOENV_API_KEY", "").strip()
DATA = Path("data")
OUT = DATA / "weather-products.json"
FORECAST_OUT = DATA / "cwa-forecast-24h.json"
AIR_OUT = DATA / "air-quality.json"


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Xuan-Weather/1.1"})
    for attempt in range(1, 5):
        try:
            print(f"API 請求中（第 {attempt}/4 次，逾時 90 秒）", flush=True)
            with urllib.request.urlopen(req, timeout=90) as response:
                payload = json.loads(response.read().decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("API 回傳格式不是 JSON object")
            return payload
        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt == 4:
                raise
            print(f"API HTTP {error.code}，稍後重試", flush=True)
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, json.JSONDecodeError) as error:
            if attempt == 4:
                raise
            print(f"API 暫時性錯誤：{error}", flush=True)
        time.sleep(8 * (2 ** (attempt - 1)))
    raise RuntimeError("API 重試次數已用盡")


def fetch_cwa_forecast():
    if not CWA_KEY:
        raise ValueError("缺少 GitHub Secret CWA_API_KEY")
    query = urllib.parse.urlencode({"Authorization": CWA_KEY, "format": "JSON"})
    payload = get_json("https://opendata.cwa.gov.tw/api/v1/rest/datastore/F-D0047-093?" + query)
    records = payload.get("records") or payload.get("Records") or {}
    locations = records.get("locations") or records.get("Locations")
    if not isinstance(locations, list) or not locations:
        raise ValueError("CWA F-D0047-093 沒有有效的鄉鎮預報 locations")
    town_count = sum(len(group.get("location", [])) for group in locations
                     if isinstance(group, dict) and isinstance(group.get("location", []), list))
    if town_count < 100:
        raise ValueError(f"CWA 鄉鎮預報筆數異常：{town_count}")
    description = records.get("datasetDescription", "F-D0047-093")
    return locations, description, town_count


def extract_rows(payload, dataset_id):
    records = payload.get("records", payload.get("Records"))
    if isinstance(records, dict):
        records = records.get("data") or records.get("Data") or records.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError(f"{dataset_id} 沒有有效資料")
    return [row for row in records if isinstance(row, dict)]


def fetch_moenv(dataset_id):
    if not MOENV_KEY:
        raise ValueError("缺少 GitHub Secret MOENV_API_KEY")
    query = urllib.parse.urlencode({"api_key": MOENV_KEY, "limit": "1000", "format": "JSON"})
    payload = get_json(f"https://data.moenv.gov.tw/api/v2/{dataset_id.lower()}?{query}")
    return extract_rows(payload, dataset_id)


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    previous_products = read_json(OUT) or {}
    previous_forecast = read_json(FORECAST_OUT) or {}
    previous_air = read_json(AIR_OUT) or {}
    successful, failures = [], []

    # 各資料來源分別抓取；單一 API 故障不阻止其他資料更新。
    try:
        print("下載中央氣象署 F-D0047-093 鄉鎮預報…", flush=True)
        locations, description, town_count = fetch_cwa_forecast()
        forecast = {"success": True, "records": {"locations": locations, "datasetDescription": description},
                    "updatedAt": datetime.now(timezone.utc).isoformat(), "source": "中央氣象署 F-D0047-093"}
        successful.append("forecast")
        print(f"預報鄉鎮：{town_count}", flush=True)
    except Exception as error:
        failures.append(f"forecast: {error}")
        forecast = previous_forecast or None
        if forecast:
            print("預報 API 失敗，保留上一份有效預報檔，不覆寫。", flush=True)

    try:
        print("下載環境部 AQX_P_432 空氣品質…", flush=True)
        aqi_rows = fetch_moenv("AQX_P_432")
        air = {"success": True, "records": {"data": aqi_rows},
               "updatedAt": datetime.now(timezone.utc).isoformat(), "source": "環境部 AQX_P_432"}
        successful.append("aqi")
        print(f"AQI 測站：{len(aqi_rows)}", flush=True)
    except Exception as error:
        failures.append(f"aqi: {error}")
        air = previous_air or None
        if air:
            print("AQI API 失敗，保留上一份有效空品檔，不覆寫。", flush=True)

    try:
        print("下載環境部 UV_S_01 紫外線…", flush=True)
        uv_rows = fetch_moenv("UV_S_01")
        successful.append("uv")
        print(f"UV 測站：{len(uv_rows)}", flush=True)
    except Exception as error:
        failures.append(f"uv: {error}")
        uv_rows = previous_products.get("uv") or []
        if uv_rows:
            print("UV API 失敗，沿用 weather-products.json 內上一份有效 UV 資料。", flush=True)

    if forecast:
        atomic_write(FORECAST_OUT, forecast)
        print(f"已寫入前端預報檔：{FORECAST_OUT}", flush=True)
    if air:
        atomic_write(AIR_OUT, air)
        print(f"已寫入前端空品檔：{AIR_OUT}", flush=True)

    if not successful:
        raise RuntimeError("本輪沒有任何資料來源成功更新；已保留既有資料。 " + "；".join(failures))

    combined = {
        "success": True,
        "source": {"forecast": "中央氣象署 F-D0047-093", "aqi": "環境部 AQX_P_432", "uv": "環境部 UV_S_01"},
        "forecast": {"dataset": "F-D0047-093",
                     "description": (forecast or {}).get("records", {}).get("datasetDescription", ""),
                     "locations": (forecast or {}).get("records", {}).get("locations", [])},
        "aqi": (air or {}).get("records", {}).get("data", []),
        "uv": uv_rows,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "sourceUpdated": {
            "forecast": (forecast or {}).get("updatedAt"),
            "aqi": (air or {}).get("updatedAt"),
            "uv": datetime.now(timezone.utc).isoformat() if "uv" in successful else previous_products.get("sourceUpdated", {}).get("uv"),
        },
        "warnings": failures,
    }
    atomic_write(OUT, combined)
    print("更新完成；成功來源：" + ", ".join(successful), flush=True)
    if failures:
        print("部分來源警告：" + "；".join(failures), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"天氣預報與環境資料更新失敗：{exc}", file=sys.stderr)
        sys.exit(1)
