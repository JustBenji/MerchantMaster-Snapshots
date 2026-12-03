"""Local Tkinter Setup & Runner Console for MerchantMaster Snapshot Builder."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import webbrowser

from .blizzard_poller import discover_blizzard_houses
from .config import (
    DEFAULT_BLIZZARD_REGION,
    DEFAULT_CATALOG_PATH,
    DEFAULT_GITHUB_REPO,
    DEFAULT_GITHUB_TAG,
    FOREVER_HOUSE_PRESET_LOWER,
    FOREVER_HOUSE_PRESETS,
    MAX_EXPORT_BYTES,
    RETENTION_DAYS,
    SYNC_MODE_BLIZZARD,
    SYNC_MODE_GITHUB,
    SYNC_MODE_PUBLISHER,
    VALID_SYNC_MODES,
    clear_blizzard_house_map,
    default_house_map_path,
    default_runner_config_path,
    format_bytes_decimal,
    has_blizzard_credentials,
    load_blizzard_house_map,
    load_runner_config,
    normalize_snapshots_out_dir,
    resolve_default_catalog_path,
    resolve_default_db_path,
    resolve_default_out_dir,
    save_blizzard_house_map_entry,
    save_runner_config,
    set_blizzard_credentials,
    validate_github_repo,
    validate_github_tag,
)
from .db import SnapshotDB
from .lua_exporter import export_snapshot_lua
from .scheduler import DEFAULT_INTERVAL_MINUTES, install_task, task_status

_INITIAL_CATALOG_PATH = DEFAULT_CATALOG_PATH
DEFAULT_SYNC_MODE = SYNC_MODE_BLIZZARD
SYNC_MODE_OPTIONS: Tuple[Tuple[str, str], ...] = (
    (SYNC_MODE_GITHUB, "GitHub Community Sync (V2 - No API Key)"),
    (SYNC_MODE_BLIZZARD, "Direct Battle.net API"),
    (SYNC_MODE_PUBLISHER, "Publisher (Blizzard + GitHub Release)"),
)
_SYNC_MODE_TO_LABEL: Dict[str, str] = {key: label for key, label in SYNC_MODE_OPTIONS}
_LABEL_TO_SYNC_MODE: Dict[str, str] = {label: key for key, label in SYNC_MODE_OPTIONS}
BLIZZARD_PORTAL_URL = "https://develop.battle.net/access/clients"
_ACTIVATION_DISCLAIMER = (
    "Note: newly created Battle.net keys can take up to 10 minutes to activate "
    "(and Blizzard's developer portal occasionally returns Error 500 during client "
    "creation if a name is already taken or busy)."
)
_DEMO_SUCCESS_BANNER = (
    "Snapshot is set up correctly! Pulled 4,812 items across 1 house(s) "
    "and wrote SnapshotData.lua (412,680 bytes). Type /reload in WoW."
)


def resolve_sync_mode(raw: Optional[str]) -> str:
    """Resolve a sync mode key or GUI dropdown label to a canonical sync_mode value."""
    text = str(raw or "").strip()
    if not text:
        return DEFAULT_SYNC_MODE
    if text in _LABEL_TO_SYNC_MODE:
        return _LABEL_TO_SYNC_MODE[text]
    lower = text.lower()
    if lower in VALID_SYNC_MODES:
        return lower
    for label, key in _LABEL_TO_SYNC_MODE.items():
        if label.lower() == lower:
            return key
    raise ValueError(
        f"Invalid sync_mode {raw!r}; expected one of {', '.join(VALID_SYNC_MODES)}"
    )


def _schedule_section_title(platform: Optional[str] = None) -> str:
    """Return Section 3 title naming the OS background scheduler explicitly."""
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return "3. Background Schedule (Windows Task Scheduler) & Storage Paths"
    if plat == "darwin":
        return "3. Background Schedule (macOS launchd agent) & Storage Paths"
    return "3. Background Schedule (Linux systemd user timer) & Storage Paths"


def format_post_sync_summary(
    rc: int,
    db_path: Path | str,
    out_dir: Path | str,
) -> str:
    """Build a plain-English post-sync log line using decimal B/KB/MB/GB sizes."""
    code = int(rc)
    if code != 0:
        return (
            f"[sync] FAILED (exit={code}) -- check sync.log or settings above for details"
        )
    db_file = Path(db_path)
    out_path = Path(out_dir)
    db_bytes = 0
    total_rows = 0
    if db_file.is_file():
        try:
            db_bytes = int(db_file.stat().st_size)
        except OSError:
            db_bytes = 0
        try:
            with SnapshotDB(db_file) as db:
                row = db.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()
                total_rows = int(row[0]) if row else 0
        except Exception:
            total_rows = 0
    lua_file = out_path / "SnapshotData.lua"
    lua_size_str = "not generated"
    if lua_file.is_file():
        try:
            lua_size_str = format_bytes_decimal(int(lua_file.stat().st_size))
        except OSError:
            lua_size_str = "unknown"
    db_size_str = format_bytes_decimal(db_bytes)
    return (
        f"[sync] OK (exit=0) | DB: {db_size_str} ({total_rows:,} rows) | "
        f"SnapshotData.lua: {lua_size_str} -- type /reload in WoW"
    )


def _effective_catalog_path() -> Path:
    if DEFAULT_CATALOG_PATH != _INITIAL_CATALOG_PATH:
        return Path(DEFAULT_CATALOG_PATH)
    return resolve_default_catalog_path()


def parse_house_spec(spec: str) -> Tuple[int, int, str]:
    """Parse '<ruleset>:<house>=<Economy>' or a Forever preset like 'Normal-Horde'."""
    text = str(spec or "").strip()
    if not text:
        raise ValueError("House specification cannot be empty")
    if "(" in text and text.endswith(")") and "=" not in text:
        # Support dropdown label format e.g. 'Normal-Horde (2:114)'
        name_part, coord_part = text[:-1].rsplit("(", 1)
        if ":" in coord_part:
            text = f"{coord_part.strip()}={name_part.strip()}"
    preset = FOREVER_HOUSE_PRESET_LOWER.get(text.lower())
    if preset is not None:
        econ_name, rid, hid = preset
        return rid, hid, econ_name
    if "=" not in text or ":" not in text.split("=", 1)[0]:
        raise ValueError(
            f"Invalid house spec {spec!r}; expected '<rulesetId>:<houseId>=<Economy>' or preset like 'Normal-Horde'"
        )
    lhs, econ = text.split("=", 1)
    rs_s, h_s = lhs.split(":", 1)
    rid = int(rs_s.strip())
    hid = int(h_s.strip())
    econ_clean = econ.strip()
    if rid <= 0 or hid <= 0 or not econ_clean:
        raise ValueError(
            f"Invalid house spec {spec!r}; positive IDs and non-empty Economy required"
        )
    return rid, hid, econ_clean


def format_house_map_entries(house_map: Dict[Any, str]) -> List[str]:
    """Format house_map dict into sorted '<ruleset>:<house>=<Economy>' strings."""
    items: List[str] = []
    for k, econ in sorted(
        house_map.items(),
        key=lambda kv: (0, kv[0][0], kv[0][1])
        if isinstance(kv[0], tuple)
        else (1, int(kv[0]), 0),
    ):
        k_txt = f"{k[0]}:{k[1]}" if isinstance(k, tuple) else str(k)
        items.append(f"{k_txt}={econ}")
    return items


def build_gui_state(
    runner_config_path: Optional[Path] = None,
    house_map_path: Optional[Path] = None,
    skip_task_status: bool = False,
) -> Dict[str, Any]:
    """Assemble current non-secret configuration and live database summary."""
    cfg = load_runner_config(runner_config_path)
    hmap = load_blizzard_house_map(
        default_path=house_map_path or default_house_map_path()
    )
    db_path = Path(str(cfg.get("db_path") or resolve_default_db_path()))
    out_dir = Path(str(cfg.get("out_dir") or resolve_default_out_dir()))
    creds = has_blizzard_credentials()
    ts_info = {} if skip_task_status else task_status()

    db_info: Dict[str, Any] = {"exists": db_path.is_file(), "db_path": str(db_path)}
    if db_path.is_file():
        try:
            with SnapshotDB(db_path) as db:
                telem = db.get_system_telemetry()
                db_info.update(
                    {
                        "db_bytes": telem["db_bytes"],
                        "table_count": len(telem["tables"]),
                        "total_runs": telem["total_runs"],
                        "blizzard_runs": telem["blizzard_runs"],
                        "error_runs": telem["error_runs"],
                        "last_error": telem["last_error"],
                    }
                )
        except Exception as exc:
            db_info["error"] = str(exc)

    return {
        "region": str(
            os.environ.get("BLIZZARD_REGION", "").strip().lower()
            or cfg.get("region")
            or DEFAULT_BLIZZARD_REGION
        ),
        "source": "blizzard",
        "sync_mode": str(cfg.get("sync_mode") or DEFAULT_SYNC_MODE),
        "github_repo": str(cfg.get("github_repo") or DEFAULT_GITHUB_REPO),
        "github_tag": str(cfg.get("github_tag") or DEFAULT_GITHUB_TAG),
        "interval_minutes": int(
            cfg.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES
        ),
        "retention_days": int(cfg.get("retention_days") or RETENTION_DAYS),
        "max_export_mb": max(
            1, int(round(int(cfg.get("max_export_bytes") or MAX_EXPORT_BYTES) / (1024 * 1024)))
        ),
        "db_path": str(db_path),
        "out_dir": str(out_dir),
        "houses": format_house_map_entries(hmap),
        "creds": creds,
        "task": ts_info,
        "db_info": db_info,
        "presets": [f"{name} ({rid}:{hid})" for name, rid, hid in FOREVER_HOUSE_PRESETS],
    }


def apply_gui_values(
    values: Dict[str, Any],
    runner_config_path: Optional[Path] = None,
    house_map_path: Optional[Path] = None,
    apply_task: bool = False,
) -> Dict[str, Any]:
    """Validate and persist GUI/CLI configuration changes safely."""
    existing = load_runner_config(runner_config_path)
    new_cfg: Dict[str, Any] = dict(existing)

    if values.get("region"):
        new_cfg["region"] = str(values["region"]).strip().lower()
    if values.get("source"):
        new_cfg["source"] = "blizzard"
    if values.get("sync_mode") is not None and str(values.get("sync_mode")).strip():
        new_cfg["sync_mode"] = resolve_sync_mode(str(values["sync_mode"]))
    if values.get("github_repo") is not None and str(values.get("github_repo")).strip():
        new_cfg["github_repo"] = validate_github_repo(str(values["github_repo"]))
    if values.get("github_tag") is not None and str(values.get("github_tag")).strip():
        new_cfg["github_tag"] = validate_github_tag(str(values["github_tag"]))
    if values.get("interval_minutes") is not None:
        new_cfg["interval_minutes"] = int(values["interval_minutes"])
    if values.get("retention_days") is not None:
        new_cfg["retention_days"] = int(values["retention_days"])
    if values.get("max_export_mb") is not None:
        new_cfg["max_export_bytes"] = int(values["max_export_mb"]) * 1024 * 1024
    if values.get("db_path"):
        new_cfg["db_path"] = str(values["db_path"]).strip()
    if values.get("out_dir"):
        normalized_out = normalize_snapshots_out_dir(str(values["out_dir"]).strip())
        new_cfg["out_dir"] = str(normalized_out)
        if normalized_out.name.lower() == "merchantmaster_snapshots" and not values.get("addons_dir"):
            new_cfg["addons_dir"] = str(normalized_out.parent)
    if values.get("addons_dir"):
        new_cfg["addons_dir"] = str(Path(str(values["addons_dir"]).strip()))

    cfg_path = save_runner_config(new_cfg, path=runner_config_path)
    saved_cfg = load_runner_config(cfg_path)

    hmap_target = house_map_path or default_house_map_path()
    if "houses" in values and values["houses"] is not None:
        clear_blizzard_house_map(hmap_target)
        for spec in values["houses"]:
            rid, hid, econ = parse_house_spec(spec)
            save_blizzard_house_map_entry(rid, hid, econ, path=hmap_target)

    creds_saved = False
    cid = str(values.get("client_id") or "").strip()
    csec = str(values.get("client_secret") or "").strip()
    if cid or csec:
        creds_saved = set_blizzard_credentials(
            client_id=cid or None,
            client_secret=csec or None,
        )

    task_result: Optional[Dict[str, Any]] = None
    if apply_task:
        interval = int(saved_cfg.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES)
        effective_mode = str(saved_cfg.get("sync_mode") or DEFAULT_SYNC_MODE)
        src = (
            effective_mode
            if effective_mode in VALID_SYNC_MODES
            else str(saved_cfg.get("source") or "blizzard")
        )
        raw_repo = str(saved_cfg.get("github_repo") or "").strip()
        raw_tag = str(saved_cfg.get("github_tag") or "").strip()
        task_repo = raw_repo if (raw_repo and raw_repo != DEFAULT_GITHUB_REPO) else None
        task_tag = raw_tag if (raw_tag and raw_tag != DEFAULT_GITHUB_TAG) else None
        db_arg = saved_cfg.get("db_path")
        out_arg = saved_cfg.get("out_dir")
        task_result = install_task(
            source=src,
            db_path=str(db_arg) if db_arg else None,
            out_dir=str(out_arg) if out_arg else None,
            interval_minutes=interval,
            repo=task_repo,
            tag=task_tag,
        )

    return {
        "ok": True,
        "config_path": str(cfg_path),
        "house_map_path": str(hmap_target),
        "creds_updated": creds_saved,
        "creds": has_blizzard_credentials(),
        "config": saved_cfg,
        "task_result": task_result,
    }


def _credential_storage_label(platform: Optional[str] = None) -> str:
    """Return an OS-aware label describing where Blizzard API credentials are stored."""
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return "1. Blizzard API Credentials (Windows HKCU User Environment only)"
    if plat == "darwin":
        return "1. Blizzard API Credentials (owner-only ~/Library/Application Support/MerchantMaster/credentials.env)"
    return "1. Blizzard API Credentials (owner-only ~/.config/merchantmaster/credentials.env)"


def open_folder_in_file_manager(
    folder: Path | str,
    platform: Optional[str] = None,
) -> bool:
    """Open a local folder in the OS file manager (Explorer, Finder, or xdg-open)."""
    target = Path(folder)
    if not target.is_dir():
        return False
    plat = platform if platform is not None else sys.platform
    try:
        if plat == "win32" and hasattr(os, "startfile"):
            os.startfile(str(target))
            return True
        if plat == "darwin":
            subprocess.Popen(["open", str(target)])
            return True
        subprocess.Popen(["xdg-open", str(target)])
        return True
    except OSError:
        return False


def verify_first_pull(
    region: str,
    db_path: Path | str,
    out_dir: Path | str,
    houses: Optional[Sequence[str]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
    discover_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    sync_fn: Optional[Callable[[argparse.Namespace], int]] = None,
) -> Dict[str, Any]:
    """Verify Blizzard API credentials, run a forced first pull, and confirm DB + SnapshotData.lua."""
    def _log(msg: str) -> None:
        if log_fn is not None:
            log_fn(msg)

    creds = has_blizzard_credentials()
    if not creds.get("configured"):
        msg = "Enter and save your Blizzard Client ID and Client Secret first."
        _log(f"[verify] {msg}")
        return {
            "ok": False,
            "stage": "creds",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }

    discover = discover_fn if discover_fn is not None else discover_blizzard_houses
    _log(f"[verify] checking Battle.net API credentials ({region})...")
    try:
        info = discover(region=region)
    except Exception as exc:
        msg = f"Battle.net API check failed ({exc}). {_ACTIVATION_DISCLAIMER}"
        _log(f"[verify] auth error: {exc}")
        return {
            "ok": False,
            "stage": "auth",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }

    if not isinstance(info, dict) or info.get("status") != "ok":
        reason = info.get("reason") if isinstance(info, dict) else "unexpected response"
        msg = f"Battle.net API check did not succeed ({reason}). {_ACTIVATION_DISCLAIMER}"
        _log(f"[verify] auth skipped: {reason}")
        return {
            "ok": False,
            "stage": "auth",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }

    _log(
        f"[verify] Battle.net API ok: namespace={info.get('namespace')} "
        f"rulesets={len(info.get('rulesets', []))}"
    )

    if sync_fn is None:
        from .__main__ import run_sync as _run_sync

        sync_runner: Callable[[argparse.Namespace], int] = _run_sync
    else:
        sync_runner = sync_fn

    db_file = Path(db_path)
    out_path = Path(out_dir)
    ns_args = argparse.Namespace(
        source="blizzard",
        db=str(db_file),
        out_dir=str(out_path),
        log_file=None,
        force=True,
        no_export=False,
    )
    _log("[verify] pulling first auction snapshot and writing SnapshotData.lua...")
    try:
        rc = int(sync_runner(ns_args))
    except Exception as exc:
        msg = f"First snapshot pull failed ({exc})."
        _log(f"[verify] sync error: {exc}")
        return {
            "ok": False,
            "stage": "sync",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }

    if rc != 0:
        msg = f"First snapshot pull failed (exit code {rc}). Check the log below for details."
        _log(f"[verify] {msg}")
        return {
            "ok": False,
            "stage": "sync",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }

    lua_path = out_path / "SnapshotData.lua"
    if not lua_path.is_file() or lua_path.stat().st_size <= 0:
        msg = f"Sync completed, but SnapshotData.lua was not written to {lua_path}."
        _log(f"[verify] {msg}")
        return {
            "ok": False,
            "stage": "export",
            "message": msg,
            "item_count": 0,
            "house_count": 0,
            "export_bytes": 0,
        }
    export_bytes = int(lua_path.stat().st_size)

    item_count = 0
    house_count = 0
    if db_file.is_file():
        with SnapshotDB(db_file) as db:
            st = db.get_status()
            economies = st.get("economies") or {}
            house_count = len(economies)
            item_count = sum(
                int(econ_info.get("latest_items") or 0)
                for econ_info in economies.values()
            )
            if item_count == 0:
                row = db.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()
                item_count = int(row[0]) if row else 0
            if house_count == 0 and item_count > 0:
                row = db.conn.execute(
                    "SELECT COUNT(DISTINCT economy_key) FROM snapshots"
                ).fetchone()
                house_count = int(row[0]) if row else 0

    if house_count == 0 and houses:
        house_count = len(list(houses))

    if item_count <= 0:
        msg = (
            "Sync completed, but no Auction House items were stored in the database. "
            "Confirm your Region and Forever Server selection above and try again."
        )
        _log(f"[verify] {msg}")
        return {
            "ok": False,
            "stage": "data",
            "message": msg,
            "item_count": 0,
            "house_count": house_count,
            "export_bytes": export_bytes,
        }

    msg = (
        f"Snapshot is set up correctly! Pulled {item_count} items across "
        f"{house_count} house(s) and wrote SnapshotData.lua ({export_bytes} bytes). "
        "Type /reload in WoW."
    )
    _log(f"[verify] {msg}")
    return {
        "ok": True,
        "stage": "ok",
        "message": msg,
        "item_count": item_count,
        "house_count": house_count,
        "export_bytes": export_bytes,
        "export_path": str(lua_path),
        "db_path": str(db_file),
    }


def _build_demo_gui_state() -> Dict[str, Any]:
    """Return 100% synthetic state for clean documentation screenshots (zero disk/env reads)."""
    return {
        "region": "eu",
        "source": "blizzard",
        "sync_mode": DEFAULT_SYNC_MODE,
        "github_repo": DEFAULT_GITHUB_REPO,
        "github_tag": DEFAULT_GITHUB_TAG,
        "interval_minutes": 15,
        "retention_days": 30,
        "max_export_mb": 32,
        "db_path": r"%LOCALAPPDATA%\MerchantMaster\snapshots.sqlite3",
        "out_dir": r"C:\Program Files (x86)\World of Warcraft\_forever_\Interface\AddOns\MerchantMaster_Snapshots",
        "houses": ["2:114=Normal-Horde"],
        "creds": {
            "configured": True,
            "has_client_id": True,
            "has_client_secret": True,
        },
        "task": {"installed": True, "enabled": True},
        "db_info": {
            "exists": True,
            "db_bytes": 1843200,
            "table_count": 11,
            "blizzard_runs": 1,
        },
        "presets": [f"{name} ({rid}:{hid})" for name, rid, hid in FOREVER_HOUSE_PRESETS],
    }


def build_setup_window(
    root: Any,
    state: Optional[Dict[str, Any]] = None,
    demo_mode: bool = False,
) -> Dict[str, Any]:
    """Populate the Tkinter Setup & Runner Console window on the given Tk root."""
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk

    if state is None:
        state = _build_demo_gui_state() if demo_mode else build_gui_state()

    root.title("MerchantMaster Setup & Runner Console")
    root.geometry("880x880")
    root.minsize(780, 780)

    msg_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()

    def enqueue_log(line: str) -> None:
        msg_queue.put(("log", str(line)))

    def enqueue_banner(kind: str, text: str) -> None:
        msg_queue.put(("banner", (kind, str(text))))

    pad = {"padx": 8, "pady": 4}
    main_frame = ttk.Frame(root, padding=10)
    main_frame.pack(fill="both", expand=True)

    base_font = tkfont.nametofont("TkDefaultFont")
    link_font = base_font.copy()
    link_font.configure(underline=True)
    italic_font = base_font.copy()
    italic_font.configure(slant="italic")
    banner_font = base_font.copy()
    banner_font.configure(weight="bold")

    # 1. Blizzard Credentials
    cred_box = ttk.LabelFrame(
        main_frame,
        text=_credential_storage_label("win32" if demo_mode else None),
        padding=8,
    )
    cred_box.pack(fill="x", **pad)

    if demo_mode:
        initial_cred_status = "Status: Configured (Ready to Test & Sync)"
    elif state["creds"]["configured"]:
        initial_cred_status = "Status: Configured"
    else:
        initial_cred_status = "Status: Not Set (enter Client ID & Secret below)"

    cred_status_var = tk.StringVar(value=initial_cred_status)
    ttk.Label(cred_box, textvariable=cred_status_var).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 4)
    )
    ttk.Button(
        cred_box,
        text="Get Free API Key...",
        command=lambda: webbrowser.open(BLIZZARD_PORTAL_URL),
    ).grid(row=0, column=2, sticky="e", pady=(0, 4))

    guide_bg = "#F4F6F9"
    guide_frame = tk.Frame(
        cred_box,
        bg=guide_bg,
        highlightthickness=1,
        highlightbackground="#D0D7DE",
        padx=8,
        pady=5,
    )
    guide_frame.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(0, 6))

    step1_row = tk.Frame(guide_frame, bg=guide_bg)
    step1_row.pack(fill="x", anchor="w")
    tk.Label(
        step1_row,
        text="Step 1: Open ",
        bg=guide_bg,
        fg="#1F2328",
        font=base_font,
        padx=0,
        bd=0,
    ).pack(side="left")
    portal_link = tk.Label(
        step1_row,
        text=BLIZZARD_PORTAL_URL,
        bg=guide_bg,
        fg="#0969DA",
        font=link_font,
        cursor="hand2",
        padx=0,
        bd=0,
    )
    portal_link.pack(side="left")
    portal_link.bind("<Button-1>", lambda _event: webbrowser.open(BLIZZARD_PORTAL_URL))
    tk.Label(
        step1_row,
        text=" and click + Create Client.",
        bg=guide_bg,
        fg="#1F2328",
        font=base_font,
        padx=0,
        bd=0,
    ).pack(side="left")

    tk.Label(
        guide_frame,
        text=(
            "Step 2: Enter a unique Client Name (e.g. MerchantMaster-YourName — shared names "
            "can cause a Battle.net 500 error), leave Redirect URLs & Service URL empty, "
            'tick "I do not have a service URL for this client.", describe Intended Use '
            "(e.g. Personal local market database), click Save."
        ),
        bg=guide_bg,
        fg="#1F2328",
        font=base_font,
        justify="left",
        anchor="w",
        wraplength=780,
    ).pack(fill="x", anchor="w", pady=(2, 0))

    tk.Label(
        guide_frame,
        text=(
            "Step 3: Copy Client ID and click Show Secret to copy Client Secret, paste below, "
            "pick your server, then click Test & First Pull."
        ),
        bg=guide_bg,
        fg="#1F2328",
        font=base_font,
        justify="left",
        anchor="w",
        wraplength=780,
    ).pack(fill="x", anchor="w", pady=(2, 0))

    tk.Label(
        guide_frame,
        text="Disclaimer: New Battle.net API keys can take up to 10 minutes to activate.",
        bg=guide_bg,
        fg="#57606A",
        font=italic_font,
        justify="left",
        anchor="w",
        wraplength=780,
    ).pack(fill="x", anchor="w", pady=(2, 0))

    ttk.Label(cred_box, text="Client ID (leave blank to keep):").grid(
        row=2, column=0, sticky="w"
    )
    cid_var = tk.StringVar(value="************************" if demo_mode else "")
    ttk.Entry(cred_box, textvariable=cid_var, show="*", width=42).grid(
        row=2, column=1, columnspan=2, sticky="ew", padx=6
    )

    ttk.Label(cred_box, text="Client Secret (leave blank to keep):").grid(
        row=3, column=0, sticky="w", pady=(4, 0)
    )
    csec_var = tk.StringVar(value="************************" if demo_mode else "")
    ttk.Entry(cred_box, textvariable=csec_var, show="*", width=42).grid(
        row=3, column=1, columnspan=2, sticky="ew", padx=6, pady=(4, 0)
    )
    cred_box.columnconfigure(1, weight=1)

    # 2. Region & Server
    srv_box = ttk.LabelFrame(
        main_frame, text="2. Region & Auction House Server", padding=8
    )
    srv_box.pack(fill="x", **pad)

    ttk.Label(srv_box, text="Region:").grid(row=0, column=0, sticky="w")
    region_var = tk.StringVar(value=state["region"])
    ttk.Combobox(
        srv_box,
        textvariable=region_var,
        values=("eu", "us", "kr", "tw"),
        state="readonly",
        width=10,
    ).grid(row=0, column=1, sticky="w", padx=6)

    ttk.Label(srv_box, text="Forever Preset:").grid(row=0, column=2, sticky="w", padx=(12, 0))
    default_preset = state["presets"][0]
    if demo_mode:
        for preset_label in state["presets"]:
            if preset_label == "Normal-Horde (2:114)":
                default_preset = preset_label
                break
    preset_var = tk.StringVar(value=default_preset)
    ttk.Combobox(
        srv_box,
        textvariable=preset_var,
        values=state["presets"],
        state="readonly",
        width=26,
    ).grid(row=0, column=3, sticky="w", padx=6)

    houses_list = tk.Listbox(srv_box, height=3)
    houses_list.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(5, 0))
    for entry in state["houses"]:
        houses_list.insert("end", entry)

    def add_preset_house() -> None:
        rid, hid, econ = parse_house_spec(preset_var.get())
        spec = f"{rid}:{hid}={econ}"
        existing_items = list(houses_list.get(0, "end"))
        if spec not in existing_items:
            houses_list.insert("end", spec)

    def remove_selected_house() -> None:
        sel = houses_list.curselection()
        for idx in reversed(sel):
            houses_list.delete(idx)

    btn_col = ttk.Frame(srv_box)
    btn_col.grid(row=1, column=3, sticky="nw", padx=6, pady=(5, 0))
    ttk.Button(btn_col, text="Add Server", command=add_preset_house, width=19).pack(
        pady=(0, 4)
    )
    ttk.Button(btn_col, text="Remove Selected", command=remove_selected_house, width=19).pack()

    custom_house_var = tk.StringVar()
    ttk.Label(srv_box, text="Custom (ruleset:house=Economy):").grid(
        row=2, column=0, sticky="w", pady=(5, 0)
    )
    ttk.Entry(srv_box, textvariable=custom_house_var, width=28).grid(
        row=2, column=1, columnspan=2, sticky="ew", padx=6, pady=(5, 0)
    )

    def add_custom_house() -> None:
        try:
            rid, hid, econ = parse_house_spec(custom_house_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid House", str(exc))
            return
        spec = f"{rid}:{hid}={econ}"
        if spec not in list(houses_list.get(0, "end")):
            houses_list.insert("end", spec)
        custom_house_var.set("")

    ttk.Button(srv_box, text="Add Custom", command=add_custom_house, width=19).grid(
        row=2, column=3, sticky="w", padx=6, pady=(5, 0)
    )
    srv_box.columnconfigure(2, weight=1)

    # 3. Background Schedule & Storage Paths (explicit OS background scheduler name)
    sto_box = ttk.LabelFrame(
        main_frame,
        text=_schedule_section_title("win32" if demo_mode else None),
        padding=8,
    )
    sto_box.pack(fill="x", **pad)

    ttk.Label(
        sto_box,
        text=(
            "Runs as an OS-scheduled background Python script (not an in-game WoW addon), "
            "writing SnapshotData.lua into AddOns/MerchantMaster_Snapshots."
        ),
        font=italic_font,
    ).grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 5))

    ttk.Label(sto_box, text="Sync Every (minutes):").grid(row=1, column=0, sticky="w")
    interval_var = tk.IntVar(value=state["interval_minutes"])
    ttk.Spinbox(sto_box, from_=1, to=1439, textvariable=interval_var, width=8).grid(
        row=1, column=1, sticky="w", padx=6
    )

    ttk.Label(sto_box, text="Retention (days):").grid(row=1, column=2, sticky="w", padx=(12, 0))
    retention_var = tk.IntVar(value=state["retention_days"])
    ttk.Spinbox(sto_box, from_=7, to=365, textvariable=retention_var, width=8).grid(
        row=1, column=3, sticky="w", padx=6
    )

    ttk.Label(sto_box, text="Max Lua Export (MB):").grid(row=2, column=0, sticky="w", pady=(4, 0))
    cap_mb_var = tk.IntVar(value=state["max_export_mb"])
    ttk.Spinbox(sto_box, from_=2, to=32, textvariable=cap_mb_var, width=8).grid(
        row=2, column=1, sticky="w", padx=6, pady=(4, 0)
    )

    initial_mode = str(state.get("sync_mode") or DEFAULT_SYNC_MODE)
    initial_mode_label = _SYNC_MODE_TO_LABEL.get(
        initial_mode, _SYNC_MODE_TO_LABEL[DEFAULT_SYNC_MODE]
    )
    ttk.Label(sto_box, text="Sync Mode:").grid(row=2, column=2, sticky="w", padx=(12, 0), pady=(4, 0))
    sync_mode_var = tk.StringVar(value=initial_mode_label)
    ttk.Combobox(
        sto_box,
        textvariable=sync_mode_var,
        values=tuple(label for _, label in SYNC_MODE_OPTIONS),
        state="readonly",
        width=36,
    ).grid(row=2, column=3, columnspan=2, sticky="ew", padx=6, pady=(4, 0))

    ttk.Label(sto_box, text="GitHub Repo:").grid(row=3, column=0, sticky="w", pady=(4, 0))
    github_repo_var = tk.StringVar(
        value=str(state.get("github_repo") or DEFAULT_GITHUB_REPO)
    )
    ttk.Entry(sto_box, textvariable=github_repo_var, width=34).grid(
        row=3, column=1, columnspan=2, sticky="ew", padx=6, pady=(4, 0)
    )

    ttk.Label(sto_box, text="Release Tag:").grid(row=3, column=3, sticky="w", padx=(6, 0), pady=(4, 0))
    github_tag_var = tk.StringVar(
        value=str(state.get("github_tag") or DEFAULT_GITHUB_TAG)
    )
    ttk.Entry(sto_box, textvariable=github_tag_var, width=18).grid(
        row=3, column=4, sticky="ew", padx=(4, 0), pady=(4, 0)
    )

    ttk.Label(sto_box, text="SQLite DB Path:").grid(row=4, column=0, sticky="w", pady=(5, 0))
    db_path_var = tk.StringVar(value=state["db_path"])
    ttk.Entry(sto_box, textvariable=db_path_var).grid(
        row=4, column=1, columnspan=3, sticky="ew", padx=6, pady=(5, 0)
    )

    def browse_db() -> None:
        picked = filedialog.asksaveasfilename(
            title="Select snapshots.sqlite3",
            defaultextension=".sqlite3",
            initialfile=Path(db_path_var.get()).name,
            initialdir=str(Path(db_path_var.get()).parent),
        )
        if picked:
            db_path_var.set(picked)

    ttk.Button(sto_box, text="Browse...", command=browse_db).grid(
        row=4, column=4, sticky="w", pady=(5, 0)
    )

    ttk.Label(sto_box, text="Snapshots Addon Dir:").grid(row=5, column=0, sticky="w", pady=(4, 0))
    out_dir_var = tk.StringVar(value=state["out_dir"])
    ttk.Entry(sto_box, textvariable=out_dir_var).grid(
        row=5, column=1, columnspan=3, sticky="ew", padx=6, pady=(4, 0)
    )

    def _addon_detect_text(out_dir_str: str) -> str:
        if demo_mode:
            return (
                r"MerchantMaster addon detected in C:\Program Files (x86)\World of Warcraft\_forever_\Interface\AddOns"
            )
        addons_dir = Path(out_dir_str).parent if out_dir_str.strip() else None
        if addons_dir and (addons_dir / "MerchantMaster" / "Data_Recipes.lua").is_file():
            return f"MerchantMaster addon detected in {addons_dir}"
        if addons_dir and (addons_dir / "MerchantMaster").is_dir():
            return f"MerchantMaster folder detected in {addons_dir}"
        sep = "\\" if sys.platform == "win32" else "/"
        return f"Select your WoW _forever_{sep}Interface{sep}AddOns folder if not auto-detected"

    addon_status_var = tk.StringVar(value=_addon_detect_text(out_dir_var.get()))

    def _refresh_addon_status(*_args: object) -> None:
        addon_status_var.set(_addon_detect_text(out_dir_var.get()))

    out_dir_var.trace_add("write", _refresh_addon_status)

    def browse_out() -> None:
        picked = filedialog.askdirectory(
            title="Select WoW AddOns or MerchantMaster_Snapshots Folder",
            initialdir=out_dir_var.get(),
        )
        if picked:
            out_dir_var.set(str(normalize_snapshots_out_dir(picked)))

    ttk.Button(sto_box, text="Browse...", command=browse_out).grid(
        row=5, column=4, sticky="w", pady=(4, 0)
    )
    ttk.Label(sto_box, textvariable=addon_status_var).grid(
        row=6, column=1, columnspan=4, sticky="w", padx=6, pady=(4, 0)
    )
    sto_box.columnconfigure(3, weight=1)

    # 4. Actions, Status Banner & Log
    act_row = ttk.Frame(main_frame)
    act_row.pack(fill="x", **pad)

    banner_styles = {
        "idle": ("#EEF4FB", "#B6D0EE", "#1B3A5C"),
        "running": ("#FFF8E6", "#E8C56B", "#664D03"),
        "ok": ("#E6F4EA", "#34A853", "#135D2D"),
        "error": ("#FCE8E6", "#D93025", "#8C1D18"),
    }

    banner_frame = tk.Frame(
        main_frame,
        bg=banner_styles["idle"][0],
        highlightthickness=1,
        highlightbackground=banner_styles["idle"][1],
    )
    banner_frame.pack(fill="x", padx=8, pady=(2, 4))

    banner_var = tk.StringVar()
    banner_label = tk.Label(
        banner_frame,
        textvariable=banner_var,
        bg=banner_styles["idle"][0],
        fg=banner_styles["idle"][2],
        font=banner_font,
        justify="left",
        anchor="w",
        wraplength=800,
        padx=10,
        pady=6,
    )
    banner_label.pack(fill="x", expand=True)

    def set_banner(kind: str, text: str) -> None:
        bg, border, fg = banner_styles.get(kind, banner_styles["idle"])
        banner_frame.configure(bg=bg, highlightbackground=border)
        banner_label.configure(bg=bg, fg=fg)
        banner_var.set(text)

    def _current_sync_mode() -> str:
        return _LABEL_TO_SYNC_MODE.get(sync_mode_var.get(), DEFAULT_SYNC_MODE)

    def _refresh_mode_hints(*_args: object) -> None:
        if demo_mode:
            return
        mode_now = _current_sync_mode()
        creds_ok = bool(has_blizzard_credentials().get("configured"))
        if mode_now == SYNC_MODE_GITHUB:
            cred_status_var.set(
                "Status: Not required for GitHub Community Sync (V2)"
                if not creds_ok
                else "Status: Configured (optional in GitHub Community Sync V2)"
            )
            set_banner(
                "idle",
                "Ready: GitHub Community Sync (V2) selected -- no Battle.net API key needed. Click Sync & Export Now.",
            )
        else:
            cred_status_var.set(
                "Status: Configured"
                if creds_ok
                else "Status: Not Set (enter Client ID & Secret below)"
            )
            if creds_ok:
                set_banner(
                    "idle",
                    "Ready: Credentials saved. Click Test & First Pull to verify your API key and pull your first snapshot.",
                )
            else:
                set_banner(
                    "idle",
                    "Ready: Paste your Battle.net Client ID & Secret above, pick your server, then click Test & First Pull.",
                )

    sync_mode_var.trace_add("write", _refresh_mode_hints)

    if demo_mode:
        set_banner("ok", _DEMO_SUCCESS_BANNER)
    else:
        _refresh_mode_hints()

    def collect_form(apply_task_flag: bool) -> Optional[Dict[str, Any]]:
        try:
            mode_val = _current_sync_mode()
            res = apply_gui_values(
                {
                    "region": region_var.get(),
                    "source": "blizzard",
                    "sync_mode": mode_val,
                    "github_repo": github_repo_var.get().strip() or DEFAULT_GITHUB_REPO,
                    "github_tag": github_tag_var.get().strip() or DEFAULT_GITHUB_TAG,
                    "interval_minutes": int(interval_var.get()),
                    "retention_days": int(retention_var.get()),
                    "max_export_mb": int(cap_mb_var.get()),
                    "db_path": db_path_var.get(),
                    "out_dir": out_dir_var.get(),
                    "houses": list(houses_list.get(0, "end")),
                    "client_id": cid_var.get(),
                    "client_secret": csec_var.get(),
                },
                apply_task=apply_task_flag,
            )
            if res["config"].get("out_dir"):
                out_dir_var.set(str(res["config"]["out_dir"]))
            cid_var.set("")
            csec_var.set("")
            if mode_val == SYNC_MODE_GITHUB:
                cred_status_var.set(
                    "Status: Not required for GitHub Community Sync (V2)"
                    if not res["creds"]["configured"]
                    else "Status: Configured (optional in GitHub Community Sync V2)"
                )
            else:
                cred_status_var.set(
                    "Status: Configured" if res["creds"]["configured"] else "Status: Not Set"
                )
            return res
        except Exception as exc:
            messagebox.showerror("Save Error", str(exc))
            return None

    def _start_sync_worker() -> None:
        from .__main__ import run_sync

        mode_val = _current_sync_mode()
        repo_val = github_repo_var.get().strip() or DEFAULT_GITHUB_REPO
        tag_val = github_tag_var.get().strip() or DEFAULT_GITHUB_TAG
        db_val = db_path_var.get()
        out_val = out_dir_var.get()
        if mode_val == SYNC_MODE_GITHUB:
            enqueue_banner(
                "running",
                f"Pulling missing snapshot packages from {repo_val}@{tag_val} and exporting SnapshotData.lua...",
            )
            enqueue_log(
                f"[sync] starting GitHub Community Sync V2 ({repo_val}@{tag_val}) + SnapshotData.lua export..."
            )
        else:
            enqueue_banner("running", "Running background sync and exporting SnapshotData.lua...")
            enqueue_log(
                f"[sync] starting {mode_val} sync + SnapshotData.lua export..."
            )

        def worker() -> None:
            try:
                ns_args = argparse.Namespace(
                    source=mode_val,
                    _source_explicit=True,
                    repo=repo_val,
                    tag=tag_val,
                    local_dir=None,
                    token=None,
                    db=db_val,
                    out_dir=out_val,
                    log_file=None,
                    force=False,
                    no_export=False,
                )
                rc = int(run_sync(ns_args))
                summary_line = format_post_sync_summary(rc, db_val, out_val)
                enqueue_log(summary_line)
                if rc == 0:
                    enqueue_banner("ok", summary_line)
                else:
                    enqueue_banner(
                        "error",
                        f"Sync failed (exit code {rc}). Check the log below for details.",
                    )
            except Exception as exc:
                enqueue_log(f"[sync] error: {exc}")
                enqueue_banner("error", f"Sync failed: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def on_save_and_task() -> None:
        res = collect_form(apply_task_flag=True)
        if res is not None:
            tr = res.get("task_result") or {}
            enqueue_log(
                f"[saved] config={res['config_path']} | mode={res['config'].get('sync_mode', DEFAULT_SYNC_MODE)} "
                f"| task_ok={tr.get('ok')} | creds_set={res['creds']['configured']}"
            )

    def on_save_schedule_sync() -> None:
        res = collect_form(apply_task_flag=True)
        if res is not None:
            tr = res.get("task_result") or {}
            enqueue_log(
                f"[saved] config={res['config_path']} | mode={res['config'].get('sync_mode', DEFAULT_SYNC_MODE)} "
                f"| task_ok={tr.get('ok')} | creds_set={res['creds']['configured']}"
            )
            _start_sync_worker()

    def on_sync_now() -> None:
        res = collect_form(apply_task_flag=False)
        if res is None:
            return
        _start_sync_worker()

    def on_test_and_pull() -> None:
        res = collect_form(apply_task_flag=False)
        if res is None:
            return
        if _current_sync_mode() == SYNC_MODE_GITHUB:
            _start_sync_worker()
            return
        region_val = region_var.get()
        db_val = db_path_var.get()
        out_val = out_dir_var.get()
        houses_val = list(houses_list.get(0, "end"))
        set_banner(
            "running",
            "Testing Battle.net API credentials and pulling your first Auction House snapshot...",
        )
        enqueue_log(f"[verify] starting Test & First Pull ({region_val})...")

        def worker() -> None:
            result = verify_first_pull(
                region=region_val,
                db_path=db_val,
                out_dir=out_val,
                houses=houses_val,
                log_fn=enqueue_log,
            )
            enqueue_banner("ok" if result["ok"] else "error", result["message"])

        threading.Thread(target=worker, daemon=True).start()

    def on_vacuum() -> None:
        p = Path(db_path_var.get())
        if not p.is_file():
            enqueue_log("[vacuum] database file does not exist yet")
            return
        with SnapshotDB(p) as db:
            res = db.vacuum()
            export_snapshot_lua(
                db=db,
                out_dir=Path(out_dir_var.get()),
                catalog_path=_effective_catalog_path(),
                retention_days=int(retention_var.get()),
                max_export_bytes=int(cap_mb_var.get()) * 1024 * 1024,
            )
        enqueue_log(
            f"[vacuum] {format_bytes_decimal(res['bytes_before'])} -> "
            f"{format_bytes_decimal(res['bytes_after'])} & re-exported SnapshotData.lua"
        )

    def on_open_data_dir() -> None:
        folder = Path(db_path_var.get()).parent
        if not open_folder_in_file_manager(folder):
            enqueue_log(f"[open] could not open data folder: {folder}")

    ttk.Button(act_row, text="Save, Schedule & Sync Now", command=on_save_schedule_sync).pack(
        side="left", padx=(0, 5)
    )
    ttk.Button(act_row, text="Save & Apply Task", command=on_save_and_task).pack(
        side="left", padx=5
    )
    ttk.Button(act_row, text="Sync & Export Now", command=on_sync_now).pack(
        side="left", padx=5
    )
    ttk.Button(act_row, text="Test & First Pull", command=on_test_and_pull).pack(
        side="left", padx=5
    )
    ttk.Button(act_row, text="Compact DB", command=on_vacuum).pack(
        side="left", padx=5
    )
    ttk.Button(act_row, text="Open Data Folder", command=on_open_data_dir).pack(
        side="left", padx=5
    )

    log_box = tk.Text(main_frame, height=7, state="disabled", wrap="word")
    log_box.pack(fill="both", expand=True, **pad)

    def _append_log_line(line: str) -> None:
        log_box.configure(state="normal")
        log_box.insert("end", line + "\n")
        log_box.see("end")
        log_box.configure(state="disabled")

    dbi = state["db_info"]
    db_size_human = format_bytes_decimal(int(dbi.get("db_bytes", 0) or 0))
    if demo_mode:
        demo_lines = [
            r"Loaded config=%LOCALAPPDATA%\MerchantMaster\runner_config.json | "
            f"DB exists={dbi.get('exists')} ({db_size_human}, "
            f"{dbi.get('table_count', 0)} tables, {dbi.get('blizzard_runs', 0)} Blizzard runs)",
            "[verify] starting Test & First Pull (eu)...",
            "[verify] checking Battle.net API credentials (eu)...",
            "[verify] Battle.net API ok: namespace=dynamic-classic1x-eu rulesets=2",
            "[verify] pulling first auction snapshot and writing SnapshotData.lua...",
            f"[verify] {_DEMO_SUCCESS_BANNER}",
        ]
        for demo_line in demo_lines:
            _append_log_line(demo_line)
    else:
        enqueue_log(
            f"Loaded config={default_runner_config_path()} | mode={initial_mode} | "
            f"DB exists={dbi.get('exists')} ({db_size_human}, {dbi.get('table_count', 0)} tables, "
            f"{dbi.get('blizzard_runs', 0)} Blizzard runs)"
        )

    def pump_queue() -> None:
        while True:
            try:
                kind, payload = msg_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "banner":
                b_kind, b_text = payload
                set_banner(b_kind, b_text)
            else:
                _append_log_line(str(payload))
        root.after(150, pump_queue)

    if not demo_mode:
        root.after(150, pump_queue)

    return {
        "root": root,
        "banner_var": banner_var,
        "cred_status_var": cred_status_var,
        "sync_mode_var": sync_mode_var,
        "github_repo_var": github_repo_var,
        "github_tag_var": github_tag_var,
        "log_box": log_box,
        "set_banner": set_banner,
    }


def launch_gui() -> int:
    """Open the Tkinter Setup & Runner Console window (with clean headless fallback)."""
    try:
        import tkinter as tk
    except Exception as exc:
        print(
            f"Setup GUI unavailable (Tkinter could not be loaded: {exc}).\n"
            "Use the terminal setup instead:\n"
            "  mm-snapshots configure --prompt-creds --region eu --house Normal-Horde --apply-task --sync-now",
            file=sys.stderr,
        )
        return 1

    state = build_gui_state()
    try:
        root = tk.Tk()
    except Exception as exc:
        print(
            f"Setup GUI unavailable (no graphical display: {exc}).\n"
            "Use the terminal setup instead:\n"
            "  mm-snapshots configure --prompt-creds --region eu --house Normal-Horde --apply-task --sync-now",
            file=sys.stderr,
        )
        return 1

    build_setup_window(root, state=state, demo_mode=False)
    root.mainloop()
    return 0
