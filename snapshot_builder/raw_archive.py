"""Raw hourly Blizzard JSON snapshot archiver and rclone spool uploader (pure stdlib)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_MAX_SPOOL_FILES = 48
DEFAULT_MAX_SPOOL_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_SAFE_ECON_RE = re.compile(r"[^A-Za-z0-9_-]+")
_TOKEN_REDACT_RE = re.compile(
    r"(?i)((?:access_token|refresh_token|client_secret|bearer|token)\s*[:=]\s*)([^\s\"',}]+)"
)


def _no_window_flags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _sanitize_error_text(text: str) -> str:
    cleaned = _TOKEN_REDACT_RE.sub(r"\1[REDACTED]", str(text or "").strip())
    if len(cleaned) > 400:
        cleaned = cleaned[:397] + "..."
    return cleaned


def sanitize_economy_filename(economy_key: str) -> str:
    """Sanitize economy key into a safe single-segment filename component."""
    cleaned = _SAFE_ECON_RE.sub("_", str(economy_key or "").strip()).strip("_")
    return cleaned or "unknown"


def build_raw_snapshot_relpath(snapshot_ts: int, economy_key: str) -> Path:
    """Return UTC YYYY/MM/DD/YYYY-MM-DD_HH00_UTC_<economy>.json relative path."""
    dt = datetime.fromtimestamp(int(snapshot_ts), tz=timezone.utc)
    year = dt.strftime("%Y")
    month = dt.strftime("%m")
    day = dt.strftime("%d")
    hour = dt.strftime("%H")
    safe_econ = sanitize_economy_filename(economy_key)
    filename = f"{year}-{month}-{day}_{hour}00_UTC_{safe_econ}.json"
    return Path(year) / month / day / filename


def write_raw_snapshot_archive(
    archive_dir: Path | str,
    *,
    economy_key: str,
    region: str,
    namespace: str,
    ruleset_id: int,
    house_id: int,
    snapshot_ts: int,
    non_comm_payload: Dict[str, Any],
    comm_payload: Dict[str, Any],
    non_comm_last_modified: str = "",
    comm_last_modified: str = "",
) -> Path:
    """Atomically write the raw Blizzard JSON payloads into archive_dir/YYYY/MM/DD/."""
    ts_val = int(snapshot_ts)
    dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
    nc_dict = non_comm_payload if isinstance(non_comm_payload, dict) else {}
    c_dict = comm_payload if isinstance(comm_payload, dict) else {}
    nc_auctions = nc_dict.get("auctions")
    c_auctions = c_dict.get("auctions")

    envelope = {
        "schema_version": 1,
        "economy_key": str(economy_key),
        "region": str(region),
        "namespace": str(namespace),
        "ruleset_id": int(ruleset_id),
        "house_id": int(house_id),
        "snapshot_ts": ts_val,
        "snapshot_utc": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "non_comm_last_modified": str(non_comm_last_modified or ""),
        "comm_last_modified": str(comm_last_modified or ""),
        "non_comm_count": len(nc_auctions) if isinstance(nc_auctions, list) else 0,
        "comm_count": len(c_auctions) if isinstance(c_auctions, list) else 0,
        "auctions": nc_dict,
        "commodities": c_dict,
    }

    root = Path(archive_dir)
    dest = root / build_raw_snapshot_relpath(ts_val, economy_key)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    payload_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    try:
        with tmp_path.open("wb") as fh:
            fh.write(payload_bytes)
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return dest


def find_rclone_executable(explicit: Optional[str] = None) -> Optional[str]:
    """Locate rclone executable from explicit path, PATH, or Windows WinGet install."""
    if explicit:
        cand = Path(str(explicit)).expanduser()
        if cand.is_file():
            return str(cand)
        return None

    which_path = shutil.which("rclone")
    if which_path:
        return which_path

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            winget_root = Path(local_app_data) / "Microsoft" / "WinGet"
            link_exe = winget_root / "Links" / "rclone.exe"
            if link_exe.is_file():
                return str(link_exe)
            pkgs_dir = winget_root / "Packages"
            if pkgs_dir.is_dir():
                matches = sorted(
                    pkgs_dir.glob("Rclone.Rclone*/**/rclone.exe"),
                    reverse=True,
                )
                for match in matches:
                    if match.is_file():
                        return str(match)
    return None


def _cleanup_empty_ancestors(start_dir: Path, stop_root: Path) -> None:
    root_resolved = stop_root.resolve()
    cur = start_dir
    while True:
        try:
            if cur.resolve() == root_resolved:
                break
        except OSError:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def _list_spool_files(spool_root: Path) -> List[Tuple[str, Path, int]]:
    if not spool_root.is_dir():
        return []
    entries: List[Tuple[str, Path, int]] = []
    for path in spool_root.rglob("*.json"):
        if not path.is_file():
            continue
        try:
            rel_posix = path.relative_to(spool_root).as_posix()
            size = int(path.stat().st_size)
        except OSError:
            continue
        entries.append((rel_posix, path, size))
    entries.sort(key=lambda item: item[0])
    return entries


def prune_raw_archive_spool(
    spool_dir: Path | str,
    *,
    max_files: int = DEFAULT_MAX_SPOOL_FILES,
    max_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
) -> int:
    """Delete oldest spooled .json files until count <= max_files and size <= max_bytes."""
    spool_root = Path(spool_dir)
    entries = _list_spool_files(spool_root)
    if not entries:
        return 0

    file_cap = max(0, int(max_files))
    byte_cap = max(0, int(max_bytes))
    total_bytes = sum(size for _, _, size in entries)
    pruned = 0
    idx = 0

    while idx < len(entries) and (
        (len(entries) - idx) > file_cap or total_bytes > byte_cap
    ):
        _, path, size = entries[idx]
        idx += 1
        try:
            path.unlink()
            pruned += 1
            total_bytes -= size
            _cleanup_empty_ancestors(path.parent, spool_root)
        except OSError:
            continue
    return pruned


def upload_raw_spool_rclone(
    spool_dir: Path | str,
    remote_root: str,
    *,
    rclone_exe: Optional[str] = None,
    dry_run: bool = False,
    timeout_s: int = 180,
    max_spool_files: int = DEFAULT_MAX_SPOOL_FILES,
    max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> Dict[str, Any]:
    """Upload queued raw snapshot JSON files to rclone remote_root and delete on success."""
    spool_root = Path(spool_dir)
    entries = _list_spool_files(spool_root)
    if not entries:
        return {
            "status": "noop",
            "uploaded": 0,
            "failed": 0,
            "remaining": 0,
            "pruned": 0,
            "bytes_uploaded": 0,
            "errors": [],
        }

    if dry_run:
        return {
            "status": "dry_run",
            "uploaded": 0,
            "planned": len(entries),
            "failed": 0,
            "remaining": len(entries),
            "pruned": 0,
            "bytes_uploaded": 0,
            "errors": [],
        }

    if runner is not None:
        rclone_bin = str(rclone_exe) if rclone_exe else (find_rclone_executable() or "rclone")
        exec_fn = runner
    else:
        rclone_bin = find_rclone_executable(rclone_exe)
        if not rclone_bin:
            pruned = prune_raw_archive_spool(
                spool_root,
                max_files=max_spool_files,
                max_bytes=max_spool_bytes,
            )
            remaining = len(_list_spool_files(spool_root))
            return {
                "status": "error",
                "uploaded": 0,
                "failed": remaining,
                "remaining": remaining,
                "pruned": pruned,
                "bytes_uploaded": 0,
                "errors": ["rclone executable not found"],
            }
        exec_fn = subprocess.run

    clean_remote = str(remote_root or "").rstrip("/")
    uploaded = 0
    bytes_uploaded = 0
    errors: List[str] = []

    for rel_posix, local_path, size in entries:
        remote_dest = f"{clean_remote}/{rel_posix}"
        cmd = [
            rclone_bin,
            "copyto",
            str(local_path),
            remote_dest,
            "--retries",
            "2",
            "--low-level-retries",
            "2",
            "--timeout",
            "60s",
        ]
        run_kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": int(timeout_s),
            "check": False,
        }
        if runner is None and os.name == "nt":
            run_kwargs["creationflags"] = _no_window_flags()

        try:
            proc = exec_fn(cmd, **run_kwargs)
        except (subprocess.TimeoutExpired, OSError) as exc:
            errors.append(_sanitize_error_text(f"{type(exc).__name__}: {exc}"))
            break

        rc = int(getattr(proc, "returncode", 1))
        if rc == 0:
            try:
                local_path.unlink()
                _cleanup_empty_ancestors(local_path.parent, spool_root)
            except OSError as exc:
                errors.append(_sanitize_error_text(f"unlink error: {exc}"))
                break
            uploaded += 1
            bytes_uploaded += size
        else:
            err_raw = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            msg = _sanitize_error_text(err_raw) or f"rclone copyto failed (rc={rc})"
            errors.append(msg)
            break

    if errors:
        pruned = prune_raw_archive_spool(
            spool_root,
            max_files=max_spool_files,
            max_bytes=max_spool_bytes,
        )
        remaining = len(_list_spool_files(spool_root))
        return {
            "status": "partial" if uploaded > 0 else "error",
            "uploaded": uploaded,
            "failed": remaining if remaining > 0 else 1,
            "remaining": remaining,
            "pruned": pruned,
            "bytes_uploaded": bytes_uploaded,
            "errors": errors,
        }

    return {
        "status": "ok",
        "uploaded": uploaded,
        "failed": 0,
        "remaining": 0,
        "pruned": 0,
        "bytes_uploaded": bytes_uploaded,
        "errors": [],
    }
