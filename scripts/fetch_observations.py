import copy
from concurrent.futures import ThreadPoolExecutor, as_completed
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

API_KEY = os.environ.get("CWA_API_KEY")

# 保留三份官方原始資料，並另外產生 app.js 使用的整合檔。
DATASETS = (
    "O-A0001-001",  # 整點觀測
    "O-A0002-001",  # 雨量觀測
    "O-A0003-001",  # 10 分鐘即時觀測（優先覆蓋較舊觀測欄位）
)


def get_records(payload, dataset_id):
    records = payload.get("records")
    if not isinstance(records, dict):
        records = payload.get("result", {}).get("records")

    stations = records.get("Station") if isinstance(records, dict) else None
    if not isinstance(stations, list) or not stations:
        raise ValueError(f"{dataset_id} 沒有取得有效測站資料")
    return stations


def fetch_dataset(dataset_id):
    base_url = (
        "https://opendata.cwa.gov.tw/api/v1/rest/datastore/"
        + dataset_id
    )
    params = urllib.parse.urlencode({
        "Authorization": API_KEY,
        "format": "JSON",
    })
    request = urllib.request.Request(
        f"{base_url}?{params}",
        headers={"User-Agent": "Xuan-Weather/1.1"},
    )

    # CWA API 偶爾會出現讀取逾時或短暫服務異常。
    # 每個資料集最多嘗試 4 次，避免單次網路抖動中斷整批更新。
    max_attempts = 3
    timeout_seconds = 25
    for attempt in range(1, max_attempts + 1):
        try:
            print(
                f"{dataset_id} 請求中（第 {attempt}/{max_attempts} 次，"
                f"逾時上限 {timeout_seconds} 秒）",
                flush=True,
            )
            with urllib.request.urlopen(
                request, timeout=timeout_seconds
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))

            if not isinstance(payload, dict):
                raise ValueError(f"{dataset_id} 回傳格式錯誤")

            stations = get_records(payload, dataset_id)
            return payload, stations

        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable:
                print(f"{dataset_id} 不可重試的 HTTP {error.code}，改用快取", flush=True)
                break
            if attempt == max_attempts:
                print(f"{dataset_id} 已達重試上限，改用快取", flush=True)
                break
            print(
                f"{dataset_id} HTTP {error.code}，稍後重試",
                flush=True,
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            ConnectionError,
            json.JSONDecodeError,
            ValueError,
        ) as error:
            if attempt == max_attempts:
                print(f"{dataset_id} 已達重試上限，改用快取：{error}", flush=True)
                break
            print(
                f"{dataset_id} 暫時性連線／讀取錯誤：{error}",
                flush=True,
            )

        delay = 5 * (2 ** (attempt - 1))
        print(f"{dataset_id} 等待 {delay} 秒後重試", flush=True)
        time.sleep(delay)

    # API 多次逾時時，優先沿用 repository 內最近一次有效快取，
    # 避免單一資料集故障讓其他可用觀測資料全部停止更新。
    cache_path = Path("data") / f"cwa-{dataset_id}.json"
    if cache_path.exists():
        try:
            cached_payload = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_stations = get_records(cached_payload, dataset_id)
            print(
                f"警告：{dataset_id} 本次 API 無法取得，改用快取資料 "
                f"({len(cached_stations)} 站；不覆寫原始快取)",
                flush=True,
            )
            return None, cached_stations
        except (OSError, json.JSONDecodeError, ValueError) as error:
            print(f"{dataset_id} 快取無效，無法沿用：{error}", flush=True)

    print(
        f"警告：{dataset_id} 本次抓取失敗且沒有有效快取，"
        "略過此資料集，繼續其他觀測來源。",
        flush=True,
    )
    return None, []


def get_station_id(station):
    value = (
        station.get("StationId")
        or station.get("StationID")
        or station.get("StationNo")
    )
    return str(value) if value is not None else None


def deep_merge(base, extra):
    """遞迴合併不同資料集欄位；後面資料集的值優先。"""
    if not isinstance(base, dict) or not isinstance(extra, dict):
        return copy.deepcopy(extra)

    result = copy.deepcopy(base)
    for key, value in extra.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def find_value(obj, target):
    if isinstance(obj, dict):
        if target in obj:
            return obj[target]
        for value in obj.values():
            found = find_value(value, target)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = find_value(value, target)
            if found is not None:
                return found
    return None


def merge_datasets(dataset_results):
    merged = {}
    source_counts = {}

    # 先整點，再雨量，最後以 10 分鐘即時觀測優先。
    for dataset_id in DATASETS:
        records = dataset_results[dataset_id]
        source_counts[dataset_id] = len(records)

        for station in records:
            station_id = get_station_id(station)
            if not station_id:
                continue

            if station_id not in merged:
                merged[station_id] = copy.deepcopy(station)
                merged[station_id]["DataSources"] = [dataset_id]
            else:
                merged[station_id] = deep_merge(merged[station_id], station)
                if dataset_id not in merged[station_id]["DataSources"]:
                    merged[station_id]["DataSources"].append(dataset_id)

    # app.js 的 parseStation() 讀取 WeatherElement.Now.Precipitation。
    # 若該欄位不存在，從合併後的雨量資料補入。
    for station in merged.values():
        weather = station.setdefault("WeatherElement", {})
        now = weather.setdefault("Now", {})
        if now.get("Precipitation") is None:
            rainfall = find_value(station.get("RainfallElement", {}), "Precipitation")
            if rainfall is not None:
                now["Precipitation"] = rainfall

    return list(merged.values()), source_counts


