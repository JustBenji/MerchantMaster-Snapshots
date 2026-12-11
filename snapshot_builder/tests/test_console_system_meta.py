"""Unit tests for Console SYSTEM telemetry, runner_config, configure CLI, and setup_gui helpers."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from snapshot_builder.__main__ import main as cli_main
from snapshot_builder.config import (
    detect_wow_addons_dir,
    load_blizzard_house_map,
    load_catalog_ids,
    load_runner_config,
    normalize_snapshots_out_dir,
    resolve_default_addons_dir,
    resolve_default_catalog_path,
    resolve_default_out_dir,
    save_runner_config,
)
from snapshot_builder.db import SnapshotDB
from snapshot_builder.lua_exporter import (
    COMPANION_LUA_CONTENT,
    COMPANION_TOC_CONTENT,
    ensure_companion_addon_files,
    export_snapshot_lua,
)
from snapshot_builder.setup_gui import (
    BLIZZARD_PORTAL_URL,
    apply_gui_values,
    build_gui_state,
    parse_house_spec,
    verify_first_pull,
)

import os
import shutil

def _find_lua_exe() -> Path:
    env_lua = os.environ.get("LUA_BIN", "").strip()
    if env_lua:
        return Path(env_lua)
    for name in ("lua5.1", "lua51", "lua"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for cand in sorted(Path.home().glob(".vscode/extensions/actboy168.lua-debug-*/runtime/**/lua51/lua.exe"), reverse=True):
        if cand.is_file():
            return cand
    return Path("lua5.1")

LUA_EXE = _find_lua_exe()


class TestConsoleSystemMeta(unittest.TestCase):
    def test_db_system_telemetry_and_vacuum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "telem.sqlite3"
            t0 = int(datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t0,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 82000,
                            "market_value": 85000,
                            "qty": 5,
                            "num_auctions": 2,
                        }
                    ],
                    tz=timezone.utc,
                )
                db.record_sync_run(
                    t0,
                    t0 + 2,
                    "blizzard",
                    "Normal-Horde",
                    t0,
                    0,
                    "error",
                    "URLError: sample timeout",
                )
                telem = db.get_system_telemetry()
                self.assertEqual(len(telem["tables"]), 13)
                by_name = {t["name"]: t for t in telem["tables"]}
                self.assertIn("item_first_seen", by_name)
                self.assertNotIn("region_sales", by_name)
                self.assertEqual(by_name["snapshots"]["rows"], 1)
                self.assertEqual(by_name["snapshots"]["cols"], 12)
                self.assertIn("min_buyout", by_name["snapshots"]["fields"])
                self.assertEqual(telem["blizzard_runs"], 1)
                self.assertEqual(telem["error_runs"], 1)
                self.assertNotIn("tsm_runs", telem)
                self.assertNotIn("regsale_runs", telem)
                self.assertIn("URLError: sample timeout", telem["last_error"])
                self.assertGreater(telem["db_bytes"], 0)
                vac = db.vacuum()
                self.assertGreater(vac["bytes_before"], 0)
                self.assertGreater(vac["bytes_after"], 0)

    def test_export_system_tag_lua51_and_zero_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / "MerchantMaster"
            tmp_path.mkdir(parents=True, exist_ok=True)
            db_path = tmp_path / "sys_exp.sqlite3"
            out_dir = Path(tmp) / "MerchantMaster_Snapshots"
            cat_file = Path(tmp) / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            log_file = tmp_path / "sync.log"
            log_file.write_text(
                "2026-11-23 09:31:00 [INFO] sync start source=blizzard\n"
                "2026-11-23 09:31:01 [INFO] [blizzard] 1 house(s) returned 304 Not Modified\n"
                "2026-11-23 09:31:02 [INFO] [export] SnapshotData.lua (1234 bytes)\n",
                encoding="utf-8",
            )
            t0 = int(datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp())

            with mock.patch.dict(
                os.environ,
                {
                    "BLIZZARD_CLIENT_ID": "SECRET_CID_NEVER_EXPORT",
                    "BLIZZARD_CLIENT_SECRET": "SECRET_CSEC_NEVER_EXPORT",
                    "MERCHANTMASTER_SYNC_LOG": str(log_file),
                },
                clear=False,
            ):
                with SnapshotDB(db_path) as db:
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        t0,
                        [
                            {
                                "item_id": 13468,
                                "min_buyout": 80000,
                                "market_value": 85000,
                                "qty": 4,
                                "num_auctions": 2,
                            }
                        ],
                        tz=timezone.utc,
                    )
                    res = export_snapshot_lua(
                        db=db,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                        now_ts=t0,
                        system_overrides={"skip_task_status": True},
                    )

            snap_lua = out_dir / "SnapshotData.lua"
            txt = snap_lua.read_text(encoding="ascii")
            self.assertNotIn("SECRET_CID_NEVER_EXPORT", txt)
            self.assertNotIn("SECRET_CSEC_NEVER_EXPORT", txt)
            self.assertIn('LoadSnapshots("SYSTEM", "_global"', txt)

            harness = Path(tmp) / "verify_sys.lua"
            harness.write_text(
                r"""
