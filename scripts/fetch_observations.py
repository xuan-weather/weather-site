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


def normalize_payload(payload, dataset_id):
    """Normalize CWA File API and legacy REST API responses to records.Station."""
    if not isinstance(payload, dict):
        raise ValueError(f"{dataset_id} 回傳格式錯誤")

    records = payload.get("records")
    if not isinstance(records, dict):
        records = payload.get("result", {}).get("records")

    # CWA File Download API wraps the dataset under cwaopendata.dataset.
    if not isinstance(records, dict):
        envelope = payload.get("cwaopendata")
        dataset = envelope.get("dataset") if isinstance(envelope, dict) else None
        if isinstance(dataset, dict):
            if isinstance(dataset.get("records"), dict):
                records = dataset["records"]
            elif isinstance(dataset.get("Station"), list):
                records = dataset
            elif isinstance(dataset.get("station"), list):
                records = {"Station": dataset["station"]}
            elif isinstance(dataset.get("location"), list):
                # Some CWA products use lower-case location arrays; do not silently
                # reinterpret unknown shapes as station observations.
                records = dataset

    if isinstance(records, dict):
        payload["records"] = records
    stations = records.get("Station") if isinstance(records, dict) else None
    if not isinstance(stations, list) or not stations:
        keys = list(payload.keys())
        nested = list(records.keys()) if isinstance(records, dict) else []
        raise ValueError(
            f"{dataset_id} 沒有有效 records.Station；"
            f"top-level={keys}, records={nested}"
        )
    return payload, stations


def load_cached_dataset(dataset_id):
    cache_path = Path("data") / f"cwa-{dataset_id}.json"
    if not cache_path.exists():
        raise ValueError(f"{dataset_id} 沒有可用的本機快取")
    cached_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    cached_payload, cached_stations = normalize_payload(cached_payload, dataset_id)
    return cached_payload, cached_stations


