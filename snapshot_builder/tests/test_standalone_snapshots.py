"""Standalone Blizzard-only unit tests for snapshot_builder."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from snapshot_builder.__main__ import build_parser, main as cli_main
from snapshot_builder.config import load_runner_config, save_runner_config
from snapshot_builder.db import SnapshotDB
from snapshot_builder.lua_exporter import export_snapshot_lua
from snapshot_builder.scheduler import (
    TASK_XML_NS,
    build_task_exec_parts,
    build_task_xml,
    install_task,
)
from snapshot_builder.setup_gui import apply_gui_values, build_gui_state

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


class TestStandaloneDefaultsAndCLI(unittest.TestCase):
    def test_parser_and_scheduler_are_blizzard_only(self) -> None:
        parser = build_parser()
        sync_args = parser.parse_args(["sync"])
        self.assertEqual(sync_args.source, "blizzard")
        self.assertFalse(hasattr(sync_args, "include_tsm"))
        self.assertFalse(hasattr(sync_args, "tsm_appdata"))

        export_args = parser.parse_args(["export"])
        self.assertFalse(hasattr(export_args, "include_tsm"))

        inst_args = parser.parse_args(["install-task"])
        self.assertIsNone(inst_args.source)
        for src in ("github", "blizzard", "publisher"):
            self.assertEqual(parser.parse_args(["install-task", "--source", src]).source, src)
            self.assertEqual(parser.parse_args(["configure", "--sync-mode", src]).sync_mode, src)

        # Legacy TSM CLI flags and sources are cleanly rejected by argparse
        for bad_argv in (
            ["sync", "--include-tsm"],
            ["sync", "--tsm-appdata", "AppData.lua"],
            ["sync", "--source", "tsm"],
            ["sync", "--source", "both"],
            ["sync", "--source", "auto"],
            ["export", "--include-tsm"],
            ["install-task", "--source", "tsm"],
            ["configure", "--source", "both"],
        ):
            with mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    parser.parse_args(bad_argv)
                self.assertEqual(ctx.exception.code, 2)

        _, exec_args = build_task_exec_parts(
            python_exe=r"C:\Python311\pythonw.exe",
            entry_script=r"C:\Tools\MerchantMaster_Snapshots\snapshot_builder\__main__.py",
        )
        self.assertIn("--source blizzard", exec_args)

        xml_text = build_task_xml(
            python_exe=r"C:\Python311\pythonw.exe",
            entry_script=r"C:\Tools\MerchantMaster_Snapshots\snapshot_builder\__main__.py",
            interval_minutes=15,
            start_boundary="2026-11-23T04:00:00",
            user_id=r"WORKSTATION\Owner",
        )
        root = ET.fromstring(xml_text)
        ns = {"t": TASK_XML_NS}
        args_text = root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
        self.assertIn("--source blizzard", args_text)

        dry = install_task(dry_run=True, interval_minutes=15, platform="win32")
        self.assertTrue(dry["ok"])
        self.assertIn("--source blizzard", dry["xml"])

    def test_legacy_runner_config_coerces_tsm_source_and_drops_include_tsm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "runner_config.json"
            hmap_file = tmp_path / "house_map.json"

            for legacy_src in ("tsm", "both", "auto", "blizzard"):
                cfg_file.write_text(
                    json.dumps(
                        {
                            "region": "eu",
                            "source": legacy_src,
                            "include_tsm": True,
                            "tsm_appdata_path": r"C:\legacy\AppData.lua",
                            "retention_days": 30,
                            "interval_minutes": 15,
                        }
                    ),
                    encoding="utf-8",
                )
                loaded = load_runner_config(cfg_file)
                self.assertEqual(loaded["source"], "blizzard")
                self.assertNotIn("include_tsm", loaded)
                self.assertNotIn("tsm_appdata_path", loaded)
                self.assertEqual(loaded["region"], "eu")
                self.assertEqual(loaded["retention_days"], 30)

                gui_state = build_gui_state(
                    runner_config_path=cfg_file,
                    house_map_path=hmap_file,
                    skip_task_status=True,
                )
                self.assertEqual(gui_state["source"], "blizzard")
                self.assertNotIn("include_tsm", gui_state)

            # Saving via save_runner_config or apply_gui_values never persists include_tsm or tsm source
            save_runner_config(
                {"source": "tsm", "include_tsm": True, "region": "us"},
                path=cfg_file,
            )
            saved_raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_raw["source"], "blizzard")
            self.assertNotIn("include_tsm", saved_raw)

            res = apply_gui_values(
                {"source": "both", "include_tsm": True, "retention_days": 45},
                runner_config_path=cfg_file,
                house_map_path=hmap_file,
                apply_task=False,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["config"]["source"], "blizzard")
            self.assertNotIn("include_tsm", res["config"])


class TestLegacyTsmPurge(unittest.TestCase):
    def test_purge_legacy_tsm_data_auto_and_idempotent_preserves_blizzard_data(self) -> None:
        base_ts = int(datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite3"

            # 1. Seed a clean Blizzard DB first, then inject legacy region_sales table & TSM rows directly
            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 3600,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 80000,
                            "market_value": 82000,
                            "qty": 10,
                            "num_auctions": 4,
                            "depth_tiers": [(80000, 4), (85000, 6)],
                        }
                    ],
                    tz=timezone.utc,
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    base_ts - 3600,
                    [(1, 13468, 80000, 5, "VERY_LONG")],
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    base_ts,
                    [(1, 13468, 82000, 2, "VERY_LONG")],
                )
                db.rebuild_heatmaps("Normal-Horde", now_ts=base_ts, retention_days=30)
                db.set_http_cache(
                    "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu",
                    "Sat, 21 Nov 2026 23:00:00 GMT",
                    '"blizz-etag"',
                    updated_at=base_ts,
                )

            # Inject legacy region_sales table + TSM rows across snapshots, item_latest, sync_runs, http_cache
            raw = sqlite3.connect(str(db_path))
            raw.executescript(
                """
                CREATE TABLE region_sales (
                    region_key TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    region_sale INTEGER NOT NULL DEFAULT 0,
                    sold_per_day_x1000 INTEGER NOT NULL DEFAULT 0,
                    sale_rate_x1000 INTEGER NOT NULL DEFAULT 0,
                    region_market INTEGER NOT NULL DEFAULT 0,
                    region_historical INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (region_key, item_id)
                );
                INSERT INTO region_sales VALUES ('Forever-EU', 13468, 90000, 50000, 400, 88000, 85000, 1795309007);
                INSERT INTO snapshots VALUES ('Normal-Horde', 99999, 1795300000, 0, 12, 'tsm', 1000, 1000, 1000, 1000, 5, 5);
                INSERT INTO snapshots VALUES ('Normal-Horde', 99998, 1795300000, 0, 12, 'tsm_region_sale', 2000, 2000, 2000, 2000, 2, 2);
                INSERT INTO item_latest VALUES ('Normal-Horde', 99999, 1795300000, 'tsm', 1000, 1000, 1000, 1000, 5, 5);
                INSERT INTO item_latest VALUES ('TSM-Only', 88888, 1795300000, 'tsm_region_sale', 2000, 2000, 2000, 2000, 2, 2);
                INSERT INTO sync_runs (started_at, finished_at, source, economy_key, snapshot_ts, items_ingested, status, message)
                    VALUES (1795300000, 1795300001, 'tsm', 'Normal-Horde', 1795300000, 1, 'ok', '');
                INSERT INTO sync_runs (started_at, finished_at, source, economy_key, snapshot_ts, items_ingested, status, message)
                    VALUES (1795300000, 1795300001, 'tsm_region_sale', 'Forever-EU', 1795300000, 1, 'ok', '');
                INSERT INTO http_cache VALUES ('file://tsm_appdata', 'C:\\TSM\\AppData.lua', '123:456', 1795300000);
                DELETE FROM builder_meta WHERE key = 'legacy_tsm_purged';
                """
            )
            raw.commit()
            raw.close()

            # 2. Re-opening SnapshotDB auto-purges all legacy TSM artifacts while preserving 100% of Blizzard data
            with SnapshotDB(db_path) as db:
                tables = {
                    str(r[0])
                    for r in db.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertNotIn("region_sales", tables)
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM snapshots WHERE source IN ('tsm', 'tsm_region_sale')"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM item_latest WHERE source IN ('tsm', 'tsm_region_sale')"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM sync_runs WHERE source IN ('tsm', 'tsm_region_sale')"
                    ).fetchone()[0],
                    0,
                )
                self.assertIsNone(db.get_http_cache("file://tsm_appdata"))

                # 100% of Blizzard data preserved untouched!
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM snapshots WHERE source = 'blizzard'"
                    ).fetchone()[0],
                    1,
                )
                lotus = db.get_item_latest("Normal-Horde", 13468)
                self.assertIsNotNone(lotus)
                self.assertEqual(lotus["source"], "blizzard")
                self.assertEqual(lotus["min_buyout"], 80000)
                self.assertEqual(
                    db.get_item_depth("Normal-Horde", 13468)["tiers"],
                    [(80000, 4), (85000, 6)],
                )
                self.assertIsNotNone(db.get_item_velocity("Normal-Horde", 13468))
                self.assertIn(13468, db.get_heatmap_cells("Normal-Horde"))
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM sync_runs WHERE source = 'blizzard'"
                    ).fetchone()[0],
                    1,
                )
                self.assertIsNotNone(
                    db.get_http_cache(
                        "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu"
                    )
                )

                # 3. Direct call on already-clean DB is idempotent (0 deletions)
                res_idem = db.purge_legacy_tsm_data()
                self.assertEqual(
                    res_idem,
                    {
                        "dropped_region_sales": False,
                        "snapshots_deleted": 0,
                        "item_latest_deleted": 0,
                        "sync_runs_deleted": 0,
                        "http_cache_deleted": 0,
                    },
                )


class TestBlizzardHistoricalAndUnlistedRetention(unittest.TestCase):
    def test_recompute_blizzard_historical_median_outliers_and_stale_clearing(self) -> None:
        base_ts = int(datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "hist.sqlite3") as db:
                # Item 13468 (odd count=5 hours across multiple days, 1 extreme spike + same-hour dedup)
                # Day -5 hour A: two polls in same hour -> latest (70000) wins
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 5 * 86400,
                    [{"item_id": 13468, "min_buyout": 10000, "market_value": 10000, "qty": 5, "num_auctions": 2}],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 5 * 86400 + 1800,
                    [{"item_id": 13468, "min_buyout": 68000, "market_value": 70000, "qty": 6, "num_auctions": 2}],
                    tz=timezone.utc,
                )
                # Other 4 hours: 75000, 80000, 85000, and manipulation spike 9999999
                # Sorted hourly prices: [70000, 75000, 80000, 85000, 9999999] -> exact median = 80000
                for d_off, mv in ((4, 75000), (3, 80000), (2, 85000), (1, 9999999)):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        base_ts - d_off * 86400,
                        [{"item_id": 13468, "min_buyout": mv, "market_value": mv, "qty": 5, "num_auctions": 2}],
                        tz=timezone.utc,
                    )

                # Item 14047 (even count=4 hours: [400, 500, 600, 50000] -> median = (500+600)/2 = 550)
                # Also tests fallback to min_buyout when market_value=0 on one hour
                for h_off, mb, mv in ((73, 400, 0), (49, 480, 500), (25, 590, 600), (1, 50000, 50000)):
                    res_i = db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        base_ts - h_off * 3600,
                        [{"item_id": 14047, "min_buyout": mb, "market_value": mv, "qty": 20, "num_auctions": 3}],
                        tz=timezone.utc,
                    )
                    self.assertEqual(res_i["status"], "ok")

                # Item 20001: stale Blizzard row with historical=99999 but only snapshot is 35d old (>30d)
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 35 * 86400,
                    [{"item_id": 20001, "min_buyout": 5000, "market_value": 5000, "historical": 99999, "qty": 2, "num_auctions": 1}],
                    tz=timezone.utc,
                )

                updated = db.recompute_blizzard_historical(
                    "Normal-Horde", now_ts=base_ts, retention_days=30
                )
                # 13468, 14047 updated + 20001 cleared = 3
                self.assertEqual(updated, 3)

                self.assertEqual(db.get_item_latest("Normal-Horde", 13468)["historical"], 80000)
                self.assertEqual(db.get_item_latest("Normal-Horde", 14047)["historical"], 550)
                self.assertEqual(db.get_item_latest("Normal-Horde", 20001)["historical"], 0)

    def test_recompute_historical_runs_on_force_and_http_304(self) -> None:
        base_ts = int(datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "force304.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"

            with SnapshotDB(db_path) as db:
                # Seed 3 Blizzard hours without computing historical yet
                for d_off, mv in ((3, 60000), (2, 70000), (1, 90000)):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        base_ts - d_off * 86400,
                        [{"item_id": 13468, "min_buyout": mv, "market_value": mv, "qty": 5, "num_auctions": 2}],
                        tz=timezone.utc,
                    )
                self.assertEqual(db.get_item_latest("Normal-Horde", 13468)["historical"], 0)

            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            out_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", out_buf),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch(
                    "snapshot_builder.__main__.poll_blizzard",
                    return_value={"status": "not_modified", "reason": "1 house(s) returned 304 Not Modified", "economies": {}},
                ),
                mock.patch("snapshot_builder.__main__.time.time", return_value=float(base_ts)),
            ):
                rc = cli_main(
                    [
                        "sync",
                        "--source",
                        "blizzard",
                        "--force",
                        "--db",
                        str(db_path),
                        "--out-dir",
                        str(out_dir),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc, 0)
            with SnapshotDB(db_path) as db:
                latest = db.get_item_latest("Normal-Horde", 13468)
                self.assertEqual(latest["source"], "blizzard")
                self.assertEqual(latest["historical"], 70000)
            self.assertTrue((out_dir / "SnapshotData.lua").is_file())

    def test_mark_unlisted_blizzard_items_guard_zeroing_retention_and_depth_cleanup(self) -> None:
        base_ts = int(datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "unlisted.sqlite3") as db:
                # Item 13468: active in new poll
                # Item 14047: unlisted for 5 days (retained, zeroed live fields, valuation preserved)
                # Item 20002: unlisted for 15 days (>14d, deleted)
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 15 * 86400,
                    [
                        {
                            "item_id": 20002,
                            "min_buyout": 2000,
                            "market_value": 2500,
                            "historical": 2400,
                            "qty": 3,
                            "num_auctions": 1,
                            "depth_tiers": [(2000, 3)],
                        }
                    ],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts - 5 * 86400,
                    [
                        {
                            "item_id": 14047,
                            "min_buyout": 500,
                            "market_value": 600,
                            "historical": 580,
                            "recent_value": 610,
                            "qty": 40,
                            "num_auctions": 8,
                            "depth_tiers": [(500, 20), (600, 20)],
                        }
                    ],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    base_ts,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 80000,
                            "market_value": 82000,
                            "historical": 79000,
                            "qty": 10,
                            "num_auctions": 4,
                            "depth_tiers": [(80000, 4), (85000, 6)],
                        }
                    ],
                    tz=timezone.utc,
                )

                # Empty active_item_ids guard: must return (0, 0) and wipe nothing!
                self.assertEqual(
                    db.mark_unlisted_blizzard_items("Normal-Horde", base_ts, [], retention_days=14),
                    (0, 0),
                )
                self.assertEqual(
                    db.mark_unlisted_blizzard_items("Normal-Horde", base_ts, [0, -5], retention_days=14),
                    (0, 0),
                )
                self.assertEqual(db.get_item_latest("Normal-Horde", 14047)["qty"], 40)
                self.assertIsNotNone(db.get_item_latest("Normal-Horde", 20002))

                # Non-empty poll with only 13468 active:
                # 14047 zeroed (within 14d), 20002 deleted (>14d)
                zeroed, deleted = db.mark_unlisted_blizzard_items(
                    "Normal-Horde", base_ts, [13468], retention_days=14
                )
                self.assertEqual((zeroed, deleted), (1, 1))

                # Active item unchanged
                active = db.get_item_latest("Normal-Horde", 13468)
                self.assertEqual(active["min_buyout"], 80000)
                self.assertEqual(active["qty"], 10)
                self.assertEqual(active["num_auctions"], 4)

                # Unlisted within 14d: zeroed buyout/qty/num_auctions, preserved valuation + ts
                unlisted = db.get_item_latest("Normal-Horde", 14047)
                self.assertIsNotNone(unlisted)
                self.assertEqual(unlisted["min_buyout"], 0)
                self.assertEqual(unlisted["qty"], 0)
                self.assertEqual(unlisted["num_auctions"], 0)
                self.assertEqual(unlisted["market_value"], 600)
                self.assertEqual(unlisted["recent_value"], 610)
                self.assertEqual(unlisted["historical"], 580)
                self.assertEqual(unlisted["ts"], base_ts - 5 * 86400)

                # Unlisted >14d deleted
                self.assertIsNone(db.get_item_latest("Normal-Horde", 20002))

                # Calling again is idempotent (zeroed=0, deleted=0)
                self.assertEqual(
                    db.mark_unlisted_blizzard_items("Normal-Horde", base_ts, [13468], retention_days=14),
                    (0, 0),
                )

                # replace_economy=True clears stale depth tiers for unlisted items
                db.upsert_item_depth(
                    "Normal-Horde",
                    base_ts,
                    [{"item_id": 13468, "depth_tiers": [(80000, 4), (85000, 6)]}],
                    replace_economy=True,
                )
                self.assertIsNotNone(db.get_item_depth("Normal-Horde", 13468))
                self.assertIsNone(db.get_item_depth("Normal-Horde", 14047))
                self.assertIsNone(db.get_item_depth("Normal-Horde", 20002))


class TestStandaloneExportAndLua51(unittest.TestCase):
    def setUp(self) -> None:
        self._env_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._env_tmp.cleanup)
        base = Path(self._env_tmp.name)
        env_patch = mock.patch.dict(
            os.environ,
            {
                "MERCHANTMASTER_DATA_DIR": str(base / "data"),
                "MERCHANTMASTER_RUNNER_CONFIG": str(base / "data" / "runner_config.json"),
                "MERCHANTMASTER_CREDENTIALS_FILE": str(base / "data" / "credentials.env"),
                "MERCHANTMASTER_ADDONS_DIR": str(base / "AddOns"),
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_full_blizzard_poll_to_sqlite_to_lua_export_zero_tsm_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "standalone_exp.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0, nil, nil, nil, true)\n'
                '\tI(14047, "Runecloth", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            t0 = int(datetime(2026, 11, 18, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            t1 = int(datetime(2026, 11, 20, 14, 0, 0, tzinfo=timezone.utc).timestamp())
            t2 = int(datetime(2026, 11, 22, 18, 0, 0, tzinfo=timezone.utc).timestamp())

            polls = [
                {
                    "status": "ok",
                    "reason": "",
                    "economies": {
                        "Normal-Horde": {
                            "snapshot_ts": t0,
                            "source": "blizzard",
                            "items": [
                                {"item_id": 13468, "min_buyout": 70000, "market_value": 72000, "qty": 10, "num_auctions": 4, "depth_tiers": [(70000, 10)]},
                                {"item_id": 14047, "min_buyout": 500, "market_value": 520, "qty": 30, "num_auctions": 5, "depth_tiers": [(500, 30)]},
                            ],
                            "lots": [(1, 13468, 70000, 10, "LONG"), (2, 14047, 500, 30, "LONG")],
                        }
                    },
                },
                {
                    "status": "ok",
                    "reason": "",
                    "economies": {
                        "Normal-Horde": {
                            "snapshot_ts": t1,
                            "source": "blizzard",
                            "items": [
                                {"item_id": 13468, "min_buyout": 80000, "market_value": 82000, "qty": 8, "num_auctions": 3, "depth_tiers": [(80000, 8)]},
                            ],
                            "lots": [(1, 13468, 80000, 8, "LONG")],
                        }
                    },
                },
                {
                    "status": "ok",
                    "reason": "",
                    "economies": {
                        "Normal-Horde": {
                            "snapshot_ts": t2,
                            "source": "blizzard",
                            "items": [
                                {"item_id": 13468, "min_buyout": 90000, "market_value": 92000, "qty": 6, "num_auctions": 2, "depth_tiers": [(90000, 6)]},
                            ],
                            "lots": [(1, 13468, 90000, 6, "LONG")],
                        }
                    },
                },
            ]

            for snap_ts, poll_res in zip((t0, t1, t2), polls):
                out_buf = io.StringIO()
                with (
                    mock.patch("sys.stdout", out_buf),
                    mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=poll_res),
                    mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                    mock.patch("snapshot_builder.__main__.time.time", return_value=float(snap_ts)),
                    mock.patch("snapshot_builder.lua_exporter.task_status", return_value={}),
                ):
                    rc = cli_main(
                        [
                            "sync",
                            "--db",
                            str(db_path),
                            "--out-dir",
                            str(out_dir),
                            "--log-file",
                            str(log_file),
                        ]
                    )
                self.assertEqual(rc, 0)

            with SnapshotDB(db_path) as db:
                self.assertEqual(db.get_economies(), ["Normal-Horde"])
                self.assertEqual(db.get_economy_source_label("Normal-Horde"), "blizzard")
                latest_ids = [r["item_id"] for r in db.get_latest_items("Normal-Horde")]
                self.assertEqual(latest_ids, [13468, 14047])
                self.assertEqual(db.get_meta("last_export_mode"), "blizzard")

                # Re-export cleanly with explicit catalog_path and skip_task_status
                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=t2,
                    system_overrides={"skip_task_status": True},
                )
                self.assertEqual(list(res["economies"].keys()), ["Normal-Horde"])
                nh = res["economies"]["Normal-Horde"]
                self.assertEqual(nh["source"], "blizzard")
                self.assertEqual(nh["item_count"], 2)
                self.assertEqual(nh["depth_count"], 1)
                self.assertNotIn("regsale_count", nh)

            snap_lua = out_dir / "SnapshotData.lua"
            raw = snap_lua.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(all(b < 128 for b in raw))
            snap_txt = raw.decode("ascii")
            # Zero TSM references anywhere in exported SnapshotData.lua
            for forbidden in (
                "TSM",
                "tsm",
                "REGSALE",
                "regSaleCount",
                "includeTsm",
                "tsmRuns",
                "regsaleRuns",
                "region_sales",
            ):
                self.assertNotIn(forbidden, snap_txt)

            # Verify real Lua 5.1 load & wire payload decoding
            self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
            harness = tmp_path / "verify_standalone.lua"
            harness.write_text(
                r"""