local sysData
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    if tag == "SYSTEM" and econ == "_global" then sysData = data end
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)
assert(sysData ~= nil, "SYSTEM tag missing")
local fn = assert(loadstring(sysData))
setfenv(fn, {})
local s = fn()
assert(s.v == 1 and s.credsSet == true, "credsSet must be true")
assert(s.sourceMode == "blizzard", "sourceMode must be blizzard")
assert(s.includeTsm == nil and s.tsmRuns == nil and s.regsaleRuns == nil, "legacy TSM fields must not be emitted")
assert(s.logPolls == 1 and s.log304 == 1 and s.logExports == 1, "log counters mismatch")
assert(type(s.tables) == "table" and #s.tables == 13, "expected 13 SQLite tables")
assert(s.exportBytes == tonumber(arg[3]), "exportBytes exact match failed: " .. tostring(s.exportBytes))
print("LUA51_SYSTEM_OK")
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    str(LUA_EXE),
                    str(harness),
                    str(out_dir / "MerchantMaster_Snapshots.lua"),
                    str(snap_lua),
                    str(res["bytes"]),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("LUA51_SYSTEM_OK", proc.stdout)

    def test_runner_config_strips_secrets_and_configure_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "runner_config.json"
            hmap_file = tmp_path / "house_map.json"
            db_file = tmp_path / "custom.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"

            save_runner_config(
                {
                    "region": "us",
                    "retention_days": 45,
                    "max_export_bytes": 12 * 1024 * 1024,
                    "interval_minutes": 30,
                    "client_id": "BAD_SECRET",
                    "client_secret": "BAD_SECRET_2",
                    "access_token": "BAD_TOKEN",
                },
                path=cfg_file,
            )
            raw_json = cfg_file.read_text(encoding="utf-8")
            self.assertNotIn("BAD_SECRET", raw_json)
            self.assertNotIn("BAD_TOKEN", raw_json)
            loaded = load_runner_config(cfg_file)
            self.assertEqual(loaded["region"], "us")
            self.assertEqual(loaded["retention_days"], 45)
            self.assertEqual(loaded["interval_minutes"], 30)

            self.assertEqual(parse_house_spec("Normal-Horde"), (2, 114, "Normal-Horde"))
            self.assertEqual(
                parse_house_spec("Normal-Alliance (2:111)"), (2, 111, "Normal-Alliance")
            )
            self.assertEqual(parse_house_spec("1:113=PvP-Horde"), (1, 113, "PvP-Horde"))

            out_buf = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_RUNNER_CONFIG": str(cfg_file)},
                    clear=False,
                ),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_main(
                    [
                        "configure",
                        "--region",
                        "eu",
                        "--clear-houses",
                        "--house",
                        "Normal-Horde",
                        "--house",
                        "1:113=PvP-Horde",
                        "--house-map-file",
                        str(hmap_file),
                        "--every-minutes",
                        "20",
                        "--retention-days",
                        "60",
                        "--max-export-mb",
                        "10",
                        "--db-path",
                        str(db_file),
                        "--out-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(
                load_blizzard_house_map(default_path=hmap_file),
                {(2, 114): "Normal-Horde", (1, 113): "PvP-Horde"},
            )
            final_cfg = load_runner_config(cfg_file)
            self.assertEqual(final_cfg["region"], "eu")
            self.assertEqual(final_cfg["interval_minutes"], 20)
            self.assertEqual(final_cfg["retention_days"], 60)
            self.assertEqual(final_cfg["max_export_bytes"], 10 * 1024 * 1024)

            gui_state = build_gui_state(
                runner_config_path=cfg_file,
                house_map_path=hmap_file,
                skip_task_status=True,
            )
            self.assertEqual(gui_state["region"], "eu")
            self.assertEqual(gui_state["interval_minutes"], 20)
            self.assertEqual(gui_state["retention_days"], 60)
            self.assertEqual(gui_state["max_export_mb"], 10)
            self.assertIn("2:114=Normal-Horde", gui_state["houses"])
            self.assertIn("1:113=PvP-Horde", gui_state["houses"])

            res_gui = apply_gui_values(
                {"retention_days": 21, "houses": ["Normal-Alliance"]},
                runner_config_path=cfg_file,
                house_map_path=hmap_file,
                apply_task=False,
            )
            self.assertTrue(res_gui["ok"])
            self.assertEqual(
                load_blizzard_house_map(default_path=hmap_file),
                {(2, 111): "Normal-Alliance"},
            )

    def test_addons_dir_catalog_resolution_and_missing_catalog_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "runner_config.json"
            addons_a = tmp_path / "AddOnsA"
            addons_b = tmp_path / "AddOnsB"
            custom_cat = tmp_path / "CustomRecipes.lua"

            save_runner_config(
                {
                    "addons_dir": f"  {addons_a}  ",
                    "catalog_path": f"  {custom_cat}  ",
                },
                path=cfg_file,
            )
            loaded = load_runner_config(cfg_file)
            self.assertEqual(loaded["addons_dir"], str(addons_a))
            self.assertEqual(loaded["catalog_path"], str(custom_cat))

            with mock.patch.dict(
                os.environ,
                {"MERCHANTMASTER_RUNNER_CONFIG": str(cfg_file)},
                clear=False,
            ):
                os.environ.pop("MERCHANTMASTER_ADDONS_DIR", None)
                self.assertEqual(resolve_default_addons_dir(), addons_a)
                self.assertEqual(
                    resolve_default_out_dir(), addons_a / "MerchantMaster_Snapshots"
                )
                self.assertEqual(resolve_default_catalog_path(), custom_cat)

            with mock.patch.dict(
                os.environ,
                {
                    "MERCHANTMASTER_RUNNER_CONFIG": str(cfg_file),
                    "MERCHANTMASTER_ADDONS_DIR": str(addons_b),
                },
                clear=False,
            ):
                self.assertEqual(resolve_default_addons_dir(), addons_b)
                self.assertEqual(
                    resolve_default_out_dir(), addons_b / "MerchantMaster_Snapshots"
                )

            missing_cat = tmp_path / "does_not_exist.lua"
            with self.assertLogs(level="WARNING") as cm:
                ids = load_catalog_ids(missing_cat, strict=False)
            self.assertEqual(ids, set())
            self.assertTrue(
                any("Catalog file not found" in msg for msg in cm.output)
            )
            with self.assertRaises(FileNotFoundError):
                load_catalog_ids(missing_cat, strict=True)

            db_path = tmp_path / "strict_export.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots_Strict"
            with SnapshotDB(db_path) as db:
                with self.assertRaises(FileNotFoundError):
                    export_snapshot_lua(
                        db=db,
                        out_dir=out_dir,
                        catalog_path=missing_cat,
                        system_overrides={"skip_task_status": True},
                    )
                res_non_strict = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=missing_cat,
                    system_overrides={"skip_task_status": True},
                    strict_catalog=False,
                )
                self.assertIn("path", res_non_strict)

    def test_companion_addon_files_match_exporter_and_register_extension_lua51(
        self,
    ) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        toc_file = repo_root / "addon" / "MerchantMaster_Snapshots.toc"
        lua_file = repo_root / "addon" / "MerchantMaster_Snapshots.lua"
        self.assertTrue(toc_file.is_file())
        self.assertTrue(lua_file.is_file())

        toc_raw = toc_file.read_bytes()
        lua_raw = lua_file.read_bytes()
        for raw in (toc_raw, lua_raw):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(all(b < 128 for b in raw))

        self.assertEqual(toc_file.read_text(encoding="ascii"), COMPANION_TOC_CONTENT)
        self.assertEqual(lua_file.read_text(encoding="ascii"), COMPANION_LUA_CONTENT)
        self.assertIn("## LoadOnDemand: 1", COMPANION_TOC_CONTENT)
        self.assertNotIn("## Group: MerchantMaster", COMPANION_TOC_CONTENT)
        self.assertIn("## Author: JustBenji", COMPANION_TOC_CONTENT)

        self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "verify_ext.lua"
            harness.write_text(
                r"""
local reg = nil
_G.MerchantMasterAPI = {
    RegisterSnapshotExtension = function(ext)
        reg = ext
    end
}
local called = nil
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    called = { tag = tag, econ = econ, data = data }
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(type(ns.LoadSnapshots) == "function", "LoadSnapshots missing")
ns.LoadSnapshots("META", "Normal-Horde", "return {}")
assert(called and called.tag == "META" and called.econ == "Normal-Horde")

assert(type(reg) == "table", "RegisterSnapshotExtension was not called")
assert(reg.apiVersion == 1 and reg.version == "1.1.0")
assert(reg.supportsOsMode == true)
assert(reg.setupEnabled == true and reg.overviewEnabled == true)
assert(reg.dbTablesEnabled == true and reg.sniperEnabled == true)
assert(reg.heatmapEnabled == true and reg.tooltipEnabled == true)
assert(reg.defaultDir == "", "bad defaultDir: " .. tostring(reg.defaultDir))
assert(reg.defaultPython == "python")
assert(type(reg.serverPresets) == "table" and #reg.serverPresets == 13)
assert(type(reg.buildSetupCommands) == "function")
local cmds = reg.buildSetupCommands({ region = "eu", presetKey = "Normal-Horde", intervalMin = 15 })
assert(cmds.guiCmd == "python -m snapshot_builder setup-gui", cmds.guiCmd)
assert(string.find(cmds.configureCmd, "^python %-m snapshot_builder configure", 1) ~= nil, cmds.configureCmd)
assert(string.find(cmds.configureCmd, "2:114=Normal-Horde", 1, true) ~= nil, cmds.configureCmd)
assert(cmds.discoverCmd == "python -m snapshot_builder discover --region eu", cmds.discoverCmd)
assert(string.find(cmds.apiKeyCmd, "python -m snapshot_builder discover --region eu --save-house", 1, true) ~= nil, cmds.apiKeyCmd)
local customCmds = reg.buildSetupCommands({ region = "eu", snapDir = "C:\\Tools\\MM_Snap", pythonExe = "py" })
assert(customCmds.guiCmd == 'cd "C:\\Tools\\MM_Snap"; & "py" -m snapshot_builder setup-gui', customCmds.guiCmd)
assert(string.find(cmds.guiCmd, "tools.snapshot_builder", 1, true) == nil)
print("LUA51_EXT_OK")
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(LUA_EXE), str(harness), str(lua_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("LUA51_EXT_OK", proc.stdout)

    def test_detect_wow_addons_dir_prefers_merchantmaster_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            empty_addons = tmp_path / "EmptyWow" / "_forever_" / "Interface" / "AddOns"
            empty_addons.mkdir(parents=True)
            mm_dir = tmp_path / "ActiveWow" / "_forever_" / "Interface" / "AddOns" / "MerchantMaster"
            mm_dir.mkdir(parents=True)
            (mm_dir / "Data_Recipes.lua").write_text("-- catalog\n", encoding="utf-8")
            missing = tmp_path / "DoesNotExist" / "_forever_" / "Interface" / "AddOns"

            picked = detect_wow_addons_dir(
                extra_candidates=[missing, empty_addons, mm_dir.parent]
            )
            self.assertEqual(picked, mm_dir.parent)
            self.assertEqual(detect_wow_addons_dir(extra_candidates=[missing, empty_addons]), empty_addons)
            self.assertIsNone(detect_wow_addons_dir(extra_candidates=[missing]))

    def test_normalize_snapshots_out_dir_and_apply_gui_values_derives_addons_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wow_root = tmp_path / "World of Warcraft"
            forever = wow_root / "_forever_"
            iface = forever / "Interface"
            addons = iface / "AddOns"
            snap = addons / "MerchantMaster_Snapshots"
            addons.mkdir(parents=True)

            self.assertEqual(normalize_snapshots_out_dir(wow_root), snap)
            self.assertEqual(normalize_snapshots_out_dir(forever), snap)
            self.assertEqual(normalize_snapshots_out_dir(iface), snap)
            self.assertEqual(normalize_snapshots_out_dir(addons), snap)
            self.assertEqual(normalize_snapshots_out_dir(snap), snap)

            cfg_file = tmp_path / "runner_config.json"
            hmap_file = tmp_path / "house_map.json"
            res = apply_gui_values(
                {"out_dir": str(addons), "region": "eu"},
                runner_config_path=cfg_file,
                house_map_path=hmap_file,
                apply_task=False,
            )
            self.assertEqual(res["config"]["out_dir"], str(snap))
            self.assertEqual(res["config"]["addons_dir"], str(addons))

    def test_ensure_companion_addon_files_upgrades_outdated_lua(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "MerchantMaster_Snapshots"
            out_dir.mkdir(parents=True)
            toc_path = out_dir / "MerchantMaster_Snapshots.toc"
            lua_path = out_dir / "MerchantMaster_Snapshots.lua"
            toc_path.write_text("-- stale toc\n", encoding="utf-8")
            lua_path.write_text("-- stale lua\n", encoding="utf-8")

            ensure_companion_addon_files(out_dir)
            self.assertEqual(toc_path.read_bytes(), COMPANION_TOC_CONTENT.encode("ascii"))
            self.assertEqual(lua_path.read_bytes(), COMPANION_LUA_CONTENT.encode("ascii"))

    def test_verify_first_pull_missing_creds_auth_fail_and_success(self) -> None:
        self.assertEqual(BLIZZARD_PORTAL_URL, "https://develop.battle.net/access/clients")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "verify.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n\tI(13464, "Golden Sansam", 0)\n', encoding="utf-8")

            # 1. Missing credentials
            logs_missing: list[str] = []
            with mock.patch(
                "snapshot_builder.setup_gui.has_blizzard_credentials",
                return_value={"configured": False, "has_client_id": False, "has_client_secret": False},
            ):
                res_missing = verify_first_pull(
                    region="eu",
                    db_path=db_path,
                    out_dir=out_dir,
                    log_fn=logs_missing.append,
                )
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["stage"], "creds")
            self.assertEqual(
                res_missing["message"],
                "Enter and save your Blizzard Client ID and Client Secret first.",
            )
            self.assertTrue(logs_missing)

            # 2. Auth failure (both skipped response and raised exception) includes 10-minute note
            with mock.patch(
                "snapshot_builder.setup_gui.has_blizzard_credentials",
                return_value={"configured": True, "has_client_id": True, "has_client_secret": True},
            ):
                res_auth_skip = verify_first_pull(
                    region="eu",
                    db_path=db_path,
                    out_dir=out_dir,
                    discover_fn=lambda region="eu": {
                        "status": "skipped",
                        "reason": "HTTP 401 Unauthorized",
                    },
                )
                self.assertFalse(res_auth_skip["ok"])
                self.assertEqual(res_auth_skip["stage"], "auth")
                self.assertIn("up to 10 minutes to activate", res_auth_skip["message"])
                self.assertIn("Error 500", res_auth_skip["message"])

                def _raise_auth(region: str = "eu") -> dict:
                    raise RuntimeError("HTTP Error 401: Unauthorized")

                res_auth_exc = verify_first_pull(
                    region="eu",
                    db_path=db_path,
                    out_dir=out_dir,
                    discover_fn=_raise_auth,
                )
                self.assertFalse(res_auth_exc["ok"])
                self.assertEqual(res_auth_exc["stage"], "auth")
                self.assertIn("up to 10 minutes to activate", res_auth_exc["message"])

                # 3. Successful pull with real SnapshotDB + SnapshotData.lua verification
                seen_args: list[object] = []
                t0 = int(datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc).timestamp())

                def _fake_sync(ns_args: object) -> int:
                    seen_args.append(ns_args)
                    with SnapshotDB(Path(getattr(ns_args, "db"))) as db:
                        db.ingest_snapshot(
                            "Normal-Horde",
                            "blizzard",
                            t0,
                            [
                                {
                                    "item_id": 13468,
                                    "min_buyout": 80000,
                                    "market_value": 85000,
                                    "qty": 6,
                                    "num_auctions": 2,
                                },
                                {
                                    "item_id": 13464,
                                    "min_buyout": 12000,
                                    "market_value": 13500,
                                    "qty": 20,
                                    "num_auctions": 4,
                                },
                            ],
                            tz=timezone.utc,
                        )
                        export_snapshot_lua(
                            db=db,
                            out_dir=Path(getattr(ns_args, "out_dir")),
                            catalog_path=cat_file,
                            now_ts=t0,
                            system_overrides={"skip_task_status": True},
                        )
                    return 0

                logs_ok: list[str] = []
                res_ok = verify_first_pull(
                    region="eu",
                    db_path=db_path,
                    out_dir=out_dir,
                    houses=["2:114=Normal-Horde"],
                    log_fn=logs_ok.append,
                    discover_fn=lambda region="eu": {
                        "status": "ok",
                        "namespace": f"dynamic-classic1x-{region}",
                        "rulesets": [{"id": 2, "name": "Normal"}],
                    },
                    sync_fn=_fake_sync,
                )

            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual(res_ok["stage"], "ok")
            self.assertEqual(res_ok["item_count"], 2)
            self.assertEqual(res_ok["house_count"], 1)
            lua_bytes = (out_dir / "SnapshotData.lua").stat().st_size
            self.assertGreater(lua_bytes, 0)
            self.assertEqual(res_ok["export_bytes"], lua_bytes)
            self.assertEqual(
                res_ok["message"],
                f"Snapshot is set up correctly! Pulled 2 items across 1 house(s) "
                f"and wrote SnapshotData.lua ({lua_bytes} bytes). Type /reload in WoW.",
            )
            self.assertEqual(len(seen_args), 1)
            self.assertTrue(getattr(seen_args[0], "force"))
            self.assertFalse(getattr(seen_args[0], "no_export"))
            self.assertEqual(getattr(seen_args[0], "source"), "blizzard")
            self.assertTrue(any("Snapshot is set up correctly!" in line for line in logs_ok))


if __name__ == "__main__":
    unittest.main()