def fetch_dataset(dataset_id):
    # Use the official File Download API. Its daily quota is separate from
    # the REST data-extraction API, which has reached the account's 2 GB limit.
    base_url = (
        "https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/"
        + dataset_id
    )
    params = urllib.parse.urlencode({
        "Authorization": API_KEY,
        "format": "JSON",
    })
    request_headers = {"User-Agent": "Xuan-Weather/1.2", "Accept": "application/json"}
    etag_path = Path("data/cwa-etags") / f"{dataset_id}.etag"
    if etag_path.exists():
        etag = etag_path.read_text(encoding="utf-8").strip()
        if etag:
            request_headers["If-None-Match"] = etag

    request = urllib.request.Request(
        f"{base_url}?{params}",
        headers=request_headers,
    )

    max_attempts = 2
    timeout_seconds = 25
    for attempt in range(1, max_attempts + 1):
        try:
            print(
                f"{dataset_id} 檔案下載 API 請求中（第 {attempt}/{max_attempts} 次，"
                f"逾時上限 {timeout_seconds} 秒；使用 ETag 快取）",
                flush=True,
            )
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
                payload = json.loads(raw.decode("utf-8"))
                payload, stations = normalize_payload(payload, dataset_id)
                response_etag = response.headers.get("ETag")
                print(
                    f"{dataset_id} 檔案下載成功：HTTP {response.status}，"
                    f"{len(raw)} bytes，{len(stations)} 站",
                    flush=True,
                )
                return payload, stations, "fresh", response_etag

        except urllib.error.HTTPError as error:
            if error.code == 304:
                try:
                    cached_payload, cached_stations = load_cached_dataset(dataset_id)
                    print(
                        f"{dataset_id} HTTP 304：官方資料未變更，"
                        f"沿用已驗證快取（{len(cached_stations)} 站）",
                        flush=True,
                    )
                    return None, cached_stations, "not_modified", None
                except (OSError, json.JSONDecodeError, ValueError) as cache_error:
                    print(
                        f"{dataset_id} HTTP 304 但本機快取無效：{cache_error}",
                        flush=True,
                    )
                    break

            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt == max_attempts:
                print(
                    f"{dataset_id} 檔案下載 API HTTP {error.code}，"
                    "本次無法確認最新資料",
                    flush=True,
                )
                break
            print(f"{dataset_id} HTTP {error.code}，等待後重試", flush=True)

        except (
            urllib.error.URLError, TimeoutError, socket.timeout,
            ConnectionError, json.JSONDecodeError, ValueError,
        ) as error:
            if attempt == max_attempts:
                print(
                    f"{dataset_id} 檔案下載 API 已達重試上限：{error}",
                    flush=True,
                )
                break
            print(
                f"{dataset_id} 暫時性連線／讀取錯誤：{error}",
                flush=True,
            )

        delay = 4 * attempt
        print(f"{dataset_id} 等待 {delay} 秒後重試", flush=True)
        time.sleep(delay)

    # Keep old files intact, but report this as stale rather than a successful update.
    try:
        cached_payload, cached_stations = load_cached_dataset(dataset_id)
        print(
            f"錯誤：{dataset_id} 本次未取得新資料，僅找到舊快取 "
            f"({len(cached_stations)} 站)；不會將此輪標記為更新成功。",
            flush=True,
        )
        return None, cached_stations, "stale_cache", None
    except (OSError, json.JSONDecodeError, ValueError) as error:
        print(f"錯誤：{dataset_id} 沒有有效快取：{error}", flush=True)
        return None, [], "unavailable", None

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
    dataset_statuses = {}
    dataset_etags = {}

    print("開始平行取得三個 CWA 觀測資料集（各來源獨立重試與快取備援）", flush=True)
    with ThreadPoolExecutor(max_workers=len(DATASETS)) as executor:
        futures = {executor.submit(fetch_dataset, dataset_id): dataset_id
                   for dataset_id in DATASETS}
        for future in as_completed(futures):
            dataset_id = futures[future]
            try:
                payload, stations, status, response_etag = future.result()
            except Exception as error:
                print(f"警告：{dataset_id} 抓取程序異常，將檢查快取：{error}", flush=True)
                payload, stations, status, response_etag = None, [], "unavailable", None
            if payload is not None:
                fetched_payloads[dataset_id] = payload
            if response_etag:
                dataset_etags[dataset_id] = response_etag
            dataset_statuses[dataset_id] = status
            dataset_results[dataset_id] = stations
            status_label = {
                "fresh": "檔案下載 API 最新資料",
                "not_modified": "HTTP 304 官方資料未變更",
                "stale_cache": "舊快取（不可視為更新成功）",
                "unavailable": "無可用資料",
            }.get(status, status)
            print(
                f"{dataset_id} {status}：{len(stations)} 站；"
                f"最新觀測時間：{latest_obs_time(stations)}",
                flush=True,
            )

    # 每個來源都必須有最新 API 或有效快取；缺少任一來源就不發布
    # 部分合併結果，以免資料欄位看似成功更新、實際卻不完整。
    # Only fresh HTTP 200 or verified HTTP 304 counts as a healthy source.
    # A stale fallback cache must fail the run, not create a misleading green check.
    unhealthy = [dataset_id for dataset_id in DATASETS
                 if dataset_statuses.get(dataset_id) not in ("fresh", "not_modified")]
    if unhealthy:
        raise ValueError(
            "以下資料集未能確認官方最新狀態；已保留原始資料，不發布假更新："
            + ", ".join(unhealthy)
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

    # Save validators only after every source passed, so a failed partial run
    # cannot advance an ETag while leaving its corresponding data file stale.
    etag_dir = Path("data/cwa-etags")
    etag_dir.mkdir(parents=True, exist_ok=True)
    for dataset_id, etag in dataset_etags.items():
        (etag_dir / f"{dataset_id}.etag").write_text(etag, encoding="utf-8")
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
