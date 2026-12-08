"""Portable Apple-style tray & WebView desktop app for MerchantMasterSync."""

from __future__ import annotations

import argparse
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional
import webbrowser

from .config import (
    DEFAULT_GITHUB_REPO,
    DEFAULT_GITHUB_TAG,
    MAX_EXPORT_BYTES,
    RETENTION_DAYS,
    detect_wow_addons_dir,
    format_bytes_decimal,
    load_runner_config,
    normalize_snapshots_out_dir,
    resolve_default_catalog_path,
    resolve_default_db_path,
    save_runner_config,
)
from .db import SnapshotDB
from .github_sync import pull_prebuilt_lua_from_github
from .lua_exporter import (
    clear_snapshot_lua_data,
    ensure_companion_addon_files,
    is_snapshot_lua_populated,
)
from .self_update import (
    APP_RELEASE_REPO,
    check_latest_release,
    download_update_asset,
    resolve_self_update_target,
    schedule_self_update,
)

APP_NAME = "MerchantMasterSync"
APP_VERSION = "2.3.0"
DEFAULT_INTERVAL_MINUTES = 15
UPDATE_CHECK_INTERVAL_SECONDS = 6 * 3600
_AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _desktop_ui_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "snapshot_builder" / "desktop_ui" / "index.html"
        if cand.is_file():
            return cand
    return Path(__file__).resolve().parent / "desktop_ui" / "index.html"


def normalize_selected_addons_dir(chosen_path: Path | str) -> Path:
    """Resolve any user-selected WoW directory into <WoW>/_forever_/Interface/AddOns/MerchantMaster_Snapshots."""
    p = Path(chosen_path).expanduser().resolve()
    low = p.name.lower()
    if low == "merchantmaster_snapshots":
        return p
    if low == "addons":
        return p / "MerchantMaster_Snapshots"
    if low == "interface":
        return p / "AddOns" / "MerchantMaster_Snapshots"
    if low == "_forever_":
        return p / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
    forever = p / "_forever_" / "Interface" / "AddOns"
    if forever.is_dir() or (p / "_forever_").is_dir():
        return forever / "MerchantMaster_Snapshots"
    if (p / "Interface" / "AddOns").is_dir():
        return p / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
    return normalize_snapshots_out_dir(p / "Interface" / "AddOns" / "MerchantMaster_Snapshots")


def shorten_wow_path(out_dir: Optional[Path]) -> str:
    """Shorten WoW export directory to a clean human-readable breadcrumb."""
    if out_dir is None:
        return "Not found automatically"
    parts = Path(out_dir).parts
    if len(parts) <= 4:
        return str(out_dir)
    tail = os.sep.join(parts[-4:])
    return f"...{os.sep}{tail}"


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    py_path = Path(sys.executable).resolve()
    if sys.platform == "win32" and py_path.name.lower() == "python.exe":
        pyw = py_path.with_name("pythonw.exe")
        if pyw.is_file():
            py_path = pyw
    return f'"{py_path}" -B -m snapshot_builder.desktop_app --minimized'


def get_autostart_enabled(
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> bool:
    plat = platform or sys.platform
    user_home = Path(home) if home is not None else Path.home()
    if plat == "win32":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, APP_NAME)
                return bool(str(val or "").strip())
        except OSError:
            return False
    if plat == "darwin":
        plist = user_home / "Library" / "LaunchAgents" / "com.merchantmaster.syncapp.plist"
        return plist.is_file()
    desktop = user_home / ".config" / "autostart" / "merchantmastersync.desktop"
    return desktop.is_file()


def set_autostart_enabled(
    enabled: bool,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> bool:
    plat = platform or sys.platform
    user_home = Path(home) if home is not None else Path.home()
    if plat == "win32":
        import winreg  # type: ignore[import-not-found]

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return bool(enabled)

    if plat == "darwin":
        plist = user_home / "Library" / "LaunchAgents" / "com.merchantmaster.syncapp.plist"
        if not enabled:
            plist.unlink(missing_ok=True)
            return False
        plist.parent.mkdir(parents=True, exist_ok=True)
        args = (
            [str(Path(sys.executable).resolve()), "--minimized"]
            if getattr(sys, "frozen", False)
            else [str(Path(sys.executable).resolve()), "-B", "-m", "snapshot_builder.desktop_app", "--minimized"]
        )
        arg_xml = "\n".join(f"    <string>{a}</string>" for a in args)
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            "  <key>Label</key>\n  <string>com.merchantmaster.syncapp</string>\n"
            "  <key>ProgramArguments</key>\n  <array>\n"
            f"{arg_xml}\n  </array>\n"
            "  <key>RunAtLoad</key>\n  <true/>\n"
            "</dict>\n</plist>\n",
            encoding="utf-8",
        )
        return True

    desktop = user_home / ".config" / "autostart" / "merchantmastersync.desktop"
    if not enabled:
        desktop.unlink(missing_ok=True)
        return False
    desktop.parent.mkdir(parents=True, exist_ok=True)
    exec_line = (
        shlex.join([str(Path(sys.executable).resolve()), "--minimized"])
        if getattr(sys, "frozen", False)
        else shlex.join([str(Path(sys.executable).resolve()), "-B", "-m", "snapshot_builder.desktop_app", "--minimized"])
    )
    desktop.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_NAME}\n"
        "Comment=Automatic WoW Forever Auction House Sync\n"
        f"Exec={exec_line}\n"
        "X-GNOME-Autostart-enabled=true\n"
        "Terminal=false\n",
        encoding="utf-8",
    )
    return True


