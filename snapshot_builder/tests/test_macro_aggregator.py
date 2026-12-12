"""Unit tests for Formula Council v3 Realm Market macro_aggregator & FIFO/partial-stack flow."""

from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from snapshot_builder.blizzard_poller import _parse_blizzard_auctions
from snapshot_builder.db import SnapshotDB
from snapshot_builder.lua_exporter import export_snapshot_lua
from snapshot_builder.macro_aggregator import (
    SEGMENTS,
    build_macro_summary,
    classify_item_segments,
    format_macro_lua_payload,
    winsorized_log_stats,
)


class TestMacroAggregator(unittest.TestCase):
    def test_7_segment_taxonomy_and_rod_exclusion(self) -> None:
        cmap = {
            1728: (2, 7),
            14153: (4, 1),
            13512: (0, 0),
            14156: (1, 11),
            13468: (7, 9),
            12359: (7, 7),
            16203: (7, 12),
            16206: (7, 12),  # Arcanite Rod -> excluded from enchanting
            14047: (7, 5),   # Cloth -> all only
        }
        self.assertEqual(classify_item_segments(1728, cmap), ("all", "equipment"))
        self.assertEqual(classify_item_segments(14153, cmap), ("all", "equipment"))
        self.assertEqual(classify_item_segments(13512, cmap), ("all", "consumables"))
        self.assertEqual(classify_item_segments(14156, cmap), ("all", "bags"))
        self.assertEqual(classify_item_segments(13468, cmap), ("all", "herbs"))
        self.assertEqual(classify_item_segments(12359, cmap), ("all", "ores"))
        self.assertEqual(classify_item_segments(248820, cmap), ("all", "ores"))
        self.assertEqual(classify_item_segments(16203, cmap), ("all", "enchanting"))
        self.assertEqual(classify_item_segments(16206, cmap), ("all",))
        self.assertEqual(classify_item_segments(14047, cmap), ("all",))

    def test_micro_front_trim_ignores_single_bait_stack(self) -> None:
        # 1 unit @ 100c bait + 99 units @ 1000c
        comm = [
            {"auction_id": 1, "item": {"id": 13468}, "unit_price": 100, "quantity": 1, "time_left": "LONG"},
            {"auction_id": 2, "item": {"id": 13468}, "unit_price": 1000, "quantity": 99, "time_left": "LONG"},
        ]
        items, _ = _parse_blizzard_auctions(None, comm)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["min_buyout"], 100)
        self.assertEqual(items[0]["market_value"], 1000)

    def test_winsorized_log_sd_never_produces_negative_bands(self) -> None:
        vals = [math.log(100), math.log(100), math.log(100), math.log(9500)]
        mu, sd = winsorized_log_stats(vals, math.log(1.05))
        lo = math.exp(mu - 2 * sd)
        self.assertGreater(lo, 0.0)

    def test_fifo_ceiling_partial_shrink_and_short_expired_flow(self) -> None:
        t0 = 1_796_000_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "flow.sqlite3") as db:
                # Black Lotus (13468) multi-unit commodity:
                # - aid 10: qty 10 -> shrinks to 6 (4 sold, w=1.0)
                # - aid 11: qty 5 @ 500c untouched -> survives as p_surv = 500c
                # - aid 12: qty 8 @ 800c (> p_surv=500) vanishes -> FIFO ceiling => 100% cancelled (0 sold!)
                # - aid 13: qty 4 @ 400c SHORT vanishes -> short_expired = 4
                lots_t0 = [
                    (10, 13468, 500, 10, "LONG"),
                    (11, 13468, 500, 5, "VERY_LONG"),
                    (12, 13468, 800, 8, "LONG"),
                    (13, 13468, 400, 4, "SHORT"),
                ]
                db.record_blizzard_lots("Normal-Horde", t0, lots_t0)

                lots_t1 = [
                    (10, 13468, 500, 6, "LONG"),
                    (11, 13468, 500, 5, "VERY_LONG"),
                    (14, 13468, 520, 7, "LONG"),  # fresh listing (+7 new)
                ]
                db.record_blizzard_lots("Normal-Horde", t1, lots_t1)

                obs = db.conn.execute(
                    "SELECT raw_vanished, weighted_sold FROM velocity_obs WHERE economy_key='Normal-Horde' AND item_id=13468 AND ts=?",
                    (t1,),
                ).fetchone()
                self.assertEqual(int(obs["raw_vanished"]), 12)
                self.assertAlmostEqual(float(obs["weighted_sold"]), 4.0)

                seg = db.conn.execute(
                    "SELECT * FROM segment_flow_obs WHERE economy_key='Normal-Horde' AND ts=? AND segment_key='herbs'",
                    (t1,),
                ).fetchone()
                self.assertIsNotNone(seg)
                self.assertEqual(int(seg["new_qty"]), 7)
                self.assertAlmostEqual(float(seg["est_sold"]), 4.0)
                self.assertAlmostEqual(float(seg["est_cancelled"]), 8.0)
                self.assertEqual(int(seg["short_expired"]), 4)

    def test_macro_summary_and_lua_export_round_trip(self) -> None:
        base_ts = 1_795_500_000
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "macro.sqlite3"
            out_dir = Path(tmp) / "addon"
            with SnapshotDB(db_path) as db:
                for h in range(48):
                    ts = base_ts + h * 3600
                    p_lotus = 50000 + (3000 if (h % 24) in (12, 13, 14) else 0)
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        ts,
                        [
                            {
                                "item_id": 13468,
                                "min_buyout": p_lotus,
                                "market_value": p_lotus,
                                "historical": 50000,
                                "recent_value": p_lotus,
                                "qty": 40 + (h % 24) * 3,
                                "num_auctions": 10 + (h % 24),
                            },
                            {
                                "item_id": 1728,
                                "min_buyout": 900000,
                                "market_value": 900000,
                                "historical": 900000,
                                "recent_value": 900000,
                                "qty": 2,
                                "num_auctions": 2,
                            },
                        ],
                    )
                db.rebuild_heatmaps("Normal-Horde", now_ts=base_ts + 47 * 3600)
                db.set_meta("heatmap_mode:Normal-Horde", "blizzard")
                summary = build_macro_summary(db.conn, "Normal-Horde", now_ts=base_ts + 47 * 3600)
                self.assertIsNotNone(summary)
                assert summary is not None
                self.assertEqual(len(summary["ts"]), 48)
                for seg in SEGMENTS:
                    sd = summary["d"][seg]
                    self.assertEqual(len(sd["idx10"]), 48)
                    self.assertTrue(all(lo > 0 and hi >= lo for lo, hi in zip(sd["bLo10"], sd["bHi10"])))
                    self.assertTrue(all(-1000 <= m <= 1000 for m in sd["mood1000"]))
                lua_payload = format_macro_lua_payload(summary)
                self.assertIn("idx10=", lua_payload)

                res = export_snapshot_lua(db=db, out_dir=out_dir, now_ts=base_ts + 47 * 3600, strict_catalog=False)
                lua_txt = (out_dir / "SnapshotData.lua").read_text(encoding="utf-8")
                self.assertIn('LoadSnapshots("MACRO", "Normal-Horde"', lua_txt)
                self.assertGreater(res["bytes"], 100)

    def test_mood_sign_troll_weight_guard_and_hourly_act_flow(self) -> None:
        base_ts = 1_795_500_000
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "macro_fix.sqlite3"
            with SnapshotDB(db_path) as db:
                # 72 hours: first 48 steady balanced, then sharp cheap+flood buyer window,
                # plus a 10M gold zero-sale troll item 9484 spiked on the final hour.
                for h in range(72):
                    ts = base_ts + h * 3600
                    is_buy_win = h >= 64
                    p_lotus = 35000 if is_buy_win else 50000
                    q_lotus = 300 if is_buy_win else 40
                    a_lotus = 90 if is_buy_win else 10
                    p_troll = 10_000_000_0000 if h == 71 else 99_999_999_0000
                    rows = [
                        {
                            "item_id": 13468,
                            "min_buyout": p_lotus,
                            "market_value": p_lotus,
                            "historical": 50000,
                            "recent_value": p_lotus,
                            "qty": q_lotus,
                            "num_auctions": a_lotus,
                        },
                        {
                            "item_id": 1728,
                            "min_buyout": 900000,
                            "market_value": 900000,
                            "historical": 900000,
                            "recent_value": 900000,
                            "qty": 2,
                            "num_auctions": 2,
                        },
                        {
                            "item_id": 9484,
                            "min_buyout": p_troll,
                            "market_value": p_troll,
                            "historical": p_troll,
                            "recent_value": p_troll,
                            "qty": 1,
                            "num_auctions": 1,
                        },
                    ]
                    for sid in range(10000, 10020):
                        sp = 10000 + (sid - 10000) * 500
                        rows.append(
                            {
                                "item_id": sid,
                                "min_buyout": sp,
                                "market_value": sp,
                                "historical": sp,
                                "recent_value": sp,
                                "qty": 10,
                                "num_auctions": 5,
                            }
                        )
                    db.ingest_snapshot("Normal-Horde", "blizzard", ts, rows)
                    if h > 0:
                        with db.conn:
                            db.conn.execute(
                                """
                                INSERT OR REPLACE INTO segment_flow_obs (
                                    economy_key, ts, segment_key, dt_hours,
                                    active_lots, moving_items, new_qty, est_sold,
                                    est_cancelled, short_expired
                                ) VALUES (?, ?, 'all', 2.0, ?, 1, 200, 100.0, 50.0, 50)
                                """,
                                ("Normal-Horde", ts, a_lotus + 3),
                            )

                summary = build_macro_summary(db.conn, "Normal-Horde", now_ts=base_ts + 71 * 3600)
                assert summary is not None
                self.assertEqual(summary["v"], 4)
                all_seg = summary["d"]["all"]
                cur = all_seg["cur"]
                # Low price + high stock must yield negative mood (Buyer's Market)
                self.assertLessEqual(cur["mood1000"], -150)
                self.assertEqual(cur["mLbl"], "Buyer's Market")
                # Hourly normalization with dt_hours=2.0: 200->100, 100->50, 50->25, 50->25, act=200
                self.assertEqual(all_seg["newQ"][-1], 100)
                self.assertEqual(all_seg["sold"][-1], 50)
                self.assertEqual(all_seg["canc"][-1], 25)
                self.assertEqual(all_seg["exp"][-1], 25)
                self.assertEqual(cur["vel"], 50)
                self.assertEqual(cur["act"], 200)
                # Zero-sale 9484 dropping 10x cannot crash index below 65
                self.assertGreater(cur["idx10"], 650)

    def test_meta_payload_round_trips_segment_flow_obs(self) -> None:
        t1 = 1_795_503_600
        with tempfile.TemporaryDirectory() as tmp:
            src_db = Path(tmp) / "src.sqlite3"
            dst_db = Path(tmp) / "dst.sqlite3"
            with SnapshotDB(src_db) as sdb:
                with sdb.conn:
                    sdb.conn.execute(
                        """
                        INSERT INTO segment_flow_obs (
                            economy_key, ts, segment_key, dt_hours,
                            active_lots, moving_items, new_qty, est_sold,
                            est_cancelled, short_expired
                        ) VALUES ('Normal-Horde', ?, 'all', 1.0, 500, 40, 120, 45.0, 30.0, 25)
                        """,
                        (t1,),
                    )
                meta = sdb.export_latest_meta_payload()
                self.assertIn("segment_flow", meta)
                self.assertEqual(len(meta["segment_flow"]), 1)
            with SnapshotDB(dst_db) as ddb:
                ddb.ingest_latest_meta_payload(meta)
                row = ddb.conn.execute(
                    "SELECT est_sold, new_qty FROM segment_flow_obs WHERE economy_key='Normal-Horde' AND ts=? AND segment_key='all'",
                    (t1,),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertAlmostEqual(float(row["est_sold"]), 45.0)
                self.assertEqual(int(row["new_qty"]), 120)


if __name__ == "__main__":
    unittest.main()
