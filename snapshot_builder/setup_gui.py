"""Local Tkinter Setup & Runner Console for MerchantMaster Snapshot Builder."""

from __future__ import annotations

import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple
import webbrowser

from .blizzard_poller import discover_blizzard_houses
from .config import (
    DEFAULT_BLIZZARD_REGION,
    DEFAULT_CATALOG_PATH,
    FOREVER_HOUSE_PRESET_LOWER,
    FOREVER_HOUSE_PRESETS,
    MAX_EXPORT_BYTES,
    RETENTION_DAYS,
    clear_blizzard_house_map,
    default_house_map_path,
    default_runner_config_path,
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
)
from .db import SnapshotDB
from .lua_exporter import export_snapshot_lua
from .scheduler import DEFAULT_INTERVAL_MINUTES, install_task, task_status

_INITIAL_CATALOG_PATH = DEFAULT_CATALOG_PATH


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
        src = str(saved_cfg.get("source") or "blizzard")
        db_arg = saved_cfg.get("db_path")
        out_arg = saved_cfg.get("out_dir")
        task_result = install_task(
            source=src,
            db_path=str(db_arg) if db_arg else None,
            out_dir=str(out_arg) if out_arg else None,
            interval_minutes=interval,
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


def launch_gui() -> int:
    """Open the Tkinter Setup & Runner Console window (with clean headless fallback)."""
    import argparse

    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except Exception as exc:
        print(
            f"Setup GUI unavailable (Tkinter could not be loaded: {exc}).\n"
            "Use the terminal setup instead:\n"
            "  mm-snapshots configure --prompt-creds --region eu --house Normal-Horde --apply-task --sync-now",
            file=sys.stderr,
        )
        return 1

    from .__main__ import run_sync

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

    root.title("MerchantMaster Setup & Runner Console")
    root.geometry("820x710")
    root.minsize(720, 640)

    msg_queue: "queue.Queue[str]" = queue.Queue()

    def enqueue_log(line: str) -> None:
        msg_queue.put(str(line))

    pad = {"padx": 10, "pady": 6}
    main_frame = ttk.Frame(root, padding=12)
    main_frame.pack(fill="both", expand=True)

    # 1. Blizzard Credentials
    cred_box = ttk.LabelFrame(
        main_frame,
        text=_credential_storage_label(),
        padding=10,
    )
    cred_box.pack(fill="x", **pad)

    cred_status_var = tk.StringVar(
        value="Status: Configured"
        if state["creds"]["configured"]
        else "Status: Not Set (enter Client ID & Secret below)"
    )
    ttk.Label(cred_box, textvariable=cred_status_var).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 6)
    )
    ttk.Button(
        cred_box,
        text="Get Free API Key...",
        command=lambda: webbrowser.open("https://develop.battle.net/access/clients"),
    ).grid(row=0, column=2, sticky="e", pady=(0, 6))

    ttk.Label(cred_box, text="Client ID (leave blank to keep):").grid(
        row=1, column=0, sticky="w"
    )
    cid_var = tk.StringVar()
    ttk.Entry(cred_box, textvariable=cid_var, show="*", width=42).grid(
        row=1, column=1, sticky="ew", padx=6
    )

    ttk.Label(cred_box, text="Client Secret (leave blank to keep):").grid(
        row=2, column=0, sticky="w", pady=(4, 0)
    )
    csec_var = tk.StringVar()
    ttk.Entry(cred_box, textvariable=csec_var, show="*", width=42).grid(
        row=2, column=1, sticky="ew", padx=6, pady=(4, 0)
    )
    cred_box.columnconfigure(1, weight=1)

    # 2. Region & Server
    srv_box = ttk.LabelFrame(
        main_frame, text="2. Region & Auction House Server", padding=10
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
    preset_var = tk.StringVar(value=state["presets"][0])
    ttk.Combobox(
        srv_box,
        textvariable=preset_var,
        values=state["presets"],
        state="readonly",
        width=26,
    ).grid(row=0, column=3, sticky="w", padx=6)

    houses_list = tk.Listbox(srv_box, height=3)
    houses_list.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(6, 0))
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
    btn_col.grid(row=1, column=3, sticky="nw", padx=6, pady=(6, 0))
    ttk.Button(btn_col, text="Add Server", command=add_preset_house, width=14).pack(
        pady=(0, 4)
    )
    ttk.Button(btn_col, text="Remove Selected", command=remove_selected_house, width=14).pack()

    custom_house_var = tk.StringVar()
    ttk.Label(srv_box, text="Custom (ruleset:house=Economy):").grid(
        row=2, column=0, sticky="w", pady=(6, 0)
    )
    ttk.Entry(srv_box, textvariable=custom_house_var, width=28).grid(
        row=2, column=1, columnspan=2, sticky="ew", padx=6, pady=(6, 0)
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

    ttk.Button(srv_box, text="Add Custom", command=add_custom_house, width=14).grid(
        row=2, column=3, sticky="w", padx=6, pady=(6, 0)
    )
    srv_box.columnconfigure(2, weight=1)

    # 3. Schedule & Storage
    sto_box = ttk.LabelFrame(main_frame, text="3. Schedule & Storage Paths", padding=10)
    sto_box.pack(fill="x", **pad)

    ttk.Label(sto_box, text="Sync Every (minutes):").grid(row=0, column=0, sticky="w")
    interval_var = tk.IntVar(value=state["interval_minutes"])
    ttk.Spinbox(sto_box, from_=1, to=1439, textvariable=interval_var, width=8).grid(
        row=0, column=1, sticky="w", padx=6
    )

    ttk.Label(sto_box, text="Retention (days):").grid(row=0, column=2, sticky="w", padx=(12, 0))
    retention_var = tk.IntVar(value=state["retention_days"])
    ttk.Spinbox(sto_box, from_=7, to=365, textvariable=retention_var, width=8).grid(
        row=0, column=3, sticky="w", padx=6
    )

    ttk.Label(sto_box, text="Max Lua Export (MB):").grid(row=1, column=0, sticky="w", pady=(4, 0))
    cap_mb_var = tk.IntVar(value=state["max_export_mb"])
    ttk.Spinbox(sto_box, from_=2, to=32, textvariable=cap_mb_var, width=8).grid(
        row=1, column=1, sticky="w", padx=6, pady=(4, 0)
    )

    ttk.Label(sto_box, text="Source Mode:").grid(row=1, column=2, sticky="w", padx=(12, 0), pady=(4, 0))
    ttk.Label(sto_box, text="Blizzard API (Standalone)").grid(
        row=1, column=3, sticky="w", padx=6, pady=(4, 0)
    )

    ttk.Label(sto_box, text="SQLite DB Path:").grid(row=2, column=0, sticky="w", pady=(6, 0))
    db_path_var = tk.StringVar(value=state["db_path"])
    ttk.Entry(sto_box, textvariable=db_path_var).grid(
        row=2, column=1, columnspan=3, sticky="ew", padx=6, pady=(6, 0)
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
        row=2, column=4, sticky="w", pady=(6, 0)
    )

    ttk.Label(sto_box, text="Snapshots Addon Dir:").grid(row=3, column=0, sticky="w", pady=(4, 0))
    out_dir_var = tk.StringVar(value=state["out_dir"])
    ttk.Entry(sto_box, textvariable=out_dir_var).grid(
        row=3, column=1, columnspan=3, sticky="ew", padx=6, pady=(4, 0)
    )

    def _addon_detect_text(out_dir_str: str) -> str:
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
        row=3, column=4, sticky="w", pady=(4, 0)
    )
    ttk.Label(sto_box, textvariable=addon_status_var).grid(
        row=4, column=1, columnspan=4, sticky="w", padx=6, pady=(4, 0)
    )
    sto_box.columnconfigure(3, weight=1)

    # 4. Actions & Log
    act_row = ttk.Frame(main_frame)
    act_row.pack(fill="x", **pad)

    def collect_form(apply_task_flag: bool) -> Optional[Dict[str, Any]]:
        try:
            res = apply_gui_values(
                {
                    "region": region_var.get(),
                    "source": "blizzard",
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
            cred_status_var.set(
                "Status: Configured" if res["creds"]["configured"] else "Status: Not Set"
            )
            return res
        except Exception as exc:
            messagebox.showerror("Save Error", str(exc))
            return None

    def _start_sync_worker() -> None:
        enqueue_log("[sync] starting background sync + SnapshotData.lua export...")

        def worker() -> None:
            try:
                ns_args = argparse.Namespace(
                    source="blizzard",
                    db=db_path_var.get(),
                    out_dir=out_dir_var.get(),
                    log_file=None,
                    force=False,
                    no_export=False,
                )
                rc = run_sync(ns_args)
                enqueue_log(f"[sync] finished exit={rc}")
            except Exception as exc:
                enqueue_log(f"[sync] error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def on_save_and_task() -> None:
        res = collect_form(apply_task_flag=True)
        if res is not None:
            tr = res.get("task_result") or {}
            enqueue_log(
                f"[saved] config={res['config_path']} | task_ok={tr.get('ok')} | creds_set={res['creds']['configured']}"
            )

    def on_save_schedule_sync() -> None:
        res = collect_form(apply_task_flag=True)
        if res is not None:
            tr = res.get("task_result") or {}
            enqueue_log(
                f"[saved] config={res['config_path']} | task_ok={tr.get('ok')} | creds_set={res['creds']['configured']}"
            )
            _start_sync_worker()

    def on_sync_now() -> None:
        res = collect_form(apply_task_flag=False)
        if res is None:
            return
        _start_sync_worker()

    def on_test_api() -> None:
        collect_form(apply_task_flag=False)
        enqueue_log(f"[api] testing Blizzard discovery ({region_var.get()})...")

        def worker() -> None:
            try:
                info = discover_blizzard_houses(region=region_var.get())
                if info.get("status") != "ok":
                    enqueue_log(f"[api] skipped: {info.get('reason')}")
                else:
                    enqueue_log(
                        f"[api] ok: namespace={info.get('namespace')} rulesets={len(info.get('rulesets', []))}"
                    )
            except Exception as exc:
                enqueue_log(f"[api] error: {exc}")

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
            f"[vacuum] {res['bytes_before']} -> {res['bytes_after']} bytes & re-exported SnapshotData.lua"
        )

    def on_open_data_dir() -> None:
        folder = Path(db_path_var.get()).parent
        if not open_folder_in_file_manager(folder):
            enqueue_log(f"[open] could not open data folder: {folder}")

    ttk.Button(act_row, text="Save, Schedule & Sync Now", command=on_save_schedule_sync).pack(
        side="left", padx=(0, 6)
    )
    ttk.Button(act_row, text="Save & Apply Task", command=on_save_and_task).pack(
        side="left", padx=6
    )
    ttk.Button(act_row, text="Sync & Export Now", command=on_sync_now).pack(
        side="left", padx=6
    )
    ttk.Button(act_row, text="Test Blizzard API", command=on_test_api).pack(
        side="left", padx=6
    )
    ttk.Button(act_row, text="Compact DB", command=on_vacuum).pack(
        side="left", padx=6
    )
    ttk.Button(act_row, text="Open Data Folder", command=on_open_data_dir).pack(
        side="left", padx=6
    )

    log_box = tk.Text(main_frame, height=10, state="disabled", wrap="word")
    log_box.pack(fill="both", expand=True, **pad)

    dbi = state["db_info"]
    enqueue_log(
        f"Loaded config={default_runner_config_path()} | DB exists={dbi.get('exists')} "
        f"({dbi.get('db_bytes', 0)} bytes, {dbi.get('table_count', 0)} tables, "
        f"{dbi.get('blizzard_runs', 0)} Blizzard runs)"
    )

    def pump_queue() -> None:
        while True:
            try:
                line = msg_queue.get_nowait()
            except queue.Empty:
                break
            log_box.configure(state="normal")
            log_box.insert("end", line + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(150, pump_queue)

    root.after(150, pump_queue)
    root.mainloop()
    return 0