def resolve_self_recycle_target(
    executable: Optional[Path | str] = None,
    frozen: Optional[bool] = None,
    platform: Optional[str] = None,
) -> Optional[Path]:
    """Return the standalone app binary/bundle path to trash, or None when unsafe/unfrozen."""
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


def schedule_self_recycle(
    target: Path | str,
    pid: Optional[int] = None,
    platform: Optional[str] = None,
) -> bool:
    """Spawn a detached helper that waits for this process to exit, then trashes its binary."""
    plat = platform or sys.platform
    target_path = Path(target).resolve()
    if not target_path.exists():
        return False
    wait_pid = int(pid if pid is not None else os.getpid())
    env = os.environ.copy()
    env["MM_UNINSTALL_TARGET"] = str(target_path)
    env["MM_UNINSTALL_PID"] = str(wait_pid)

    if plat == "win32":
        fd, raw_script = tempfile.mkstemp(prefix="mm_uninstall_", suffix=".ps1")
        os.close(fd)
        script_path = Path(raw_script)
        env["MM_UNINSTALL_SCRIPT"] = str(script_path)
        script_path.write_text(
            "$target = $env:MM_UNINSTALL_TARGET\n"
            "$waitPid = [int]$env:MM_UNINSTALL_PID\n"
            "$selfScript = $env:MM_UNINSTALL_SCRIPT\n"
            "for ($i = 0; $i -lt 60; $i++) {\n"
            "  if (-not (Get-Process -Id $waitPid -ErrorAction SilentlyContinue)) { break }\n"
            "  Start-Sleep -Milliseconds 250\n"
            "}\n"
            "Start-Sleep -Milliseconds 450\n"
            "Add-Type -AssemblyName Microsoft.VisualBasic\n"
            "for ($attempt = 0; $attempt -lt 6; $attempt++) {\n"
            "  try {\n"
            "    if (Test-Path -LiteralPath $target -PathType Leaf) {\n"
            "      [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile(\n"
            "        $target,\n"
            "        [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs,\n"
            "        [Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin\n"
            "      )\n"
            "    } elseif (Test-Path -LiteralPath $target -PathType Container) {\n"
            "      [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory(\n"
            "        $target,\n"
            "        [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs,\n"
            "        [Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin\n"
            "      )\n"
            "    }\n"
            "    if (-not (Test-Path -LiteralPath $target)) { break }\n"
            "  } catch {\n"
            "    Start-Sleep -Milliseconds 500\n"
            "  }\n"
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
            'while kill -0 "$MM_UNINSTALL_PID" 2>/dev/null; do sleep 0.25; done; '
            'sleep 0.3; '
            'trash_dir="$HOME/.Trash"; mkdir -p "$trash_dir"; '
            'base=$(basename "$MM_UNINSTALL_TARGET"); dest="$trash_dir/$base"; '
            'if [ -e "$dest" ]; then dest="$trash_dir/$base-$(date +%s)"; fi; '
            'mv -f "$MM_UNINSTALL_TARGET" "$dest"'
        )
    else:
        cmd = (
            'while kill -0 "$MM_UNINSTALL_PID" 2>/dev/null; do sleep 0.25; done; '
            'sleep 0.3; '
            'if command -v gio >/dev/null 2>&1; then '
            '  gio trash "$MM_UNINSTALL_TARGET" 2>/dev/null && exit 0; '
            'fi; '
            'trash_files="${XDG_DATA_HOME:-$HOME/.local/share}/Trash/files"; '
            'mkdir -p "$trash_files"; '
            'base=$(basename "$MM_UNINSTALL_TARGET"); dest="$trash_files/$base"; '
            'if [ -e "$dest" ]; then dest="$trash_files/$base-$(date +%s)"; fi; '
            'mv -f "$MM_UNINSTALL_TARGET" "$dest"'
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


def _relative_age(ts: Optional[float], now: Optional[float] = None) -> str:
    if not ts:
        return ""
    now_val = time.time() if now is None else now
    diff = max(0, int(now_val - float(ts)))
    if diff < 45:
        return "just now"
    mins = diff // 60
    if mins < 60:
        return f"{mins}m ago"
    hrs = mins // 60
    if hrs < 48:
        return f"{hrs}h ago"
    return f"{hrs // 24}d ago"


def _friendly_error_message(exc: Exception) -> str:
    txt = str(exc or "").strip()
    low = txt.lower()
    if "certificate_verify_failed" in low or "certificate verify failed" in low or "ssl" in low:
        return "SSL certificate error reaching GitHub. Update MerchantMasterSync or check VPN/antivirus SSL inspection."
    if "timed out" in low or "timeout" in low:
        return "Connection to GitHub timed out. Check your connection and click Retry."
    http_m = re.search(r"http error (\d+)", low)
    if http_m:
        return f"GitHub returned HTTP {http_m.group(1)}. Wait a moment and click Retry."
    if "urlopen" in low or "name resolution" in low or "connection" in low:
        return "Could not reach GitHub. Check your internet connection or firewall and click Retry."
    if "permission" in low or "access is denied" in low:
        return "Cannot write inside the WoW AddOns folder. Check folder permissions."
    return "Sync hit a snag. Click Retry to try again."


class SyncAppController:
    """Headless state & sync engine driving MerchantMasterSync desktop UI and tray."""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        out_dir: Optional[Path | str] = None,
        runner_config_path: Optional[Path | str] = None,
        repo: Optional[str] = None,
        tag: Optional[str] = None,
        autostart_checker: Optional[Callable[[], bool]] = None,
        autostart_setter: Optional[Callable[[bool], bool]] = None,
        sync_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        on_state_change: Optional[Callable[[Dict[str, Any]], None]] = None,
        update_check_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        update_download_fn: Optional[Callable[..., Path]] = None,
        update_target_fn: Optional[Callable[[], Optional[Path]]] = None,
        update_schedule_fn: Optional[Callable[..., bool]] = None,
        open_url_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._cfg_path = Path(runner_config_path) if runner_config_path is not None else None
        cfg = load_runner_config(self._cfg_path)
        self.repo = str(repo or cfg.get("github_repo") or DEFAULT_GITHUB_REPO).strip()
        self.tag = str(tag or cfg.get("github_tag") or DEFAULT_GITHUB_TAG).strip()
        self.interval_minutes = max(5, int(cfg.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES))
        self.retention_days = max(1, int(cfg.get("retention_days") or RETENTION_DAYS))
        self.max_export_bytes = int(cfg.get("max_export_bytes") or MAX_EXPORT_BYTES)

        explicit_db = db_path if db_path is not None else (cfg.get("db_path") or None)
        self.db_path = Path(explicit_db) if explicit_db else resolve_default_db_path()
        self._state_path = self.db_path.parent / "sync_state.json"

        raw_out = out_dir if out_dir is not None else (cfg.get("out_dir") or None)
        if raw_out:
            self.out_dir: Optional[Path] = normalize_snapshots_out_dir(raw_out)
        else:
            detected_addons = detect_wow_addons_dir()
            self.out_dir = (detected_addons / "MerchantMaster_Snapshots") if detected_addons else None

        self.auto_sync = bool(cfg.get("desktop_auto_sync", True))
        self._autostart_checker = autostart_checker or get_autostart_enabled
        self._autostart_setter = autostart_setter or set_autostart_enabled
        self._sync_fn = sync_fn or pull_prebuilt_lua_from_github
        self._on_state_change = on_state_change
        self._update_check_fn = update_check_fn or check_latest_release
        self._update_download_fn = update_download_fn or download_update_asset
        self._update_target_fn = update_target_fn or resolve_self_update_target
        self._update_schedule_fn = update_schedule_fn or schedule_self_update
        self._open_url_fn = open_url_fn or webbrowser.open

        self._lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        self._busy = False
        self._error_text = ""
        self._last_checked_at: Optional[float] = None
        self._last_data_at: Optional[float] = None
        self._next_check_at: Optional[float] = None
        self._last_download_human = "0 KB"
        self._last_not_modified = False
        self._export_human = "0 KB"
        self._db_human = "0 KB"
        self._realm_count = 0
        self._cleaned_waiting = False

        self._update_status = "idle"
        self._update_available = False
        self._update_version = ""
        self._update_message = ""
        self._update_release_url = f"https://github.com/{APP_RELEASE_REPO}/releases/latest"
        self._update_asset: Optional[Dict[str, Any]] = None
        self._update_last_checked_at: Optional[float] = None
        self._update_busy = False

        self._hydrate_existing_state()

    def _measure_db_bytes(self) -> int:
        total = 0
        for p in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
            Path(f"{self.db_path}-journal"),
        ):
            try:
                if p.is_file():
                    total += int(p.stat().st_size)
            except OSError:
                pass
        return total

    def _remove_legacy_db_files(self) -> None:
        for p in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
            Path(f"{self.db_path}-journal"),
        ):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass

    def _count_realms_from_state_or_lua(self, lua_file: Optional[Path]) -> int:
        if self._state_path.is_file():
            try:
                st = json.loads(self._state_path.read_text(encoding="utf-8"))
                cnt = int(st.get("realm_count") or 0)
                if cnt > 0:
                    return cnt
            except Exception:
                pass
        if lua_file is not None and is_snapshot_lua_populated(lua_file):
            try:
                raw = lua_file.read_bytes()
                return len(re.findall(rb'LoadSnapshots\("META",\s*"[^"]+"', raw))
            except OSError:
                pass
        return 0

    def _hydrate_existing_state(self) -> None:
        self._export_human = "0 KB"
        self._realm_count = 0
        self._last_data_at = None
        if self.out_dir is not None:
            lua_file = self.out_dir / "SnapshotData.lua"
            if is_snapshot_lua_populated(lua_file):
                try:
                    st = lua_file.stat()
                    self._export_human = format_bytes_decimal(st.st_size)
                    self._last_data_at = st.st_mtime
                except OSError:
                    pass
                self._realm_count = self._count_realms_from_state_or_lua(lua_file)
                self._cleaned_waiting = False
            elif lua_file.is_file():
                self._cleaned_waiting = True
        db_bytes = self._measure_db_bytes()
        self._db_human = format_bytes_decimal(db_bytes) if db_bytes > 0 else "0 KB"

    def _persist_config(self) -> None:
        cfg = load_runner_config(self._cfg_path)
        cfg["sync_mode"] = "github"
        cfg["github_repo"] = self.repo
        cfg["github_tag"] = self.tag
        cfg["interval_minutes"] = self.interval_minutes
        cfg["desktop_auto_sync"] = self.auto_sync
        cfg["db_path"] = str(self.db_path)
        cfg["out_dir"] = str(self.out_dir) if self.out_dir is not None else ""
        save_runner_config(cfg, self._cfg_path)

    def _notify(self) -> Dict[str, Any]:
        snap = self.get_state()
        if self._on_state_change is not None:
            try:
                self._on_state_change(snap)
            except Exception:
                pass
        return snap

    def get_state(self) -> Dict[str, Any]:
        with self._state_lock:
            autostart_on = False
            try:
                autostart_on = bool(self._autostart_checker())
            except Exception:
                autostart_on = False

            has_lua = bool(self.out_dir is not None and is_snapshot_lua_populated(self.out_dir / "SnapshotData.lua"))
            if self._busy:
                status = "syncing"
                title = "Syncing..."
                subtitle = "Checking GitHub for newer auction prices..."
                hint = "Usually finishes in a couple of seconds."
                primary_label = "Syncing..."
                primary_action = "sync"
            elif self.out_dir is None:
                status = "setup"
                title = "Choose WoW Folder"
                subtitle = "Pick your World of Warcraft _forever_ folder to enable automatic sync."
                hint = "One click — no API keys or terminal needed."
                primary_label = "Choose WoW Folder"
                primary_action = "choose_folder"
            elif self._error_text:
                status = "error"
                title = "Sync Paused"
                subtitle = self._error_text
                hint = "Your existing synced data inside WoW stays safe."
                primary_label = "Retry"
                primary_action = "sync"
            elif has_lua:
                status = "in_sync"
                title = "In Sync"
                age = _relative_age(self._last_checked_at or self._last_data_at)
                parts = []
                if self._realm_count > 0:
                    parts.append(f"{self._realm_count} EU Realms")
                if age:
                    parts.append(f"Checked {age}" if self._last_not_modified else f"Updated {age}")
                else:
                    parts.append("Ready")
                subtitle = " · ".join(parts)
                hint = "Open WoW or type /reload to load your latest prices."
                primary_label = "Sync Now"
                primary_action = "sync"
            elif self._cleaned_waiting:
                status = "setup"
                title = "Database Deleted"
                subtitle = "Price data cleared (add-on kept intact). Click Sync Now to pull fresh prices."
                hint = "Zero API keys needed."
                primary_label = "Sync Now"
                primary_action = "sync"
            else:
                status = "setup"
                title = "Ready to Sync"
                subtitle = "Click Sync Now to download the latest auction prices into WoW."
                hint = "Zero API keys needed."
                primary_label = "Sync Now"
                primary_action = "sync"

            next_label = "Auto-sync paused"
            if self.out_dir is None:
                next_label = "Waiting for WoW folder"
            elif self._busy:
                next_label = "Checking now"
            elif self._cleaned_waiting and not has_lua:
                next_label = "Paused until you click Sync Now"
            elif self.auto_sync:
                if self._next_check_at:
                    rem_min = max(1, int(round(max(0.0, self._next_check_at - time.time()) / 60.0)))
                    next_label = f"Next check in {rem_min}m"
                else:
                    next_label = f"Auto-checks every {self.interval_minutes}m"

            realm_txt = f"{self._realm_count} EU Realms · " if self._realm_count > 0 else ""
            db_bytes = self._measure_db_bytes()
            has_local_data = bool(has_lua or db_bytes > 0)
            if not has_local_data:
                cleanup_sub = "Empty · Ready for a fresh sync"
            elif db_bytes > 0:
                cleanup_sub = f"Sync DB: {self._db_human} · WoW pack: {self._export_human}"
            else:
                cleanup_sub = f"WoW price pack: {self._export_human} · No local DB"
            details_text = (
                f"Synced file: {self._export_human} · {realm_txt}"
                f"Last pull: {self._last_download_human}"
            )

            try:
                can_self_install = bool(self._update_target_fn() is not None and self._update_asset)
            except Exception:
                can_self_install = False

            return {
                "status": status,
                "title": title,
                "subtitle": subtitle,
                "hint": hint,
                "primary_label": primary_label,
                "primary_action": primary_action,
                "busy": self._busy,
                "wow_display": shorten_wow_path(self.out_dir),
                "auto_sync": self.auto_sync,
                "autostart": autostart_on,
                "has_local_data": has_local_data,
                "cleanup_sub": cleanup_sub,
                "trash_label": ("Recycle Bin" if sys.platform == "win32" else "Trash"),
                "details_text": details_text,
                "next_check_label": next_label,
                "version_label": f"v{APP_VERSION}",
                "update_status": self._update_status,
                "update_available": self._update_available,
                "update_version": self._update_version,
                "update_message": self._update_message,
                "update_release_url": self._update_release_url,
                "update_can_self_install": can_self_install,
                "update_busy": self._update_busy,
            }

    def set_wow_folder(self, chosen_path: Path | str) -> Dict[str, Any]:
        target = normalize_selected_addons_dir(chosen_path)
        self.out_dir = target
        self._error_text = ""
        self._persist_config()
        self._hydrate_existing_state()
        return self._notify()

    def toggle_auto_sync(self) -> Dict[str, Any]:
        self.auto_sync = not self.auto_sync
        if self.auto_sync and self._next_check_at is None:
            self._next_check_at = time.time() + self.interval_minutes * 60
        elif not self.auto_sync:
            self._next_check_at = None
        self._persist_config()
        return self._notify()

    def toggle_autostart(self) -> Dict[str, Any]:
        try:
            cur = bool(self._autostart_checker())
            self._autostart_setter(not cur)
        except Exception as exc:
            self._error_text = _friendly_error_message(exc)
        return self._notify()

    def sync_once(self, force: bool = False) -> Dict[str, Any]:
        if self.out_dir is None:
            return self._notify()
        if not self._lock.acquire(blocking=False):
            return self.get_state()
        try:
            with self._state_lock:
                self._busy = True
                self._error_text = ""
                self._cleaned_waiting = False
            self._notify()

            ensure_companion_addon_files(self.out_dir)
            catalog_path = resolve_default_catalog_path(self.out_dir.parent)
            sync_params = inspect.signature(self._sync_fn).parameters
            if "db" in sync_params:
                with SnapshotDB(self.db_path) as db:
                    res = self._sync_fn(
                        db=db,
                        repo=self.repo,
                        tag=self.tag,
                        out_dir=self.out_dir,
                        catalog_path=catalog_path,
                        force=force,
                        retention_days=self.retention_days,
                        max_export_bytes=self.max_export_bytes,
                    )
            else:
                res = self._sync_fn(
                    out_dir=self.out_dir,
                    state_path=self._state_path,
                    repo=self.repo,
                    tag=self.tag,
                    force=force,
                    interval_minutes=self.interval_minutes,
                )
                self._remove_legacy_db_files()

            lua_file = self.out_dir / "SnapshotData.lua"
            rc = int(res.get("realm_count") or 0)
            if rc > 0:
                self._realm_count = rc
            elif self._realm_count <= 0:
                self._realm_count = self._count_realms_from_state_or_lua(lua_file)

            now_val = time.time()
            self._last_checked_at = now_val
            self._last_not_modified = bool(res.get("not_modified"))
            dl_bytes = int(res.get("bytes_downloaded") or 0)
            self._last_download_human = "0 KB (up to date)" if dl_bytes == 0 else format_bytes_decimal(dl_bytes)
            db_bytes = self._measure_db_bytes()
            self._db_human = format_bytes_decimal(db_bytes) if db_bytes > 0 else "0 KB"
            if is_snapshot_lua_populated(lua_file):
                st = lua_file.stat()
                self._export_human = format_bytes_decimal(st.st_size)
                if not res.get("not_modified") or self._last_data_at is None:
                    self._last_data_at = st.st_mtime
            if self.auto_sync:
                self._next_check_at = now_val + self.interval_minutes * 60
        except Exception as exc:
            self._error_text = _friendly_error_message(exc)
        finally:
            with self._state_lock:
                self._busy = False
            self._lock.release()
        return self._notify()

    def cleanup_database(self) -> Dict[str, Any]:
        """Clear SnapshotData.lua price data and legacy DB files while keeping the add-on intact."""
        if not self._lock.acquire(blocking=False):
            return self.get_state()
        try:
            with self._state_lock:
                self._busy = True
                self._error_text = ""
            self._notify()

            self._remove_legacy_db_files()
            try:
                self._state_path.unlink(missing_ok=True)
            except OSError:
                pass

            if (
                self.out_dir is not None
                and self.out_dir.name.lower() == "merchantmaster_snapshots"
            ):
                clear_snapshot_lua_data(self.out_dir)

            self._last_checked_at = None
            self._last_data_at = None
            self._next_check_at = None
            self._last_not_modified = False
            self._last_download_human = "0 KB"
            self._export_human = "0 KB"
            self._db_human = "0 KB"
            self._realm_count = 0
            self._cleaned_waiting = True
        except Exception as exc:
            self._error_text = _friendly_error_message(exc)
        finally:
            with self._state_lock:
                self._busy = False
            self._lock.release()
        return self._notify()

    def _run_update_check_locked(self, manual: bool = False) -> Dict[str, Any]:
        if manual:
            with self._state_lock:
                self._update_busy = True
                self._update_status = "checking"
                self._update_message = "Checking for updates..."
            self._notify()

        res = self._update_check_fn(current_version=APP_VERSION, repo=APP_RELEASE_REPO)
        now_val = time.time()
        with self._state_lock:
            self._update_busy = False
            self._update_last_checked_at = now_val
            if not res.get("ok"):
                if manual or self._update_available:
                    self._update_status = "error" if not self._update_available else "available"
                    if not self._update_available:
                        self._update_message = "Could not check GitHub for updates."
                return res

            rel_url = str(res.get("release_url") or self._update_release_url).strip()
            self._update_release_url = rel_url
            if res.get("update_available"):
                ver = str(res.get("latest_version") or "").strip()
                self._update_status = "available"
                self._update_available = True
                self._update_version = ver
                self._update_asset = res.get("asset")
                self._update_message = f"Update v{ver} ready to install"
            else:
                self._update_available = False
                self._update_version = ""
                self._update_asset = None
                if manual:
                    self._update_status = "up_to_date"
                    self._update_message = f"Up to date (v{APP_VERSION})"
                else:
                    self._update_status = "idle"
                    self._update_message = ""
        return res

    def check_for_updates(self, manual: bool = False) -> Dict[str, Any]:
        """Check GitHub Releases for a newer MerchantMasterSync version."""
        if not self._update_lock.acquire(blocking=False):
            return self.get_state()
        try:
            self._run_update_check_locked(manual=manual)
        except Exception:
            with self._state_lock:
                self._update_busy = False
                if manual:
                    self._update_status = "error"
                    self._update_message = "Could not check GitHub for updates."
        finally:
            self._update_lock.release()
        return self._notify()

    def dismiss_update_notice(self) -> Dict[str, Any]:
        """Clear non-blocking update status banners like up_to_date/error."""
        with self._state_lock:
            if not self._update_busy and not self._update_available:
                self._update_status = "idle"
                self._update_message = ""
        return self._notify()

    def install_update(
        self,
        on_ready_to_quit: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Download, verify, and schedule replacement + relaunch of frozen MerchantMasterSync."""
        if not self._update_lock.acquire(blocking=False):
            return self.get_state()
        try:
            with self._state_lock:
                asset = self._update_asset
                latest_ver = self._update_version
                rel_url = self._update_release_url
            if not self._update_available or not asset:
                check_res = self._run_update_check_locked(manual=True)
                if not check_res.get("ok"):
                    return self._notify()
                with self._state_lock:
                    asset = self._update_asset
                    latest_ver = self._update_version
                    rel_url = self._update_release_url
                    if not self._update_available:
                        return self._notify()

            target = self._update_target_fn()
            if target is None or not isinstance(asset, dict) or not asset.get("url"):
                try:
                    if rel_url.startswith(f"https://github.com/{APP_RELEASE_REPO}/"):
                        self._open_url_fn(rel_url)
                except Exception:
                    pass
                with self._state_lock:
                    self._update_busy = False
                    self._update_status = "available"
                    self._update_message = f"Opened v{latest_ver or 'latest'} release page in browser"
                return self._notify()

            staged_path = target.parent / f".{target.name}.update.tmp"
            last_pct = {"val": -1, "ts": 0.0}

            def _on_progress(downloaded: int, total: int) -> None:
                now_t = time.monotonic()
                if total > 0:
                    pct = min(100, int((downloaded * 100) / total))
                    if pct != last_pct["val"] and (pct in (0, 100) or pct - last_pct["val"] >= 5 or now_t - last_pct["ts"] >= 0.25):
                        last_pct["val"] = pct
                        last_pct["ts"] = now_t
                        with self._state_lock:
                            self._update_message = f"Downloading v{latest_ver}... {pct}%"
                        self._notify()
                elif now_t - last_pct["ts"] >= 0.35:
                    last_pct["ts"] = now_t
                    with self._state_lock:
                        self._update_message = f"Downloading v{latest_ver}... {format_bytes_decimal(downloaded)}"
                    self._notify()

            with self._state_lock:
                self._update_busy = True
                self._update_status = "downloading"
                self._update_message = f"Downloading v{latest_ver}..."
            self._notify()

            self._update_download_fn(
                str(asset["url"]),
                staged_path,
                expected_sha256=asset.get("sha256"),
                expected_size=asset.get("size"),
                on_progress=_on_progress,
            )

            with self._state_lock:
                self._update_status = "installing"
                self._update_message = f"Installing v{latest_ver} & restarting..."
            self._notify()

            self.stop()
            scheduled = bool(self._update_schedule_fn(target, staged_path))
            if not scheduled:
                raise RuntimeError("Could not start update helper.")
            with self._state_lock:
                self._update_busy = False
            if on_ready_to_quit is not None:
                on_ready_to_quit()
        except Exception as exc:
            with self._state_lock:
                self._update_busy = False
                self._update_status = "error"
                msg = str(exc or "").strip()
                self._update_message = msg if len(msg) <= 96 else "Update download failed. Click Update to retry."
        finally:
            self._update_lock.release()
        return self._notify()

    def start_background_loop(self, sync_immediately: bool = True) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return

        def _startup_update_check() -> None:
            if not self._stop_event.wait(2.0):
                self.check_for_updates(manual=False)

        threading.Thread(target=_startup_update_check, daemon=True, name="mm-update-init").start()

        def _loop() -> None:
            if (
                sync_immediately
                and self.out_dir is not None
                and not self._cleaned_waiting
                and not self._stop_event.is_set()
            ):
                self.sync_once(force=False)
            while not self._stop_event.wait(30.0):
                if (
                    self._update_last_checked_at is None
                    or (time.time() - self._update_last_checked_at) >= UPDATE_CHECK_INTERVAL_SECONDS
                ):
                    self.check_for_updates(manual=False)
                if not self.auto_sync or self.out_dir is None or self._cleaned_waiting:
                    continue
                if self._next_check_at is None or time.time() >= self._next_check_at:
                    self.sync_once(force=False)

        self._worker_thread = threading.Thread(target=_loop, daemon=True, name="mm-sync-loop")
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def uninstall(
        self,
        remove_database: bool = False,
        recycle_self_fn: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """Turn off login autostart, optionally delete Sync pack folder, and trash self."""
        self.stop()
        try:
            self._autostart_setter(False)
        except Exception:
            pass
        if remove_database:
            self._remove_legacy_db_files()
            try:
                self._state_path.unlink(missing_ok=True)
            except OSError:
                pass
            if (
                self.out_dir is not None
                and self.out_dir.name.lower() == "merchantmaster_snapshots"
                and self.out_dir.exists()
            ):
                shutil.rmtree(self.out_dir)
            self._last_checked_at = None
            self._last_data_at = None
            self._next_check_at = None
            self._last_not_modified = False
            self._last_download_human = "0 KB"
            self._export_human = "0 KB"
            self._db_human = "0 KB"
            self._realm_count = 0
            self._cleaned_waiting = False

        if recycle_self_fn is not None:
            scheduled = bool(recycle_self_fn())
        else:
            target = resolve_self_recycle_target()
            scheduled = schedule_self_recycle(target) if target is not None else False

        return {
            "ok": True,
            "autostart_disabled": True,
            "database_removed": bool(remove_database),
            "self_recycle_scheduled": scheduled,
        }


class _BridgeApi:
    """Exposed to pywebview JS as window.pywebview.api."""

    def __init__(
        self,
        controller: SyncAppController,
        pick_folder_fn: Callable[[], Optional[str]],
        uninstall_fn: Optional[Callable[[bool], Dict[str, Any]]] = None,
        install_update_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self._ctrl = controller
        self._pick_folder = pick_folder_fn
        self._uninstall_fn = uninstall_fn
        self._install_update_fn = install_update_fn

    def get_state(self) -> Dict[str, Any]:
        return self._ctrl.get_state()

    def sync_now(self) -> Dict[str, Any]:
        threading.Thread(target=self._ctrl.sync_once, kwargs={"force": False}, daemon=True).start()
        return self._ctrl.get_state()

    def force_rebuild(self) -> Dict[str, Any]:
        threading.Thread(target=self._ctrl.sync_once, kwargs={"force": True}, daemon=True).start()
        return self._ctrl.get_state()

    def cleanup_database(self) -> Dict[str, Any]:
        threading.Thread(target=self._ctrl.cleanup_database, daemon=True).start()
        return self._ctrl.get_state()

    def uninstall_app(self, remove_database: bool = False) -> Dict[str, Any]:
        if self._uninstall_fn is not None:
            return self._uninstall_fn(bool(remove_database))
        return self._ctrl.uninstall(remove_database=bool(remove_database))

    def toggle_auto_sync(self) -> Dict[str, Any]:
        return self._ctrl.toggle_auto_sync()

    def toggle_autostart(self) -> Dict[str, Any]:
        return self._ctrl.toggle_autostart()

    def choose_wow_folder(self) -> Dict[str, Any]:
        picked = self._pick_folder()
        if picked:
            self._ctrl.set_wow_folder(picked)
            threading.Thread(target=self._ctrl.sync_once, kwargs={"force": False}, daemon=True).start()
        return self._ctrl.get_state()

    def check_for_updates(self) -> Dict[str, Any]:
        threading.Thread(target=self._ctrl.check_for_updates, kwargs={"manual": True}, daemon=True).start()
        return self._ctrl.get_state()

    def dismiss_update_notice(self) -> Dict[str, Any]:
        return self._ctrl.dismiss_update_notice()

    def install_update(self) -> Dict[str, Any]:
        if self._install_update_fn is not None:
            threading.Thread(target=self._install_update_fn, daemon=True).start()
        else:
            threading.Thread(target=self._ctrl.install_update, daemon=True).start()
        return self._ctrl.get_state()


def _render_tray_icon(status: str) -> Any:
    from PIL import Image, ImageDraw  # type: ignore[import-untyped]

    color_map = {
        "in_sync": (48, 209, 88, 255),
        "syncing": (10, 132, 255, 255),
        "setup": (255, 159, 10, 255),
        "error": (255, 69, 58, 255),
    }
    fill = color_map.get(status, color_map["in_sync"])
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([4, 4, 59, 59], radius=16, fill=(20, 22, 26, 255), outline=(fill[0], fill[1], fill[2], 190), width=3)
    draw.ellipse([18, 18, 45, 45], fill=fill)
    return img


def _signal_existing_instance(port_file: Path) -> bool:
    if not port_file.is_file():
        return False
    try:
        port = int(port_file.read_text(encoding="utf-8").strip())
        if port <= 0 or port > 65535:
            return False
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            sock.sendall(b"SHOW\n")
        return True
    except OSError:
        return False


def _run_desktop_gui(args: argparse.Namespace) -> int:
    import pystray  # type: ignore[import-untyped]
    import webview  # type: ignore[import-untyped]

    ctrl = SyncAppController(
        db_path=args.db,
        out_dir=args.out_dir,
    )
    port_file = ctrl.db_path.parent / ".merchantmastersync.port"
    if not args.minimized and _signal_existing_instance(port_file):
        return 0

    ui_file = _desktop_ui_path()
    window_holder: Dict[str, Any] = {"win": None, "quitting": False, "tray": None}

    def _pick_folder() -> Optional[str]:
        win = window_holder.get("win")
        if win is None:
            return None
        chosen = win.create_file_dialog(webview.FOLDER_DIALOG)
        if chosen and len(chosen) > 0:
            return str(chosen[0])
        return None

    def _quit_app(*_args: Any) -> None:
        window_holder["quitting"] = True
        ctrl.stop()
        try:
            port_file.unlink(missing_ok=True)
        except OSError:
            pass
        tray = window_holder.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        win = window_holder.get("win")
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _do_uninstall(remove_database: bool) -> Dict[str, Any]:
        res = ctrl.uninstall(remove_database=bool(remove_database))
        threading.Timer(0.25, _quit_app).start()
        return res

    def _do_install_update() -> Dict[str, Any]:
        return ctrl.install_update(on_ready_to_quit=lambda: threading.Timer(0.25, _quit_app).start())

    api = _BridgeApi(
        ctrl,
        _pick_folder,
        uninstall_fn=_do_uninstall,
        install_update_fn=_do_install_update,
    )

    def _on_state_change(st: Dict[str, Any]) -> None:
        tray = window_holder.get("tray")
        if tray is not None:
            try:
                tray.icon = _render_tray_icon(str(st.get("status") or "in_sync"))
                tray.title = f"{APP_NAME} - {st.get('title') or ''}"
            except Exception:
                pass

    ctrl._on_state_change = _on_state_change

    def _show_window(*_args: Any) -> None:
        win = window_holder.get("win")
        if win is not None:
            try:
                win.show()
                win.restore()
            except Exception:
                pass

    # Single-instance IPC listener
    def _ipc_server() -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            port = srv.getsockname()[1]
            port_file.parent.mkdir(parents=True, exist_ok=True)
            port_file.write_text(str(port), encoding="utf-8")
            srv.settimeout(1.0)
            while not ctrl._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                    with conn:
                        data = conn.recv(32)
                        if b"SHOW" in data:
                            _show_window()
                except socket.timeout:
                    continue
                except OSError:
                    break
            srv.close()
        except OSError:
            pass

    threading.Thread(target=_ipc_server, daemon=True, name="mm-ipc").start()

    win = webview.create_window(
        title=APP_NAME,
        url=ui_file.as_uri(),
        js_api=api,
        width=500,
        height=692,
        resizable=False,
        background_color="#111215",
        hidden=bool(args.minimized),
    )
    window_holder["win"] = win

    def _on_closing() -> bool:
        if window_holder["quitting"]:
            return True
        try:
            win.hide()
        except Exception:
            pass
        return False

    win.events.closing += _on_closing

    menu = pystray.Menu(
        pystray.MenuItem(f"Open {APP_NAME}", _show_window, default=True),
        pystray.MenuItem("Sync Now", lambda *_: threading.Thread(target=ctrl.sync_once, daemon=True).start()),
        pystray.MenuItem("Check for Updates", lambda *_: threading.Thread(target=ctrl.check_for_updates, kwargs={"manual": True}, daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _quit_app),
    )
    tray = pystray.Icon(
        APP_NAME,
        _render_tray_icon(ctrl.get_state().get("status", "in_sync")),
        APP_NAME,
        menu,
    )
    window_holder["tray"] = tray
    threading.Thread(target=tray.run, daemon=True, name="mm-tray").start()

    ctrl.start_background_loop(sync_immediately=True)
    webview.start(debug=False)
    _quit_app()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} Portable Sync App")
    parser.add_argument("--version", action="store_true", help="Print app version and exit")
    parser.add_argument("--minimized", action="store_true", help="Start hidden in the system tray")
    parser.add_argument("--check-only", action="store_true", help="Print current sync status JSON and exit")
    parser.add_argument("--db", default=None, help="Override SQLite DB path")
    parser.add_argument("--out-dir", default=None, help="Override WoW AddOns output folder")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        if sys.stdout is not None:
            print(f"{APP_NAME} {APP_VERSION}")
        return 0
    if args.check_only:
        import json

        ctrl = SyncAppController(db_path=args.db, out_dir=args.out_dir)
        if sys.stdout is not None:
            print(json.dumps(ctrl.get_state(), indent=2))
        return 0
    return _run_desktop_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
