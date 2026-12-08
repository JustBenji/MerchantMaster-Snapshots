"""GitHub Release incremental package sync (publisher & consumer) for Snapshot Builder V2."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
import urllib.error
import urllib.parse
import urllib.request

from .config import (
    DEFAULT_GITHUB_REPO,
    DEFAULT_GITHUB_TAG,
    MAX_EXPORT_BYTES,
    RETENTION_DAYS,
    default_data_dir,
    format_bytes_decimal,
    validate_github_repo,
    validate_github_tag,
)
from .db import SnapshotDB
from .lua_exporter import (
    ensure_companion_addon_files,
    export_snapshot_lua,
    is_snapshot_lua_populated,
)

MANIFEST_SCHEMA_VERSION = 2
MANIFEST_FILENAME = "manifest.json"
META_LATEST_FILENAME = "mm-meta-latest.json.gz"
LATEST_LUA_FILENAME = "SnapshotData.lua.gz"

CSV_HEADER: Tuple[str, ...] = (
    "economy_key",
    "item_id",
    "ts",
    "dow",
    "hour",
    "source",
    "min_buyout",
    "market_value",
    "historical",
    "recent_value",
    "qty",
    "num_auctions",
)

_ASSET_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DAY_FILE_RE = re.compile(r"^mm-day-(\d{4}-\d{2}-\d{2})\.csv\.gz$")
_HOUR_FILE_RE = re.compile(r"^mm-hour-(\d{4}-\d{2}-\d{2})-(\d{2})\.csv\.gz$")
_USER_AGENT = "MerchantMaster-SnapshotBuilder/2.0"
_HTTP_TIMEOUT_S = 60.0
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
_SSL_CONTEXT_CACHE: Optional[ssl.SSLContext] = None


def _get_ssl_context() -> ssl.SSLContext:
    """Return a cached SSLContext using certifi roots when bundled, falling back to system CAs."""
    global _SSL_CONTEXT_CACHE
    if _SSL_CONTEXT_CACHE is not None:
        return _SSL_CONTEXT_CACHE
    try:
        import certifi  # type: ignore[import-untyped]

        ca_file = Path(certifi.where())
        if ca_file.is_file():
            _SSL_CONTEXT_CACHE = ssl.create_default_context(cafile=str(ca_file))
            return _SSL_CONTEXT_CACHE
    except Exception:
        pass
    _SSL_CONTEXT_CACHE = ssl.create_default_context()
    return _SSL_CONTEXT_CACHE


def validate_asset_filename(filename: str) -> str:
    """Ensure a GitHub Release asset filename is a safe basename with no traversal."""
    raw = str(filename or "").strip()
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or ".." in raw
        or raw in (".", "..")
        or Path(raw).name != raw
        or not _ASSET_FILENAME_RE.match(raw)
    ):
        raise ValueError(f"Invalid asset filename: {filename!r}")
    return raw


def validate_sha256(digest: str) -> str:
    """Validate and normalize a 64-char lowercase hex SHA256 digest."""
    clean = str(digest or "").strip().lower()
    if not _SHA256_RE.match(clean):
        raise ValueError(f"Invalid SHA256 digest: {digest!r}")
    return clean


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _gzip_deterministic(raw: bytes) -> bytes:
    """Compress bytes deterministically with mtime=0 so identical inputs share identical SHA256."""
    return gzip.compress(raw, compresslevel=6, mtime=0)


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_if_changed(target_path: Path, data: bytes) -> Tuple[str, int]:
    """Write data atomically only if target_path does not already hold exact matching bytes."""
    digest = _sha256_bytes(data)
    size = len(data)
    if target_path.is_file():
        try:
            existing = target_path.read_bytes()
            if len(existing) == size and _sha256_bytes(existing) == digest:
                return digest, size
        except OSError:
            pass
    _atomic_write_bytes(target_path, data)
    return digest, size


def _encode_rows_csv_gz(rows: Sequence[Tuple[Any, ...]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for row in rows:
        writer.writerow(row[:12])
    return _gzip_deterministic(buf.getvalue().encode("utf-8"))


def _decode_rows_csv_gz(gz_bytes: bytes, filename: str = "") -> List[Tuple[Any, ...]]:
    try:
        raw_text = gzip.decompress(gz_bytes).decode("utf-8")
    except Exception as exc:
        raise ValueError(f"Failed to decompress CSV package {filename!r}: {exc}") from exc

    reader = csv.reader(io.StringIO(raw_text))
    header = next(reader, None)
    if header is None:
        return []
    if tuple(h.strip() for h in header) != CSV_HEADER:
        raise ValueError(
            f"Unexpected CSV header in {filename!r}: {header!r}"
        )

    rows: List[Tuple[Any, ...]] = []
    for line_no, cols in enumerate(reader, start=2):
        if not cols:
            continue
        if len(cols) < 12:
            raise ValueError(
                f"Malformed CSV row {line_no} in {filename!r}: expected 12 columns, got {len(cols)}"
            )
        rows.append(
            (
                cols[0],
                int(cols[1]),
                int(cols[2]),
                int(cols[3]),
                int(cols[4]),
                cols[5],
                int(cols[6]),
                int(cols[7]),
                int(cols[8]),
                int(cols[9]),
                int(cols[10]),
                int(cols[11]),
            )
        )
    return rows


def _parse_utc_day(day_str: str) -> datetime:
    return datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _http_get_conditional(
    url: str,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
    timeout: float = _HTTP_TIMEOUT_S,
    retries: int = 3,
) -> Tuple[Optional[bytes], Optional[str], Optional[str], bool]:
    """Fetch URL with conditional headers and bounded retries; returns (body, last_modified, etag, not_modified)."""
    hdrs = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/octet-stream, application/json, */*",
    }
    if etag:
        hdrs["If-None-Match"] = str(etag)
    if last_modified:
        hdrs["If-Modified-Since"] = str(last_modified)
    attempts = max(1, int(retries))
    ssl_ctx = _get_ssl_context()
    last_exc: Optional[BaseException] = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, method="GET", headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                body = resp.read()
                resp_lm = resp.headers.get("Last-Modified")
                resp_etag = resp.headers.get("ETag")
                return body, resp_lm, resp_etag, False
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return None, last_modified, etag, True
            last_exc = exc
            if exc.code not in _RETRYABLE_HTTP_CODES or attempt >= attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead) as exc:
            last_exc = exc
            if attempt >= attempts - 1:
                raise
        time.sleep(min(2.0, float(attempt + 1)))
    assert last_exc is not None
    raise last_exc


def _http_get_bytes(url: str, timeout: float = _HTTP_TIMEOUT_S) -> bytes:
    body, _, _, _ = _http_get_conditional(url, timeout=timeout)
    return body if body is not None else b""


def _companion_addon_present(out_dir: Optional[Path | str]) -> bool:
    """Return True only when all 3 companion addon files exist on disk."""
    if out_dir is None:
        return False
    p = Path(out_dir)
    return (
        (p / "SnapshotData.lua").is_file()
        and (p / "MerchantMaster_Snapshots.lua").is_file()
        and (p / "MerchantMaster_Snapshots.toc").is_file()
    )


def _sanitize_token(text: str, token: Optional[str]) -> str:
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


_SYSTEM_LINE_RE = re.compile(
    rb'^select\(2,\s*\.\.\.\)\.LoadSnapshots\("SYSTEM",\s*"_global",\s*\[\[return\s+\{[^\r\n]*\}\s*\]\]\)(?=\r?\n|$)',
    re.MULTILINE,
)


def _rewrite_lua_system_line(
    raw_lua: bytes,
    *,
    out_dir: str = "",
    source_mode: str = "github",
    interval_min: int = 15,
    total_runs: int = 1,
) -> bytes:
    """Rewrite the SYSTEM metadata line so paths/counts match the target environment."""
    m = _SYSTEM_LINE_RE.search(raw_lua)
    if not m:
        return raw_lua
    old_line = m.group(0)

    def _extract_int(key: bytes, default: int) -> int:
        km = re.search(key + rb"=(\d+)", old_line)
        return int(km.group(1)) if km else default

    exported_at = _extract_int(rb"\bexportedAt", int(time.time()))
    retention_days = _extract_int(rb"\bretentionDays", RETENTION_DAYS)
    cap_bytes = _extract_int(rb"\bexportCapBytes", MAX_EXPORT_BYTES)
    trunc_m = re.search(rb"\btruncated=(true|false)", old_line)
    truncated_str = trunc_m.group(1).decode("ascii") if trunc_m else "false"
    esc_out = str(out_dir or "").replace("\\", "\\\\").replace('"', '\\"')
    src_str = str(source_mode or "github").replace("\\", "\\\\").replace('"', '\\"')

    def _format_line(export_bytes: int) -> bytes:
        line_str = (
            'select(2, ...).LoadSnapshots("SYSTEM", "_global", [[return {'
            f"v=1,exportedAt={exported_at},exportBytes={export_bytes},"
            f"exportCapBytes={cap_bytes},truncated={truncated_str},"
            f'retentionDays={retention_days},dbPath="",outDir="{esc_out}",'
            "dbBytes=0,walBytes=0,shmBytes=0,pageSize=0,pageCount=0,"
            'freelist=0,journalMode="none",localDataDirBytes=0,logBytes=0,'
            "logPolls=0,log304=0,logExports=0,logErrors=0,"
            'taskInstalled=false,taskEnabled=false,taskStatus="desktop_app",'
            'taskRepeat="",taskNextRun="",region="eu",credsSet=false,'
            f'houseMap="",sourceMode="{src_str}",'
            f"intervalMin={int(interval_min)},totalRuns={int(total_runs)},"
            'blizzRuns=0,errRuns=0,lastError="",lastErrorAt=0,tables={}}]])'
        )
        return line_str.encode("ascii")

    guess_len = len(raw_lua)
    for _ in range(3):
        candidate = _format_line(guess_len)
        new_total = len(raw_lua) - len(old_line) + len(candidate)
        if new_total == guess_len:
            break
        guess_len = new_total
    new_line = _format_line(guess_len)
    return raw_lua[: m.start()] + new_line + raw_lua[m.end() :]


_PUBLIC_LUA_SYSTEM_OVERRIDES: Dict[str, Any] = {
    "skip_task_status": True,
    "dbPath": "",
    "outDir": "",
    "dbBytes": 0,
    "walBytes": 0,
    "shmBytes": 0,
    "pageSize": 0,
    "pageCount": 0,
    "freelist": 0,
    "journalMode": "none",
    "localDataDirBytes": 0,
    "logBytes": 0,
    "logPolls": 0,
    "log304": 0,
    "logExports": 0,
    "logErrors": 0,
    "taskInstalled": False,
    "taskEnabled": False,
    "taskStatus": "desktop_app",
    "taskRepeat": "",
    "taskNextRun": "",
    "region": "eu",
    "credsSet": False,
    "houseMap": "",
    "sourceMode": "github",
    "intervalMin": 15,
    "totalRuns": 1,
    "blizzRuns": 0,
    "errRuns": 0,
    "lastError": "",
    "lastErrorAt": 0,
    "tables": [],
}


def _load_sync_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _save_sync_state(state_path: Path, state: Dict[str, Any]) -> None:
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(state_path, payload)


def build_release_bundle(
    db: SnapshotDB,
    stage_dir: Path | str,
    now_ts: Optional[int] = None,
    retention_days: int = RETENTION_DAYS,
    lua_path: Optional[Path | str] = None,
    export_lua: bool = False,
    catalog_path: Optional[Path | str] = None,
    max_export_bytes: int = MAX_EXPORT_BYTES,
) -> Dict[str, Any]:
    """Build deterministic rolling daily/hourly .csv.gz + meta + manifest.json bundle."""
    stage = Path(stage_dir)
    stage.mkdir(parents=True, exist_ok=True)

    ref_ts = int(now_ts) if now_ts is not None else int(time.time())
    ret_days = max(1, int(retention_days))

    today_dt = datetime.fromtimestamp(ref_ts, tz=timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    today_utc = today_dt.strftime("%Y-%m-%d")
    today_start_ts = int(today_dt.timestamp())

    days_manifest: List[Dict[str, Any]] = []
    today_hours_manifest: List[Dict[str, Any]] = []
    active_files: Set[str] = {MANIFEST_FILENAME, META_LATEST_FILENAME}
    total_asset_bytes = 0

    # Completed UTC days in rolling retention_days window (oldest to newest, strictly < today_utc)
    for offset in range(ret_days, 0, -1):
        day_dt = today_dt - timedelta(days=offset)
        day_utc = day_dt.strftime("%Y-%m-%d")
        day_start = int(day_dt.timestamp())
        day_end = day_start + 86400
        rows = db.export_snapshot_rows_for_range(day_start, day_end)
        if not rows:
            continue
        fname = f"mm-day-{day_utc}.csv.gz"
        gz_bytes = _encode_rows_csv_gz(rows)
        sha, size = _write_if_changed(stage / fname, gz_bytes)
        active_files.add(fname)
        total_asset_bytes += size
        days_manifest.append(
            {
                "package_key": f"day:{day_utc}",
                "day_utc": day_utc,
                "filename": fname,
                "sha256": sha,
                "bytes": size,
                "rows": len(rows),
            }
        )

    # Today's UTC hours (day == today_utc), grouped by UTC hour HH (00..23)
    today_rows = db.export_snapshot_rows_for_range(today_start_ts, today_start_ts + 86400)
    by_hour: Dict[str, List[Tuple[Any, ...]]] = {}
    for row in today_rows:
        hh = datetime.fromtimestamp(int(row[2]), tz=timezone.utc).strftime("%H")
        by_hour.setdefault(hh, []).append(row)

    for hh in sorted(by_hour.keys()):
        hour_rows = by_hour[hh]
        if not hour_rows:
            continue
        fname = f"mm-hour-{today_utc}-{hh}.csv.gz"
        gz_bytes = _encode_rows_csv_gz(hour_rows)
        sha, size = _write_if_changed(stage / fname, gz_bytes)
        active_files.add(fname)
        total_asset_bytes += size
        today_hours_manifest.append(
            {
                "package_key": f"hour:{today_utc}:{hh}",
                "day_utc": today_utc,
                "hour_utc": hh,
                "filename": fname,
                "sha256": sha,
                "bytes": size,
                "rows": len(hour_rows),
            }
        )

    # Latest metadata package (item_depth + item_velocity + velocity_windows), always written
    meta_payload = db.export_latest_meta_payload()
    meta_json_bytes = json.dumps(
        meta_payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    meta_gz_bytes = _gzip_deterministic(meta_json_bytes)
    meta_sha, meta_size = _write_if_changed(stage / META_LATEST_FILENAME, meta_gz_bytes)
    total_asset_bytes += meta_size
    meta_entry: Dict[str, Any] = {
        "package_key": "meta:latest",
        "day_utc": today_utc,
        "filename": META_LATEST_FILENAME,
        "sha256": meta_sha,
        "bytes": meta_size,
        "item_depth_count": len(meta_payload.get("item_depth") or []),
        "item_velocity_count": len(meta_payload.get("item_velocity") or []),
        "velocity_windows_count": len(meta_payload.get("velocity_windows") or []),
    }

    # Optional pre-built SnapshotData.lua.gz
    latest_lua_entry: Optional[Dict[str, Any]] = None
    raw_lua_bytes: Optional[bytes] = None
    if lua_path is not None:
        lp = Path(lua_path)
        if lp.is_file():
            raw_lua_bytes = lp.read_bytes()
    elif export_lua and db.get_economies():
        lua_ref_ts = db.get_latest_snapshot_ts() or ref_ts
        with tempfile.TemporaryDirectory(prefix="mm_lua_stage_") as lua_tmp:
            export_snapshot_lua(
                db=db,
                out_dir=lua_tmp,
                catalog_path=catalog_path,
                retention_days=ret_days,
                max_export_bytes=int(max_export_bytes),
                now_ts=lua_ref_ts,
                system_overrides=_PUBLIC_LUA_SYSTEM_OVERRIDES,
                strict_catalog=False,
            )
            raw_lua_bytes = (Path(lua_tmp) / "SnapshotData.lua").read_bytes()

    if raw_lua_bytes is not None:
        raw_lua = _rewrite_lua_system_line(
            raw_lua_bytes,
            out_dir="",
            source_mode="github",
            interval_min=15,
            total_runs=1,
        )
        lua_gz = _gzip_deterministic(raw_lua)
        lua_sha, lua_size = _write_if_changed(stage / LATEST_LUA_FILENAME, lua_gz)
        active_files.add(LATEST_LUA_FILENAME)
        total_asset_bytes += lua_size
        latest_lua_entry = {
            "filename": LATEST_LUA_FILENAME,
            "sha256": lua_sha,
            "bytes": lua_size,
            "raw_bytes": len(raw_lua),
        }

    # Delete stale day/hour packages (outside window or compacted prior-day hourly files)
    deleted_files: List[str] = []
    for entry in sorted(stage.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        name = entry.name
        if name in active_files:
            continue
        if (
            _DAY_FILE_RE.match(name)
            or _HOUR_FILE_RE.match(name)
            or name == LATEST_LUA_FILENAME
        ):
            try:
                entry.unlink()
                deleted_files.append(name)
            except OSError:
                pass

    manifest: Dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "retention_days": ret_days,
        "generated_at": ref_ts,
        "today_utc": today_utc,
        "days": days_manifest,
        "today_hours": today_hours_manifest,
        "meta_latest": meta_entry,
        "latest_lua": latest_lua_entry,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    manifest_path = stage / MANIFEST_FILENAME
    _write_if_changed(manifest_path, manifest_bytes)
    total_bytes = total_asset_bytes + len(manifest_bytes)

    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "stage_dir": str(stage),
        "files": sorted(active_files),
        "deleted_files": deleted_files,
        "total_bytes": total_bytes,
        "total_bytes_human": format_bytes_decimal(total_bytes),
    }


def plan_github_pull(
    db: SnapshotDB,
    manifest: Dict[str, Any],
    retention_days: int = RETENTION_DAYS,
    force: bool = False,
) -> Dict[str, Any]:
    """Compute exact missing/changed daily, hourly, and meta packages against local DB."""
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if (
        "manifest" in manifest
        and isinstance(manifest["manifest"], dict)
        and "days" not in manifest
    ):
        manifest = manifest["manifest"]

    ret_days = max(1, int(retention_days))
    today_utc_raw = str(manifest.get("today_utc") or "").strip()
    cutoff_day_utc: Optional[str] = None
    if today_utc_raw:
        try:
            cutoff_day_utc = (
                _parse_utc_day(today_utc_raw) - timedelta(days=ret_days)
            ).strftime("%Y-%m-%d")
        except ValueError:
            cutoff_day_utc = None

    synced_map = {} if force else db.get_synced_github_packages()
    missing_days: List[Dict[str, Any]] = []
    missing_hours: List[Dict[str, Any]] = []
    total_bytes = 0
    already_synced_count = 0

    for entry in manifest.get("days") or []:
        if not isinstance(entry, dict):
            continue
        day_utc = str(entry.get("day_utc") or "").strip()
        if cutoff_day_utc and day_utc and day_utc < cutoff_day_utc:
            continue
        pkg_key = str(entry.get("package_key") or f"day:{day_utc}")
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        synced = synced_map.get(pkg_key)
        if (
            synced is not None
            and expected_sha
            and str(synced.get("sha256") or "").strip().lower() == expected_sha
        ):
            already_synced_count += 1
        else:
            missing_days.append(dict(entry))
            total_bytes += max(0, int(entry.get("bytes") or 0))

    for entry in manifest.get("today_hours") or []:
        if not isinstance(entry, dict):
            continue
        day_utc = str(entry.get("day_utc") or today_utc_raw).strip()
        hour_utc = str(entry.get("hour_utc") or "").strip().zfill(2)
        pkg_key = str(entry.get("package_key") or f"hour:{day_utc}:{hour_utc}")
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        synced = synced_map.get(pkg_key)
        if (
            synced is not None
            and expected_sha
            and str(synced.get("sha256") or "").strip().lower() == expected_sha
        ):
            already_synced_count += 1
        else:
            missing_hours.append(dict(entry))
            total_bytes += max(0, int(entry.get("bytes") or 0))

    meta_entry = manifest.get("meta_latest")
    need_meta = False
    if isinstance(meta_entry, dict) and meta_entry.get("filename") and meta_entry.get("sha256"):
        pkg_key = str(meta_entry.get("package_key") or "meta:latest")
        expected_sha = str(meta_entry.get("sha256") or "").strip().lower()
        synced = synced_map.get(pkg_key)
        if (
            synced is not None
            and expected_sha
            and str(synced.get("sha256") or "").strip().lower() == expected_sha
        ):
            already_synced_count += 1
        else:
            need_meta = True
            total_bytes += max(0, int(meta_entry.get("bytes") or 0))

    total_human = format_bytes_decimal(total_bytes)
    if not missing_days and not missing_hours and not need_meta:
        summary_text = (
            f"Up to date ({already_synced_count} package(s) already synced, "
            f"{format_bytes_decimal(0)} to download)."
        )
    else:
        parts: List[str] = []
        if missing_days:
            parts.append(f"{len(missing_days)} day(s)")
        if missing_hours:
            parts.append(f"{len(missing_hours)} hour(s)")
        if need_meta:
            parts.append("latest meta")
        summary_text = (
            f"Need {', '.join(parts)} ({total_human}); "
            f"{already_synced_count} already synced."
        )

    return {
        "missing_days": missing_days,
        "missing_hours": missing_hours,
        "need_meta": need_meta,
        "meta_latest": dict(meta_entry) if (need_meta and isinstance(meta_entry, dict)) else None,
        "total_bytes": total_bytes,
        "total_bytes_human": total_human,
        "already_synced_count": already_synced_count,
        "up_to_date": not (missing_days or missing_hours or need_meta),
        "summary_text": summary_text,
    }


def pull_from_github(
    db: SnapshotDB,
    repo: str = DEFAULT_GITHUB_REPO,
    tag: str = DEFAULT_GITHUB_TAG,
    local_dir: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    catalog_path: Optional[Path | str] = None,
    check_only: bool = False,
    force: bool = False,
    retention_days: int = RETENTION_DAYS,
    max_export_bytes: int = MAX_EXPORT_BYTES,
    fetcher: Optional[Callable[[str], bytes]] = None,
    strict_catalog: bool = False,
) -> Dict[str, Any]:
    """Pull missing/changed snapshot packages from GitHub Releases (or local_dir) into SQLite."""
    started_at = int(time.time())
    clean_repo = validate_github_repo(repo)
    clean_tag = validate_github_tag(tag)
    ret_days = max(1, int(retention_days))

    local_root = Path(local_dir).resolve() if local_dir is not None else None
    manifest_url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{MANIFEST_FILENAME}"
    cond_lm: Optional[str] = None
    cond_etag: Optional[str] = None

    def _fetch_asset(filename: str) -> bytes:
        fname = validate_asset_filename(filename)
        if local_root is not None:
            candidate = (local_root / fname).resolve()
            if candidate.parent != local_root:
                raise ValueError(f"Path traversal blocked for asset {filename!r}")
            if not candidate.is_file():
                raise FileNotFoundError(f"Local release asset not found: {candidate}")
            return candidate.read_bytes()
        url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{fname}"
        if fetcher is not None:
            return fetcher(url)
        return _http_get_bytes(url)

    synced_before = db.get_synced_github_packages()
    use_conditional = (local_root is None and fetcher is None and not force and bool(synced_before))
    if use_conditional:
        cached_http = db.get_http_cache(manifest_url)
        cached_etag = (cached_http or {}).get("etag")
        cached_lm = (cached_http or {}).get("last_modified")
        manifest_raw, cond_lm, cond_etag, not_modified = _http_get_conditional(
            manifest_url,
            etag=cached_etag,
            last_modified=cached_lm,
        )
        if not_modified:
            addon_ready = True if (check_only or out_dir is None) else _companion_addon_present(out_dir)
            if addon_ready:
                already_cnt = len(synced_before)
                zero_human = format_bytes_decimal(0)
                return {
                    "ok": True,
                    "not_modified": True,
                    "check_only": check_only,
                    "repo": clean_repo,
                    "tag": clean_tag,
                    "plan": {
                        "missing_days": [],
                        "missing_hours": [],
                        "need_meta": False,
                        "meta_latest": None,
                        "total_bytes": 0,
                        "total_bytes_human": zero_human,
                        "already_synced_count": already_cnt,
                        "up_to_date": True,
                        "summary_text": (
                            f"Up to date ({already_cnt} package(s) already synced, "
                            f"{zero_human} to download)."
                        ),
                    },
                    "packages_downloaded": 0,
                    "rows_ingested": 0,
                    "bytes_downloaded": 0,
                    "bytes_human": zero_human,
                    "pruned_rows": 0,
                    "pruned_packages": 0,
                    "affected_economies": [],
                    "export_bytes": 0,
                    "export_bytes_human": zero_human,
                    "export_skipped": True,
                    "export_path": str(Path(out_dir) / "SnapshotData.lua") if out_dir is not None else None,
                }
            # Companion folder missing on disk: fetch manifest unconditionally to self-heal export.
            manifest_raw, cond_lm, cond_etag, _ = _http_get_conditional(manifest_url)
    elif local_root is None and fetcher is None:
        manifest_raw, cond_lm, cond_etag, _ = _http_get_conditional(manifest_url)
    else:
        manifest_raw = _fetch_asset(MANIFEST_FILENAME)

    assert manifest_raw is not None
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must be a JSON object")

    plan = plan_github_pull(db, manifest, retention_days=ret_days, force=force)

    if check_only:
        return {
            "ok": True,
            "not_modified": False,
            "check_only": True,
            "repo": clean_repo,
            "tag": clean_tag,
            "plan": plan,
            "packages_downloaded": 0,
            "rows_ingested": 0,
            "bytes_downloaded": 0,
            "bytes_human": format_bytes_decimal(0),
            "pruned_rows": 0,
            "pruned_packages": 0,
            "affected_economies": [],
            "export_bytes": 0,
            "export_bytes_human": format_bytes_decimal(0),
            "export_skipped": True,
            "export_path": None,
        }

    # Download, verify SHA256 strictly, and parse all needed packages BEFORE mutating DB
    parsed_csv_packages: List[Tuple[str, str, str, str, str, int, List[Tuple[Any, ...]]]] = []
    bytes_downloaded = 0
    packages_downloaded = 0

    for entry in plan["missing_days"]:
        fname = validate_asset_filename(str(entry.get("filename") or ""))
        expected_sha = validate_sha256(str(entry.get("sha256") or ""))
        raw = _fetch_asset(fname)
        actual_sha = _sha256_bytes(raw)
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA256 mismatch for {fname}: expected {expected_sha}, got {actual_sha}"
            )
        rows = _decode_rows_csv_gz(raw, filename=fname)
        day_utc = str(entry.get("day_utc") or "").strip()
        pkg_key = str(entry.get("package_key") or f"day:{day_utc}")
        parsed_csv_packages.append((pkg_key, "day", day_utc, "", actual_sha, len(raw), rows))
        bytes_downloaded += len(raw)
        packages_downloaded += 1

    for entry in plan["missing_hours"]:
        fname = validate_asset_filename(str(entry.get("filename") or ""))
        expected_sha = validate_sha256(str(entry.get("sha256") or ""))
        raw = _fetch_asset(fname)
        actual_sha = _sha256_bytes(raw)
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA256 mismatch for {fname}: expected {expected_sha}, got {actual_sha}"
            )
        rows = _decode_rows_csv_gz(raw, filename=fname)
        day_utc = str(entry.get("day_utc") or manifest.get("today_utc") or "").strip()
        hour_utc = str(entry.get("hour_utc") or "").strip().zfill(2)
        pkg_key = str(entry.get("package_key") or f"hour:{day_utc}:{hour_utc}")
        parsed_csv_packages.append(
            (pkg_key, "hour", day_utc, hour_utc, actual_sha, len(raw), rows)
        )
        bytes_downloaded += len(raw)
        packages_downloaded += 1

    parsed_meta: Optional[Tuple[str, str, str, int, Dict[str, Any]]] = None
    if plan["need_meta"] and isinstance(plan.get("meta_latest"), dict):
        meta_entry = plan["meta_latest"]
        fname = validate_asset_filename(str(meta_entry.get("filename") or META_LATEST_FILENAME))
        expected_sha = validate_sha256(str(meta_entry.get("sha256") or ""))
        raw = _fetch_asset(fname)
        actual_sha = _sha256_bytes(raw)
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA256 mismatch for {fname}: expected {expected_sha}, got {actual_sha}"
            )
        try:
            meta_payload = json.loads(gzip.decompress(raw).decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Invalid meta package {fname!r}: {exc}") from exc
        if not isinstance(meta_payload, dict):
            raise ValueError(f"Meta package {fname!r} must contain a JSON object")
        pkg_key = str(meta_entry.get("package_key") or "meta:latest")
        day_utc = str(meta_entry.get("day_utc") or manifest.get("today_utc") or "").strip()
        parsed_meta = (pkg_key, day_utc, actual_sha, len(raw), meta_payload)
        bytes_downloaded += len(raw)
        packages_downloaded += 1

    now_real = int(time.time())
    ref_ts = int(manifest.get("generated_at") or now_real)
    today_utc = str(
        manifest.get("today_utc")
        or datetime.fromtimestamp(ref_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    )
    cutoff_ts = ref_ts - ret_days * 86400
    cutoff_day_utc = (_parse_utc_day(today_utc) - timedelta(days=ret_days)).strftime(
        "%Y-%m-%d"
    )

    rows_ingested = 0
    affected_economies: Set[str] = set()

    if parsed_csv_packages or parsed_meta is not None:
        with db.conn:
            for pkg_key, kind, day_utc, hour_utc, sha, byte_size, rows in parsed_csv_packages:
                cnt, econs = db.ingest_snapshot_rows_bulk(rows)
                rows_ingested += cnt
                affected_economies.update(econs)
                db._record_synced_github_package_locked(
                    package_key=pkg_key,
                    kind=kind,
                    day_utc=day_utc,
                    hour_utc=hour_utc,
                    sha256=sha,
                    rows_count=cnt,
                    byte_size=byte_size,
                    synced_at=now_real,
                )

            if parsed_meta is not None:
                pkg_key, day_utc, sha, byte_size, meta_payload = parsed_meta
                db.ingest_latest_meta_payload(meta_payload)
                for lecon in meta_payload.get("latest_only_economies") or []:
                    s_econ = str(lecon or "").strip()
                    if s_econ:
                        affected_economies.add(s_econ)
                meta_count = (
                    len(meta_payload.get("item_depth") or [])
                    + len(meta_payload.get("item_velocity") or [])
                    + len(meta_payload.get("velocity_windows") or [])
                    + len(meta_payload.get("latest_only") or [])
                )
                db._record_synced_github_package_locked(
                    package_key=pkg_key,
                    kind="meta",
                    day_utc=day_utc,
                    hour_utc="",
                    sha256=sha,
                    rows_count=meta_count,
                    byte_size=byte_size,
                    synced_at=now_real,
                )

    pruned_rows = db.prune(cutoff_ts)
    pruned_packages = db.prune_github_sync_packages(cutoff_day_utc)

    rebuild_econs = {
        e
        for e in db.get_blizzard_snapshot_economies(now_ts=ref_ts, retention_days=ret_days)
        if e in affected_economies or pruned_rows > 0 or packages_downloaded > 0 or force
    }
    if rebuild_econs:
        db.rebuild_derived_tables(
            sorted(rebuild_econs),
            now_ts=ref_ts,
            retention_days=ret_days,
        )

    if packages_downloaded > 0 or force:
        db.record_sync_run(
            started_at=started_at,
            finished_at=int(time.time()),
            source="github",
            economy_key=sorted(affected_economies)[0] if affected_economies else "*",
            snapshot_ts=ref_ts,
            items_ingested=rows_ingested,
            status="ok",
            message=f"repo={clean_repo} tag={clean_tag} pkgs={packages_downloaded}",
        )

    export_bytes = 0
    export_path: Optional[str] = None
    export_skipped = False
    if out_dir is not None:
        needs_export = bool(
            packages_downloaded > 0
            or pruned_rows > 0
            or force
            or not _companion_addon_present(out_dir)
        )
        if needs_export:
            exp = export_snapshot_lua(
                db=db,
                out_dir=Path(out_dir),
                catalog_path=catalog_path,
                retention_days=ret_days,
                max_export_bytes=int(max_export_bytes),
                now_ts=ref_ts,
                system_overrides={"sourceMode": "github"},
                strict_catalog=strict_catalog,
            )
            export_bytes = int(exp.get("bytes", 0) or 0)
            export_path = str(exp.get("path") or "") or None
        else:
            export_skipped = True
            export_path = str(Path(out_dir) / "SnapshotData.lua")

    if local_root is None and fetcher is None and (cond_etag or cond_lm):
        db.set_http_cache(manifest_url, cond_lm, cond_etag)

    return {
        "ok": True,
        "not_modified": False,
        "check_only": False,
        "repo": clean_repo,
        "tag": clean_tag,
        "plan": plan,
        "packages_downloaded": packages_downloaded,
        "rows_ingested": rows_ingested,
        "bytes_downloaded": bytes_downloaded,
        "bytes_human": format_bytes_decimal(bytes_downloaded),
        "pruned_rows": pruned_rows,
        "pruned_packages": pruned_packages,
        "affected_economies": sorted(affected_economies),
        "export_bytes": export_bytes,
        "export_bytes_human": format_bytes_decimal(export_bytes),
        "export_skipped": export_skipped,
        "export_path": export_path,
    }


def pull_prebuilt_lua_from_github(
    out_dir: Path | str,
    state_path: Path | str,
    repo: str = DEFAULT_GITHUB_REPO,
    tag: str = DEFAULT_GITHUB_TAG,
    local_dir: Optional[Path | str] = None,
    force: bool = False,
    interval_minutes: int = 15,
    fetcher: Optional[Callable[[str], bytes]] = None,
) -> Dict[str, Any]:
    """Pull pre-built SnapshotData.lua.gz straight from GitHub with zero local SQLite DB."""
    clean_repo = validate_github_repo(repo)
    clean_tag = validate_github_tag(tag)
    out_path = Path(out_dir)
    st_path = Path(state_path)
    lua_file = out_path / "SnapshotData.lua"
    local_root = Path(local_dir).resolve() if local_dir is not None else None
    manifest_url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{MANIFEST_FILENAME}"

    state = _load_sync_state(st_path)
    populated = is_snapshot_lua_populated(lua_file) and _companion_addon_present(out_path)
    existing_bytes = int(lua_file.stat().st_size) if lua_file.is_file() else 0
    zero_human = format_bytes_decimal(0)

    def _fetch_asset(filename: str) -> bytes:
        fname = validate_asset_filename(filename)
        if local_root is not None:
            candidate = (local_root / fname).resolve()
            if candidate.parent != local_root:
                raise ValueError(f"Path traversal blocked for asset {filename!r}")
            if not candidate.is_file():
                raise FileNotFoundError(f"Local release asset not found: {candidate}")
            return candidate.read_bytes()
        url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{fname}"
        if fetcher is not None:
            return fetcher(url)
        return _http_get_bytes(url)

    cond_lm: Optional[str] = None
    cond_etag: Optional[str] = None
    if local_root is None and fetcher is None and not force and populated:
        cached_etag = state.get("manifest_etag")
        cached_lm = state.get("manifest_last_modified")
        if cached_etag or cached_lm:
            manifest_raw, cond_lm, cond_etag, not_modified = _http_get_conditional(
                manifest_url,
                etag=str(cached_etag) if cached_etag else None,
                last_modified=str(cached_lm) if cached_lm else None,
            )
            if not_modified:
                return {
                    "ok": True,
                    "not_modified": True,
                    "repo": clean_repo,
                    "tag": clean_tag,
                    "bytes_downloaded": 0,
                    "bytes_human": zero_human,
                    "export_bytes": existing_bytes,
                    "export_bytes_human": format_bytes_decimal(existing_bytes),
                    "export_skipped": True,
                    "export_path": str(lua_file),
                    "realm_count": int(state.get("realm_count") or 0),
                    "lua_sha256": str(state.get("lua_sha256") or ""),
                }
        else:
            manifest_raw, cond_lm, cond_etag, _ = _http_get_conditional(manifest_url)
    elif local_root is None and fetcher is None:
        manifest_raw, cond_lm, cond_etag, _ = _http_get_conditional(manifest_url)
    else:
        manifest_raw = _fetch_asset(MANIFEST_FILENAME)

    assert manifest_raw is not None
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid manifest.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json must be a JSON object")

    latest_lua = manifest.get("latest_lua")
    if not isinstance(latest_lua, dict) or not latest_lua.get("filename"):
        raise RuntimeError("GitHub manifest.json is missing latest_lua bundle")

    lua_filename = validate_asset_filename(str(latest_lua.get("filename")))
    expected_sha = validate_sha256(str(latest_lua.get("sha256") or ""))

    if not force and populated and str(state.get("lua_sha256") or "") == expected_sha:
        if cond_etag or cond_lm:
            state["manifest_etag"] = cond_etag
            state["manifest_last_modified"] = cond_lm
            state["checked_at"] = int(time.time())
            _save_sync_state(st_path, state)
        return {
            "ok": True,
            "not_modified": True,
            "repo": clean_repo,
            "tag": clean_tag,
            "bytes_downloaded": 0,
            "bytes_human": zero_human,
            "export_bytes": existing_bytes,
            "export_bytes_human": format_bytes_decimal(existing_bytes),
            "export_skipped": True,
            "export_path": str(lua_file),
            "realm_count": int(state.get("realm_count") or 0),
            "lua_sha256": expected_sha,
        }

    gz_bytes = _fetch_asset(lua_filename)
    actual_sha = _sha256_bytes(gz_bytes)
    if actual_sha != expected_sha:
        raise ValueError(
            f"SHA-256 mismatch for {lua_filename}: expected {expected_sha}, got {actual_sha}"
        )

    raw_lua = gzip.decompress(gz_bytes)
    ensure_companion_addon_files(out_path)
    total_runs = int(state.get("total_runs") or 0) + 1
    final_lua = _rewrite_lua_system_line(
        raw_lua,
        out_dir=str(out_path),
        source_mode="github",
        interval_min=int(interval_minutes),
        total_runs=total_runs,
    )
    _atomic_write_bytes(lua_file, final_lua)

    realm_count = len(re.findall(rb'LoadSnapshots\("META",\s*"[^"]+"', final_lua))
    new_state = {
        "repo": clean_repo,
        "tag": clean_tag,
        "manifest_etag": cond_etag,
        "manifest_last_modified": cond_lm,
        "lua_sha256": expected_sha,
        "gz_bytes": len(gz_bytes),
        "raw_bytes": len(final_lua),
        "realm_count": realm_count,
        "total_runs": total_runs,
        "synced_at": int(time.time()),
    }
    _save_sync_state(st_path, new_state)

    return {
        "ok": True,
        "not_modified": False,
        "repo": clean_repo,
        "tag": clean_tag,
        "bytes_downloaded": len(gz_bytes),
        "bytes_human": format_bytes_decimal(len(gz_bytes)),
        "export_bytes": len(final_lua),
        "export_bytes_human": format_bytes_decimal(len(final_lua)),
        "export_skipped": False,
        "export_path": str(lua_file),
        "realm_count": realm_count,
        "lua_sha256": expected_sha,
    }


class GitHubReleaseClient:
    """Minimal stdlib-only GitHub Releases API client (never logs or stores tokens)."""

    API_BASE = "https://api.github.com"

    def __init__(
        self,
        repo: str,
        tag: str,
        token: str,
        timeout: float = _HTTP_TIMEOUT_S,
    ) -> None:
        self.repo = validate_github_repo(repo)
        self.tag = validate_github_tag(tag)
        self._token = str(token or "").strip()
        if not self._token:
            raise ValueError("GitHub API token is required")
        self.timeout = float(timeout)

    def _headers(self, content_type: Optional[str] = None) -> Dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": _USER_AGENT,
        }
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def _request_json(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any]:
        body: Optional[bytes] = None
        content_type: Optional[str] = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        req = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=self._headers(content_type=content_type),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=_get_ssl_context()) as resp:
                raw = resp.read()
                status = int(resp.status)
                return status, (json.loads(raw.decode("utf-8")) if raw else None)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if exc.code == 404:
                return 404, None
            raise RuntimeError(
                _sanitize_token(
                    f"GitHub API HTTP {exc.code} on {method} {url}: {err_body}",
                    self._token,
                )
            ) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(
                _sanitize_token(
                    f"GitHub API request failed on {method} {url}: {exc.reason}",
                    self._token,
                )
            ) from None

    def ensure_release(self, repo: str, tag: str) -> Dict[str, Any]:
        clean_repo = validate_github_repo(repo)
        clean_tag = validate_github_tag(tag)
        tag_url = f"{self.API_BASE}/repos/{clean_repo}/releases/tags/{urllib.parse.quote(clean_tag, safe='')}"
        status, data = self._request_json("GET", tag_url)
        if status == 200 and isinstance(data, dict):
            return data
        create_url = f"{self.API_BASE}/repos/{clean_repo}/releases"
        status, created = self._request_json(
            "POST",
            create_url,
            payload={
                "tag_name": clean_tag,
                "name": f"MerchantMaster Snapshots ({clean_tag})",
                "body": "Rolling 30-day MerchantMaster Auction House snapshot packages.",
                "draft": False,
                "prerelease": False,
            },
        )
        if status not in (200, 201) or not isinstance(created, dict):
            raise RuntimeError(f"Failed to create GitHub Release {clean_repo}@{clean_tag}")
        return created

    def list_assets(self, release: Dict[str, Any]) -> List[Dict[str, Any]]:
        release_id = int(release["id"])
        assets: List[Dict[str, Any]] = []
        page = 1
        while True:
            url = (
                f"{self.API_BASE}/repos/{self.repo}/releases/"
                f"{release_id}/assets?per_page=100&page={page}"
            )
            status, batch = self._request_json("GET", url)
            if status != 200 or not isinstance(batch, list):
                break
            assets.extend(a for a in batch if isinstance(a, dict))
            if len(batch) < 100:
                break
            page += 1
        return assets

    def download_asset(self, url: str) -> bytes:
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/octet-stream",
                "User-Agent": _USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=_get_ssl_context()) as resp:
                return resp.read()
        except Exception as exc:
            raise RuntimeError(
                _sanitize_token(f"Failed to download remote asset: {exc}", self._token)
            ) from None

    def delete_asset(self, asset_id: int) -> None:
        url = f"{self.API_BASE}/repos/{self.repo}/releases/assets/{int(asset_id)}"
        self._request_json("DELETE", url)

    def upload_asset(
        self,
        release: Dict[str, Any],
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        fname = validate_asset_filename(filename)
        upload_tpl = str(release.get("upload_url") or "")
        base_upload = upload_tpl.split("{", 1)[0]
        if not base_upload:
            raise ValueError("GitHub release response missing upload_url")
        url = f"{base_upload}?name={urllib.parse.quote(fname, safe='')}"
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers=self._headers(content_type=content_type),
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=_get_ssl_context()) as resp:
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise RuntimeError(
                _sanitize_token(
                    f"GitHub asset upload HTTP {exc.code} for {fname}: {err_body}",
                    self._token,
                )
            ) from None
        except urllib.error.URLError as exc:
            raise RuntimeError(
                _sanitize_token(
                    f"GitHub asset upload failed for {fname}: {exc.reason}",
                    self._token,
                )
            ) from None


def _manifest_sha_map(manifest: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for entry in manifest.get("days") or []:
        if isinstance(entry, dict) and entry.get("filename") and entry.get("sha256"):
            out[str(entry["filename"])] = str(entry["sha256"]).lower()
    for entry in manifest.get("today_hours") or []:
        if isinstance(entry, dict) and entry.get("filename") and entry.get("sha256"):
            out[str(entry["filename"])] = str(entry["sha256"]).lower()
    meta = manifest.get("meta_latest")
    if isinstance(meta, dict) and meta.get("filename") and meta.get("sha256"):
        out[str(meta["filename"])] = str(meta["sha256"]).lower()
    lua = manifest.get("latest_lua")
    if isinstance(lua, dict) and lua.get("filename") and lua.get("sha256"):
        out[str(lua["filename"])] = str(lua["sha256"]).lower()
    return out


def publish_to_github(
    db: SnapshotDB,
    repo: str = DEFAULT_GITHUB_REPO,
    tag: str = DEFAULT_GITHUB_TAG,
    token: Optional[str] = None,
    stage_dir: Optional[Path | str] = None,
    lua_path: Optional[Path | str] = None,
    export_lua: bool = False,
    catalog_path: Optional[Path | str] = None,
    max_export_bytes: int = MAX_EXPORT_BYTES,
    force: bool = False,
    dry_run: bool = False,
    retention_days: int = RETENTION_DAYS,
    now_ts: Optional[int] = None,
    api_client: Any = None,
) -> Dict[str, Any]:
    """Build rolling bundle and publish delta assets + manifest.json to a GitHub Release."""
    clean_repo = validate_github_repo(repo)
    clean_tag = validate_github_tag(tag)
    ret_days = max(1, int(retention_days))

    temp_ctx: Optional[tempfile.TemporaryDirectory[str]] = None
    try:
        if stage_dir is not None:
            work_dir = Path(stage_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
        else:
            try:
                base_data = default_data_dir()
                base_data.mkdir(parents=True, exist_ok=True)
                temp_ctx = tempfile.TemporaryDirectory(
                    prefix="github_stage_", dir=str(base_data)
                )
            except (OSError, RuntimeError):
                temp_ctx = tempfile.TemporaryDirectory(prefix="github_stage_")
            work_dir = Path(temp_ctx.name)

        bundle = build_release_bundle(
            db=db,
            stage_dir=work_dir,
            now_ts=now_ts,
            retention_days=ret_days,
            lua_path=lua_path,
            export_lua=export_lua,
            catalog_path=catalog_path,
            max_export_bytes=max_export_bytes,
        )
        manifest = bundle["manifest"]
        local_shas = _manifest_sha_map(manifest)
        active_names: Set[str] = set(local_shas.keys()) | {MANIFEST_FILENAME}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "repo": clean_repo,
                "tag": clean_tag,
                "manifest": manifest,
                "stage_dir": str(stage_dir) if stage_dir is not None else None,
                "planned_assets": sorted(active_names),
                "uploaded": [],
                "skipped_unchanged": [],
                "deleted_remote": [],
                "bytes_uploaded": 0,
                "bytes_uploaded_human": format_bytes_decimal(0),
                "total_bundle_bytes": int(bundle["total_bytes"]),
                "total_bundle_bytes_human": str(bundle["total_bytes_human"]),
            }

        if api_client is not None:
            client = api_client
        else:
            auth_token = (
                token if token is not None else os.environ.get("GITHUB_TOKEN", "")
            ).strip()
            if not auth_token:
                raise ValueError(
                    "GitHub publish requires GITHUB_TOKEN or an explicit token argument"
                )
            client = GitHubReleaseClient(
                repo=clean_repo, tag=clean_tag, token=auth_token
            )

        release = client.ensure_release(clean_repo, clean_tag)
        remote_list = client.list_assets(release)
        remote_assets: Dict[str, Dict[str, Any]] = {
            str(a["name"]): a
            for a in remote_list
            if isinstance(a, dict) and a.get("name")
        }

        remote_shas: Dict[str, str] = {}
        remote_manifest_bytes: Optional[bytes] = None
        if MANIFEST_FILENAME in remote_assets:
            rm_asset = remote_assets[MANIFEST_FILENAME]
            dl_url = str(rm_asset.get("browser_download_url") or rm_asset.get("url") or "")
            if dl_url and hasattr(client, "download_asset"):
                try:
                    remote_manifest_bytes = client.download_asset(dl_url)
                    parsed_rm = json.loads(remote_manifest_bytes.decode("utf-8"))
                    if isinstance(parsed_rm, dict):
                        remote_shas = _manifest_sha_map(parsed_rm)
                except Exception:
                    remote_shas = {}
                    remote_manifest_bytes = None

        uploaded: List[str] = []
        skipped_unchanged: List[str] = []
        deleted_remote: List[str] = []
        bytes_uploaded = 0

        obsolete_remote = [
            rname
            for rname in sorted(remote_assets.keys())
            if rname not in active_names
            and (
                _DAY_FILE_RE.match(rname)
                or _HOUR_FILE_RE.match(rname)
                or rname == LATEST_LUA_FILENAME
            )
        ]

        manifest_remote = remote_assets.get(MANIFEST_FILENAME)
        core_local = {k: v for k, v in local_shas.items() if k != LATEST_LUA_FILENAME}
        core_remote = {k: v for k, v in remote_shas.items() if k != LATEST_LUA_FILENAME}
        lua_presence_same = (LATEST_LUA_FILENAME in local_shas) == (LATEST_LUA_FILENAME in remote_assets)
        lua_same = (
            (
                lua_presence_same
                and local_shas.get(LATEST_LUA_FILENAME) == remote_shas.get(LATEST_LUA_FILENAME)
            )
            if export_lua
            else lua_presence_same
        )
        if (
            not force
            and not obsolete_remote
            and manifest_remote is not None
            and remote_shas
            and core_local == core_remote
            and lua_same
        ):
            return {
                "ok": True,
                "dry_run": False,
                "repo": clean_repo,
                "tag": clean_tag,
                "manifest": manifest,
                "stage_dir": str(stage_dir) if stage_dir is not None else None,
                "planned_assets": sorted(active_names),
                "uploaded": [],
                "skipped_unchanged": sorted(active_names),
                "deleted_remote": [],
                "bytes_uploaded": 0,
                "bytes_uploaded_human": format_bytes_decimal(0),
                "total_bundle_bytes": int(bundle["total_bytes"]),
                "total_bundle_bytes_human": str(bundle["total_bytes_human"]),
            }

        # Upload missing/changed data assets BEFORE manifest.json
        for fname in sorted(local_shas.keys()):
            validate_asset_filename(fname)
            data = (work_dir / fname).read_bytes()
            local_sha = local_shas[fname]
            remote_entry = remote_assets.get(fname)
            if (
                remote_entry is not None
                and remote_shas.get(fname) == local_sha
                and int(remote_entry.get("size", -1)) == len(data)
            ):
                skipped_unchanged.append(fname)
                continue
            if remote_entry is not None:
                client.delete_asset(int(remote_entry["id"]))
            client.upload_asset(
                release,
                fname,
                data,
                content_type="application/gzip",
            )
            uploaded.append(fname)
            bytes_uploaded += len(data)

        # Upload manifest.json LAST so concurrent readers never see dangling entries
        manifest_data = (work_dir / MANIFEST_FILENAME).read_bytes()
        manifest_remote = remote_assets.get(MANIFEST_FILENAME)
        manifest_unchanged = (
            not uploaded
            and manifest_remote is not None
            and remote_manifest_bytes is not None
            and remote_manifest_bytes == manifest_data
        )
        if manifest_unchanged:
            skipped_unchanged.append(MANIFEST_FILENAME)
        else:
            if manifest_remote is not None:
                client.delete_asset(int(manifest_remote["id"]))
            client.upload_asset(
                release,
                MANIFEST_FILENAME,
                manifest_data,
                content_type="application/json",
            )
            uploaded.append(MANIFEST_FILENAME)
            bytes_uploaded += len(manifest_data)

        # Delete superseded remote assets (compacted prior-day mm-hour-* or expired mm-day-*)
        for rname in sorted(remote_assets.keys()):
            if rname in active_names:
                continue
            if (
                _DAY_FILE_RE.match(rname)
                or _HOUR_FILE_RE.match(rname)
                or rname == LATEST_LUA_FILENAME
            ):
                client.delete_asset(int(remote_assets[rname]["id"]))
                deleted_remote.append(rname)

        return {
            "ok": True,
            "dry_run": False,
            "repo": clean_repo,
            "tag": clean_tag,
            "manifest": manifest,
            "stage_dir": str(stage_dir) if stage_dir is not None else None,
            "planned_assets": sorted(active_names),
            "uploaded": uploaded,
            "skipped_unchanged": skipped_unchanged,
            "deleted_remote": deleted_remote,
            "bytes_uploaded": bytes_uploaded,
            "bytes_uploaded_human": format_bytes_decimal(bytes_uploaded),
            "total_bundle_bytes": int(bundle["total_bytes"]),
            "total_bundle_bytes_human": str(bundle["total_bytes_human"]),
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()
