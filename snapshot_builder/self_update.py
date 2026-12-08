"""GitHub Release update checker and detached self-updater for MerchantMasterSync."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Optional, Tuple
import urllib.error
import urllib.request

from .github_sync import _get_ssl_context

APP_RELEASE_REPO = "JustBenji/MerchantMaster-Snapshots"
PLATFORM_ASSET_NAMES: Dict[str, str] = {
    "win32": "MerchantMasterSync-Windows.exe",
    "linux": "MerchantMasterSync-Linux",
    "darwin": "MerchantMasterSync-macOS.zip",
}

_GITHUB_API_TIMEOUT_S = 15.0
_DOWNLOAD_TIMEOUT_S = 120.0
_DOWNLOAD_CHUNK_BYTES = 65536
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")


def parse_semver(version: str) -> Optional[Tuple[int, int, int]]:
    """Parse 'v2.3.0' or '2.3.0' into a (major, minor, patch) tuple, or None if invalid."""
    raw = str(version or "").strip()
    m = _SEMVER_RE.match(raw)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_newer_version(latest: str, current: str) -> bool:
    """Return True only when latest and current are valid semver and latest > current."""
    lat = parse_semver(latest)
    cur = parse_semver(current)
    if lat is None or cur is None:
        return False
    return lat > cur


def _allowed_download_prefix(repo: str) -> str:
    return f"https://github.com/{repo.strip()}/releases/download/"


def _is_safe_release_download_url(url: str, repo: str = APP_RELEASE_REPO) -> bool:
    raw = str(url or "").strip()
    prefix = _allowed_download_prefix(repo)
    return raw.startswith(prefix) and len(raw) > len(prefix)


def select_release_asset(
    release: Dict[str, Any],
    platform: Optional[str] = None,
    repo: str = APP_RELEASE_REPO,
) -> Optional[Dict[str, Any]]:
    """Select and validate the platform release binary asset from GitHub release JSON."""
    plat = platform or sys.platform
    expected_name = PLATFORM_ASSET_NAMES.get(plat)
    if not expected_name:
        return None
    assets = release.get("assets")
    if not isinstance(assets, list):
        return None

    for item in assets:
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "").strip() != expected_name:
            continue
        url = str(item.get("browser_download_url") or "").strip()
        if not _is_safe_release_download_url(url, repo=repo):
            return None
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        sha256: Optional[str] = None
        digest_raw = str(item.get("digest") or "").strip().lower()
        if digest_raw.startswith("sha256:"):
            candidate = digest_raw.split(":", 1)[1].strip()
            if _SHA256_RE.match(candidate):
                sha256 = candidate
        return {
            "name": expected_name,
            "url": url,
            "size": size,
            "sha256": sha256,
        }
    return None


def _open_url_with_retries(
    req: urllib.request.Request,
    *,
    timeout: float,
    opener: Optional[Callable[..., Any]] = None,
    max_attempts: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    ssl_ctx = _get_ssl_context()
    last_exc: Optional[Exception] = None
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        try:
            if opener is not None:
                try:
                    return opener(req, timeout=timeout, context=ssl_ctx)
                except TypeError:
                    return opener(req, timeout=timeout)
            return urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in _RETRYABLE_HTTP_CODES or attempt >= max_attempts:
                raise
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.IncompleteRead,
            http.client.HTTPException,
        ) as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
        sleep_fn(0.4 * attempt)
    assert last_exc is not None
    raise last_exc


def check_latest_release(
    current_version: str,
    repo: str = APP_RELEASE_REPO,
    platform: Optional[str] = None,
    opener: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Query GitHub latest release metadata for MerchantMasterSync updates."""
    cur_norm = str(current_version or "").strip().lstrip("vV")
    fallback_release_url = f"https://github.com/{repo}/releases/latest"
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MerchantMasterSync/{cur_norm or '0.0.0'}",
        },
        method="GET",
    )
    try:
        with _open_url_with_retries(
            req,
            timeout=_GITHUB_API_TIMEOUT_S,
            opener=opener,
            max_attempts=3,
        ) as resp:
            raw = resp.read()
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid GitHub release payload")
    except Exception as exc:
        return {
            "ok": False,
            "current_version": cur_norm,
            "latest_version": "",
            "update_available": False,
            "release_url": fallback_release_url,
            "asset": None,
            "error": str(exc),
        }

    tag_name = str(payload.get("tag_name") or "").strip()
    latest_ver = tag_name.lstrip("vV")
    html_url = str(payload.get("html_url") or fallback_release_url).strip()
    if not html_url.startswith(f"https://github.com/{repo}/"):
        html_url = fallback_release_url
    asset = select_release_asset(payload, platform=platform, repo=repo)
    update_available = bool(
        latest_ver and not payload.get("draft") and is_newer_version(latest_ver, cur_norm)
    )
    return {
        "ok": True,
        "current_version": cur_norm,
        "latest_version": latest_ver,
        "update_available": update_available,
        "release_url": html_url,
        "asset": asset,
        "error": "",
    }


