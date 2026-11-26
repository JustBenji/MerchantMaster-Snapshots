"""Unit tests for latest-only multi-house comparison snapshots."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from snapshot_builder.__main__ import main as cli_main
from snapshot_builder.config import (
    load_blizzard_compare_house_map,
    save_blizzard_compare_house_map,
)
from snapshot_builder.db import SnapshotDB
from snapshot_builder.lua_exporter import export_snapshot_lua


class TestCompareHouses(unittest.TestCase):
    def test_compare_house_map_save_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "compare_houses.json"
            sample = {
                (2, 111): "Normal-Alliance",
                (1, 113): "PvP-Horde",
                (1, 116): "PvP-Blackwater",
            }
            written = save_blizzard_compare_house_map(sample, path=cfg_path)
            self.assertEqual(written, cfg_path)
            loaded = load_blizzard_compare_house_map(raw=None, default_path=cfg_path)
            self.assertEqual(loaded, sample)

            inline = load_blizzard_compare_house_map(
                raw='{"3:120":"RP-Horde"}', default_path=cfg_path
            )
            self.assertEqual(inline, {(3, 120): "RP-Horde"})

    def test_ingest_latest_only_replaces_rows_with_zero_history_and_exports_latest(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "cmp.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            t1 = int(datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc).timestamp())
            t2 = t1 + 3600

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    economy_key="Normal-Horde",
                    source="blizzard",
                    snapshot_ts=t1,
                    rows=[
                        {
                            "item_id": 13468,
                            "min_buyout": 70000,
                            "market_value": 75000,
                            "qty": 200,
                            "num_auctions": 40,
                        }
                    ],
                )
                r1 = db.ingest_latest_only(
                    economy_key="Normal-Alliance",
                    source="blizzard",
                    snapshot_ts=t1,
                    rows=[
                        {
                            "item_id": 13468,
                            "min_buyout": 81000,
                            "market_value": 82000,
                            "qty": 150,
                            "num_auctions": 30,
                        },
                        {
                            "item_id": 12360,
                            "min_buyout": 420000,
                            "market_value": 425000,
                            "qty": 50,
                            "num_auctions": 45,
                        },
                    ],
                )
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(r1["items_ingested"], 2)

                # Re-ingest at t2 without 12360 -> 12360 must be removed from item_latest.
                r2 = db.ingest_latest_only(
                    economy_key="Normal-Alliance",
                    source="blizzard",
                    snapshot_ts=t2,
                    rows=[
                        {
                            "item_id": 13468,
                            "min_buyout": 79000,
                            "market_value": 80000,
                            "qty": 160,
                            "num_auctions": 32,
                        }
                    ],
                )
                self.assertEqual(r2["status"], "ok")
                self.assertEqual(r2["items_ingested"], 1)

                for table in (
                    "snapshots",
                    "heatmap_cells",
                    "item_depth",
                    "prev_blizzard_lots",
                    "velocity_obs",
                    "item_velocity",
                ):
                    cnt = db.conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE economy_key = ?",
                        ("Normal-Alliance",),
                    ).fetchone()[0]
                    self.assertEqual(cnt, 0, f"Expected 0 rows in {table} for compare house")

                latest_rows = db.get_latest_items("Normal-Alliance")
                self.assertEqual(len(latest_rows), 1)
                self.assertEqual(latest_rows[0]["item_id"], 13468)
                self.assertEqual(latest_rows[0]["min_buyout"], 79000)

                cat_file = tmp_path / "Data_Recipes.lua"
                cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
                exp = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    now_ts=t2,
                )
                self.assertFalse(exp["truncated"])
                self.assertIn("Normal-Horde", exp["economies"])
                self.assertIn("Normal-Alliance", exp["economies"])
                self.assertGreater(exp["economies"]["Normal-Horde"]["heat24_count"], 0)
                self.assertEqual(exp["economies"]["Normal-Alliance"]["heat24_count"], 0)
                self.assertEqual(exp["economies"]["Normal-Alliance"]["heatmap_count"], 0)

                lua_text = (out_dir / "SnapshotData.lua").read_text(encoding="utf-8")
                self.assertIn('LoadSnapshots("LATEST", "Normal-Alliance"', lua_text)
                self.assertNotIn('LoadSnapshots("HEAT24", "Normal-Alliance"', lua_text)

    def test_cli_sync_polls_primary_with_lots_and_compare_without_lots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "sync.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"
            ts = int(datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc).timestamp())

            primary_map = {(2, 114): "Normal-Horde"}
            compare_map = {
                (2, 114): "Normal-Horde",  # duplicate of primary: must be filtered out
                (2, 111): "Normal-Alliance",
                (1, 116): "PvP-Blackwater",
            }
            calls = []

            def fake_poll(
                db=None,
                region="eu",
                house_map=None,
                transport=None,
                force=False,
                include_lots=True,
            ):
                calls.append((dict(house_map or {}), include_lots))
                if include_lots:
                    return {
                        "status": "ok",
                        "reason": "",
                        "economies": {
                            "Normal-Horde": {
                                "snapshot_ts": ts,
                                "source": "blizzard",
                                "items": [
                                    {
                                        "item_id": 13468,
                                        "min_buyout": 70000,
                                        "market_value": 75000,
                                        "qty": 200,
                                        "num_auctions": 40,
                                        "depth_tiers": [(70000, 40)],
                                    }
                                ],
                                "lots": [(1, 13468, 70000, 40, "LONG")],
                            }
                        },
                    }
                return {
                    "status": "ok",
                    "reason": "",
                    "economies": {
                        "Normal-Alliance": {
                            "snapshot_ts": ts,
                            "source": "blizzard",
                            "items": [
                                {
                                    "item_id": 13468,
                                    "min_buyout": 82000,
                                    "market_value": 84000,
                                    "qty": 150,
                                    "num_auctions": 25,
                                }
                            ],
                            "lots": [],
                        },
                        "PvP-Blackwater": {
                            "snapshot_ts": ts,
                            "source": "blizzard",
                            "items": [
                                {
                                    "item_id": 13468,
                                    "min_buyout": 95000,
                                    "market_value": 95000,
                                    "qty": 12,
                                    "num_auctions": 5,
                                }
                            ],
                            "lots": [],
                        },
                    },
                }

            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            out_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", out_buf),
                mock.patch(
                    "snapshot_builder.__main__.DEFAULT_CATALOG_PATH",
                    cat_file,
                ),
                mock.patch(
                    "snapshot_builder.__main__.load_blizzard_house_map",
                    return_value=primary_map,
                ),
                mock.patch(
                    "snapshot_builder.__main__.load_blizzard_compare_house_map",
                    return_value=compare_map,
                ),
                mock.patch(
                    "snapshot_builder.__main__.poll_blizzard",
                    side_effect=fake_poll,
                ),
                mock.patch(
                    "snapshot_builder.__main__.time.time",
                    return_value=float(ts),
                ),
            ):
                rc = cli_main(
                    [
                        "sync",
                        "--source",
                        "blizzard",
                        "--db",
                        str(db_path),
                        "--out-dir",
                        str(out_dir),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], ({(2, 114): "Normal-Horde"}, True))
            self.assertEqual(
                calls[1],
                ({(2, 111): "Normal-Alliance", (1, 116): "PvP-Blackwater"}, False),
            )

            with SnapshotDB(db_path) as db:
                snaps_horde = db.conn.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE economy_key = 'Normal-Horde'"
                ).fetchone()[0]
                snaps_ally = db.conn.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE economy_key = 'Normal-Alliance'"
                ).fetchone()[0]
                latest_ally = db.get_latest_items("Normal-Alliance")
                self.assertGreater(snaps_horde, 0)
                self.assertEqual(snaps_ally, 0)
                self.assertEqual(len(latest_ally), 1)
                self.assertEqual(latest_ally[0]["min_buyout"], 82000)

            lua_text = (out_dir / "SnapshotData.lua").read_text(encoding="utf-8")
            self.assertIn('LoadSnapshots("LATEST", "Normal-Horde"', lua_text)
            self.assertIn('LoadSnapshots("LATEST", "Normal-Alliance"', lua_text)
            self.assertIn('LoadSnapshots("LATEST", "PvP-Blackwater"', lua_text)


if __name__ == "__main__":
    unittest.main()