def atomic_write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(
            payload,
            file,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    temp_path.replace(path)


def latest_obs_time(stations):
    values = []
    for station in stations:
        obs = station.get("ObsTime")
        if isinstance(obs, dict):
            obs = obs.get("DateTime")
        if obs and obs != "-99":
            values.append(str(obs))
    return max(values) if values else "無 ObsTime 欄位"


def main():
    if not API_KEY:
        raise ValueError("找不到 CWA_API_KEY，請確認 GitHub Secrets 設定")

    # 先全部抓取與驗證成功，再一次產生四份檔案。
    fetched_payloads = {}
    dataset_results = {}

    print("開始平行取得三個 CWA 觀測資料集（各來源獨立重試與快取備援）", flush=True)
    with ThreadPoolExecutor(max_workers=len(DATASETS)) as executor:
        futures = {executor.submit(fetch_dataset, dataset_id): dataset_id
                   for dataset_id in DATASETS}
        for future in as_completed(futures):
            dataset_id = futures[future]
            try:
                payload, stations = future.result()
            except Exception as error:
                print(f"警告：{dataset_id} 抓取程序異常，將檢查快取：{error}", flush=True)
                payload, stations = None, []
            if payload is not None:
                fetched_payloads[dataset_id] = payload
            dataset_results[dataset_id] = stations
            status = "最新 API 資料" if payload is not None else "快取／可用資料"
            print(
                f"{dataset_id} {status}：{len(stations)} 站；"
                f"最新觀測時間：{latest_obs_time(stations)}",
                flush=True,
            )

    # 每個來源都必須有最新 API 或有效快取；缺少任一來源就不發布
    # 部分合併結果，以免資料欄位看似成功更新、實際卻不完整。
    missing_datasets = [dataset_id for dataset_id in DATASETS
                        if not dataset_results.get(dataset_id)]
    if missing_datasets:
        raise ValueError(
            "以下資料集沒有最新資料也沒有有效快取，保留上一版整合檔："
            + ", ".join(missing_datasets)
        )

    merged_stations, source_counts = merge_datasets(dataset_results)
    if not merged_stations:
        raise ValueError("整合後沒有有效測站")

    # Protect the published merged file if one or more sources are unavailable
    # and the merged station count unexpectedly collapses.
    merged_path = Path("data/cwa-observations.json")
    previous = None
    if merged_path.exists():
        try:
            previous = json.loads(merged_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = None
    previous_count = previous.get("stationCount", 0) if isinstance(previous, dict) else 0
    if previous_count and len(merged_stations) < previous_count * 0.7:
        raise ValueError(
            f"整合測站數異常下降：目前 {len(merged_stations)} 站，"
            f"前次 {previous_count} 站；為避免發布不完整資料，保留舊檔。"
        )

    # 1) 保留三份官方原始 JSON，供其他既有前端功能使用。
    for dataset_id, payload in fetched_payloads.items():
        output_path = Path("data") / f"cwa-{dataset_id}.json"
        atomic_write_json(output_path, payload)
        print(f"已更新：{output_path}")
    skipped = [dataset_id for dataset_id in DATASETS if not fetched_payloads.get(dataset_id)]
    if skipped:
        print(
            "部分來源使用快取或略過，未覆寫其原始 JSON：" + ", ".join(skipped),
            flush=True,
        )

    # 2) 同時更新 app.js 使用的整合格式，避免它繼續讀取舊檔。
    source_observation_times = {
        dataset_id: latest_obs_time(dataset_results[dataset_id])
        for dataset_id in DATASETS
    }
    merged_output = {
        "success": True,
        "source": "中央氣象署",
        "datasets": list(DATASETS),
        "sourceCounts": source_counts,
        "sourceObservationTimes": source_observation_times,
        "stationCount": len(merged_stations),
        "stations": merged_stations,
    }

    # 若官方資料內容沒有變動，沿用上次資料更新時間，
    # 避免每 5 分鐘只因時間戳不同就產生一筆無意義 Git commit。
    comparable_keys = (
        "success", "source", "datasets", "sourceCounts",
        "stationCount", "sourceObservationTimes", "stations",
    )
    unchanged = (
        isinstance(previous, dict)
        and all(previous.get(key) == merged_output.get(key)
                for key in comparable_keys)
    )
    merged_output["updatedAt"] = (
        previous.get("updatedAt")
        if unchanged and previous.get("updatedAt")
        else datetime.now(timezone.utc).isoformat()
    )

    atomic_write_json(merged_path, merged_output)

    print("--------------------------------")
    print("中央氣象署資料更新完成")
    print(f"整合測站：{len(merged_stations)}")
    print(f"各來源筆數：{source_counts}")
    print(f"各來源官方觀測時間：{source_observation_times}")
    print(f"整合檔最新觀測時間：{latest_obs_time(merged_stations)}")
    print(f"抓取完成時間（UTC）：{merged_output['updatedAt']}")
    print(f"已更新：{merged_path}")
    print("注意：抓取完成時間不等於各測站的官方觀測時間。")
    print("--------------------------------")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"氣象資料更新失敗：{error}")
        sys.exit(1)