def resolve_self_update_target(
    executable: Optional[Path | str] = None,
    frozen: Optional[bool] = None,
    platform: Optional[str] = None,
) -> Optional[Path]:
    """Return the frozen app binary/bundle path to replace, or None when running unfrozen."""
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if not is_frozen:
        return None
    plat = platform or sys.platform
    exe = Path(executable if executable is not None else sys.executable).resolve()
    target = exe
    if plat == "darwin":
        for parent in exe.parents:
            if parent.name.lower().endswith(".app"):
                target = parent
                break
    if not target.name.lower().startswith("merchantmastersync"):
        return None
    return target


def is_valid_binary_header(path: Path, platform: Optional[str] = None) -> bool:
    """Validate that a downloaded update file matches the expected executable container magic bytes."""
    plat = platform or sys.platform
    try:
        with Path(path).open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    low_name = Path(path).name.lower()
    if plat == "win32":
        if low_name.endswith(".exe") or ".exe." in low_name:
            return head[:2] == b"MZ"
        return len(head) >= 2
    if plat == "linux":
        return head[:4] == b"\x7fELF"
    if plat == "darwin":
        return head[:4] == b"PK\x03\x04"
    return len(head) > 0


def download_update_asset(
    url: str,
    dest_path: Path | str,
    expected_sha256: Optional[str] = None,
    expected_size: Optional[int] = None,
    platform: Optional[str] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    check_magic: bool = True,
    repo: str = APP_RELEASE_REPO,
    opener: Optional[Callable[..., Any]] = None,
) -> Path:
    """Download, stream-hash, size-check, and header-verify a release asset into dest_path."""
    if not _is_safe_release_download_url(url, repo=repo):
        raise RuntimeError("Blocked unsafe release download URL.")

    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        str(url),
        headers={"User-Agent": f"MerchantMasterSync-Updater/{repo}"},
        method="GET",
    )

    hasher = hashlib.sha256()
    downloaded = 0
    try:
        with _open_url_with_retries(
            req,
            timeout=_DOWNLOAD_TIMEOUT_S,
            opener=opener,
            max_attempts=2,
        ) as resp:
            hdr_len = 0
            try:
                raw_cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
                hdr_len = max(0, int(raw_cl or 0))
            except (TypeError, ValueError):
                hdr_len = 0
            total_expected = max(0, int(expected_size or 0)) or hdr_len
            if on_progress is not None:
                on_progress(0, total_expected)
            with dest.open("wb") as out_fh:
                while True:
                    chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    out_fh.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total_expected)
                out_fh.flush()
                os.fsync(out_fh.fileno())

        if expected_size is not None and int(expected_size) > 0 and downloaded != int(expected_size):
            raise RuntimeError(
                f"Downloaded update size mismatch ({downloaded} != {int(expected_size)} bytes)."
            )
        if expected_sha256:
            got = hasher.hexdigest().lower()
            want = str(expected_sha256).strip().lower()
            if got != want:
                raise RuntimeError("Downloaded update checksum mismatch.")
        if check_magic and not is_valid_binary_header(dest, platform=platform):
            raise RuntimeError("Downloaded file does not look like a valid MerchantMasterSync binary.")
        return dest
    except Exception as exc:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(str(exc)) from exc