local byTag = {}
local calls = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    calls[#calls + 1] = { tag = tag, econ = econ, data = data }
    byTag[tag] = data
end
local function decodeB32(val)
    if not val or val == "" then return 0 end
    if #val > 6 then
        local lo = tonumber(string.sub(val, -6), 32)
        local hi = tonumber(string.sub(val, 1, -7), 32)
        return lo + hi * 1073741824
    end
    return tonumber(val, 32) or 0
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)

assert(byTag["REGSALE"] == nil, "REGSALE must not be emitted")
local sysFn = assert(loadstring(byTag["SYSTEM"]))
setfenv(sysFn, {})
local sys = sysFn()
assert(sys.sourceMode == "blizzard", "expected sourceMode=blizzard")
assert(sys.includeTsm == nil and sys.tsmRuns == nil and sys.regsaleRuns == nil, "TSM fields leaked in SYSTEM")
assert(#sys.tables == 13, "expected 13 tables, got " .. tostring(#sys.tables))

local metaFn = assert(loadstring(byTag["META"]))
setfenv(metaFn, {})
local meta = metaFn()
assert(meta.source == "blizzard", "expected source=blizzard, got " .. tostring(meta.source))
assert(meta.regSaleCount == nil, "expected regSaleCount=nil, got " .. tostring(meta.regSaleCount))
assert(meta.itemCount == 2, "expected itemCount=2, got " .. tostring(meta.itemCount))
assert(meta.depthCount == 1, "expected depthCount=1, got " .. tostring(meta.depthCount))

local latest = {}
for rec in string.gmatch(byTag["LATEST"], "[^;]+") do
    local id, minB, mktB, histB, qtyB, numB, dtB = string.match(rec, "^(%d+):([^,]+),([^,]+),([^,]+),([^,]+),([^,]+),([^,]+)$")
    assert(id, "bad LATEST rec: " .. rec)
    latest[tonumber(id)] = {
        minB = decodeB32(minB),
        mktB = decodeB32(mktB),
        histB = decodeB32(histB),
        qty = decodeB32(qtyB),
        num = decodeB32(numB),
        dt = decodeB32(dtB),
    }
end
-- 13468: active, median([72000, 82000, 92000]) == 82000
assert(latest[13468].minB == 90000 and latest[13468].mktB == 92000 and latest[13468].histB == 82000)
assert(latest[13468].qty == 6 and latest[13468].num == 2 and latest[13468].dt == 0)
-- 14047: unlisted within 14d -> minB=0, qty=0, num=0, mktB=520, histB=520, dt > 0
assert(latest[14047].minB == 0 and latest[14047].qty == 0 and latest[14047].num == 0)
assert(latest[14047].mktB == 520 and latest[14047].histB == 520 and latest[14047].dt > 0)

-- DEPTH contains only active 13468, not unlisted 14047
assert(string.find(byTag["DEPTH"], "13468:", 1, true) ~= nil)
assert(string.find(byTag["DEPTH"], "14047:", 1, true) == nil)
print("LUA51_STANDALONE_OK")
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    str(LUA_EXE),
                    str(harness),
                    str(out_dir / "MerchantMaster_Snapshots.lua"),
                    str(snap_lua),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Lua 5.1 failed: stdout={proc.stdout!r} stderr={proc.stderr!r}",
            )
            self.assertIn("LUA51_STANDALONE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