def schedule_self_update(
    target: Path | str,
    staged: Path | str,
    pid: Optional[int] = None,
    platform: Optional[str] = None,
    relaunch: bool = True,
) -> bool:
    """Spawn a detached helper that waits for this PID to exit, swaps staged -> target, and relaunches."""
    plat = platform or sys.platform
    target_path = Path(target).resolve()
    staged_path = Path(staged).resolve()
    if not staged_path.is_file():
        return False

    wait_pid = int(pid if pid is not None else os.getpid())
    env = os.environ.copy()
    env["MM_UPDATE_TARGET"] = str(target_path)
    env["MM_UPDATE_STAGED"] = str(staged_path)
    env["MM_UPDATE_PID"] = str(wait_pid)
    env["MM_UPDATE_RELAUNCH"] = "1" if relaunch else "0"

    if plat == "win32":
        fd, raw_script = tempfile.mkstemp(prefix="mm_update_", suffix=".ps1")
        os.close(fd)
        script_path = Path(raw_script)
        env["MM_UPDATE_SCRIPT"] = str(script_path)
        script_path.write_text(
            "$target = $env:MM_UPDATE_TARGET\n"
            "$staged = $env:MM_UPDATE_STAGED\n"
            "$waitPid = [int]$env:MM_UPDATE_PID\n"
            "$relaunch = $env:MM_UPDATE_RELAUNCH -eq '1'\n"
            "$selfScript = $env:MM_UPDATE_SCRIPT\n"
            "$backup = \"$target.bak\"\n"
            "for ($i = 0; $i -lt 60; $i++) {\n"
            "  if (-not (Get-Process -Id $waitPid -ErrorAction SilentlyContinue)) { break }\n"
            "  Start-Sleep -Milliseconds 250\n"
            "}\n"
            "Start-Sleep -Milliseconds 350\n"
            "$swapped = $false\n"
            "for ($attempt = 0; $attempt -lt 12; $attempt++) {\n"
            "  try {\n"
            "    if (-not (Test-Path -LiteralPath $staged -PathType Leaf)) { break }\n"
            "    if (Test-Path -LiteralPath $backup) {\n"
            "      Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue\n"
            "    }\n"
            "    if (Test-Path -LiteralPath $target -PathType Leaf) {\n"
            "      Move-Item -LiteralPath $target -Destination $backup -Force -ErrorAction Stop\n"
            "    }\n"
            "    Move-Item -LiteralPath $staged -Destination $target -Force -ErrorAction Stop\n"
            "    if (Test-Path -LiteralPath $backup) {\n"
            "      Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue\n"
            "    }\n"
            "    $swapped = $true\n"
            "    break\n"
            "  } catch {\n"
            "    if ((-not (Test-Path -LiteralPath $target)) -and (Test-Path -LiteralPath $backup)) {\n"
            "      Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction SilentlyContinue\n"
            "    }\n"
            "    Start-Sleep -Milliseconds 500\n"
            "  }\n"
            "}\n"
            "if ($swapped -and $relaunch -and (Test-Path -LiteralPath $target -PathType Leaf)) {\n"
            "  Start-Process -FilePath $target | Out-Null\n"
            "}\n"
            "if ($selfScript -and (Test-Path -LiteralPath $selfScript)) {\n"
            "  Remove-Item -LiteralPath $selfScript -Force -ErrorAction SilentlyContinue\n"
            "}\n",
            encoding="utf-8",
        )
        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        return True

    if plat == "darwin":
        cmd = (
            'while kill -0 "$MM_UPDATE_PID" 2>/dev/null; do sleep 0.25; done; '
            'sleep 0.3; '
            'tmp_dir=$(mktemp -d); '
            'if ditto -xk "$MM_UPDATE_STAGED" "$tmp_dir" 2>/dev/null; then '
            '  app_src=$(find "$tmp_dir" -maxdepth 2 -name "*.app" | head -n 1); '
            '  if [ -n "$app_src" ]; then '
            '    bak="${MM_UPDATE_TARGET}.bak"; rm -rf "$bak"; '
            '    if [ -e "$MM_UPDATE_TARGET" ]; then mv -f "$MM_UPDATE_TARGET" "$bak"; fi; '
            '    if mv -f "$app_src" "$MM_UPDATE_TARGET"; then '
            '      rm -rf "$bak" "$MM_UPDATE_STAGED"; '
            '      if [ "$MM_UPDATE_RELAUNCH" = "1" ]; then open "$MM_UPDATE_TARGET" >/dev/null 2>&1; fi; '
            '    elif [ -e "$bak" ] && [ ! -e "$MM_UPDATE_TARGET" ]; then '
            '      mv -f "$bak" "$MM_UPDATE_TARGET"; '
            '    fi; '
            '  fi; '
            'fi; '
            'rm -rf "$tmp_dir"'
        )
    else:
        cmd = (
            'while kill -0 "$MM_UPDATE_PID" 2>/dev/null; do sleep 0.25; done; '
            'sleep 0.3; '
            'chmod +x "$MM_UPDATE_STAGED" 2>/dev/null || true; '
            'bak="${MM_UPDATE_TARGET}.bak"; rm -f "$bak"; '
            'if [ -e "$MM_UPDATE_TARGET" ]; then mv -f "$MM_UPDATE_TARGET" "$bak"; fi; '
            'if mv -f "$MM_UPDATE_STAGED" "$MM_UPDATE_TARGET"; then '
            '  rm -f "$bak"; '
            '  if [ "$MM_UPDATE_RELAUNCH" = "1" ]; then nohup "$MM_UPDATE_TARGET" >/dev/null 2>&1 & fi; '
            'elif [ -e "$bak" ] && [ ! -e "$MM_UPDATE_TARGET" ]; then '
            '  mv -f "$bak" "$MM_UPDATE_TARGET"; '
            'fi'
        )
    subprocess.Popen(
        ["/bin/sh", "-c", cmd],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return True
