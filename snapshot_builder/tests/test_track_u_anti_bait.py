"""Unit tests for Track U upstream anti-bait & wash-cancel hardening.

Covers:
  1. db.get_chronological_history HIST7D daily median of market_value
     (excluding qty == 1 hours when >= 6 multi-unit hours exist, suppressing
     23:02 UTC close-marking spikes while preserving fallbacks & schema).
  2. blizzard_poller cumulative micro-front trim (defeating 2-lot & staggered
     bait without trimming tiny books or real front supply) + 10-tier bucketed
     depth (exact rungs 1-3, 1% relative buckets for rungs 4-10, Lua export compat).
  3. db.record_blizzard_lots wash-cancel velocity hardening (>= 15% partial-shrink
     threshold, repost subtraction, and trailing-7d hourly median burst winsorization).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from snapshot_builder.blizzard_poller import (
    MAX_DEPTH_TIERS as POLLER_MAX_DEPTH_TIERS,
    _parse_blizzard_auctions,
    aggregate_blizzard_auctions,
)
from snapshot_builder.db import MAX_DEPTH_TIERS, SnapshotDB
from snapshot_builder.lua_exporter import _format_depth_entry, export_snapshot_lua


def _decode_base32(val: str) -> int:
    if not val:
        return 0
    return int(val, 32)


class TestTrackUCloseMarkingHist7d(unittest.TestCase):
    def test_hist7d_close_marking_2302_utc_spike_suppressed(self) -> None:
        # Anchor on 2026-12-20 12:00 UTC so 2026-12-19 is a completed prior UTC day (idx 6).
        now_ts = int(datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        day_ts = int(datetime(2026, 12, 19, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        day2_ts = int(datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc).timestamp())

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "close_mark.sqlite3") as db:
                # Day 2026-12-19: 23 normal hours @ 400c (qty=25) + 23:02 UTC 1u spike @ 390000c
                for h in range(23):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_ts + h * 3600 + 120,
                        [
                            {
                                "item_id": 5480,
                                "min_buyout": 395,
                                "market_value": 400,
                                "qty": 25,
                                "num_auctions": 6,
                            }
                        ],
                        tz=timezone.utc,
                    )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    day_ts + 23 * 3600 + 120,
                    [
                        {
                            "item_id": 5480,
                            "min_buyout": 390000,
                            "market_value": 390000,
                            "qty": 1,
                            "num_auctions": 1,
                        }
                    ],
                    tz=timezone.utc,
                )

                # Day 2026-12-18: even with a multi-unit (qty=10) 23:02 UTC close spike,
                # daily median over 24 hours still stays at normal 400c.
                for h in range(23):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day2_ts + h * 3600 + 120,
                        [
                            {
                                "item_id": 5480,
                                "min_buyout": 390,
                                "market_value": 400,
                                "qty": 30,
                                "num_auctions": 8,
                            }
                        ],
                        tz=timezone.utc,
                    )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    day2_ts + 23 * 3600 + 120,
                    [
                        {
                            "item_id": 5480,
                            "min_buyout": 200000,
                            "market_value": 200000,
                            "qty": 10,
                            "num_auctions": 2,
                        }
                    ],
                    tz=timezone.utc,
                )

                chron = db.get_chronological_history("Normal-Horde", now_ts=now_ts)
                self.assertEqual(
                    set(chron.keys()),
                    {
                        "start_hour",
                        "cur_hour",
                        "start_day",
                        "cur_day",
                        "hist24",
                        "hist7d",
                        "qty24",
                        "qty7d",
                    },
                )
                h7 = chron["hist7d"][5480]
                q7 = chron["qty7d"][5480]
                self.assertEqual(len(h7), 8)
                self.assertEqual(len(q7), 8)
                # idx 5 = 2026-12-18, idx 6 = 2026-12-19
                self.assertEqual(h7[5], 400)
                self.assertEqual(h7[6], 400)
                self.assertEqual(q7[6], 25)

    def test_hist7d_excludes_qty1_when_six_multi_unit_hours_exist_and_falls_back(
        self,
    ) -> None:
        now_ts = int(datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        day_a = int(datetime(2026, 12, 19, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        day_b = int(datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc).timestamp())
        day_c = int(datetime(2026, 12, 17, 0, 0, 0, tzinfo=timezone.utc).timestamp())

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "hist7d_fallback.sqlite3") as db:
                # Day A (idx 6): 12 qty==1 spike hours @ 50000c + 6 multi-unit hours @ 1000c
                # -> >= 6 multi-unit hours excludes all qty==1 hours -> median == 1000c!
                for h in range(12):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_a + h * 3600 + 60,
                        [
                            {
                                "item_id": 7001,
                                "min_buyout": 50000,
                                "market_value": 50000,
                                "qty": 1,
                                "num_auctions": 1,
                            }
                        ],
                        tz=timezone.utc,
                    )
                for h in range(12, 18):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_a + h * 3600 + 60,
                        [
                            {
                                "item_id": 7001,
                                "min_buyout": 950,
                                "market_value": 1000,
                                "qty": 10,
                                "num_auctions": 3,
                            }
                        ],
                        tz=timezone.utc,
                    )

                # Day B (idx 5): only 5 multi-unit hours (< 6) + 6 qty==1 hours
                # -> falls back to all 11 hours (no data dropped) -> median == 2000c.
                for h in range(5):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_b + h * 3600 + 60,
                        [
                            {
                                "item_id": 7001,
                                "min_buyout": 1000,
                                "market_value": 1000,
                                "qty": 5,
                                "num_auctions": 2,
                            }
                        ],
                        tz=timezone.utc,
                    )
                for h in range(5, 11):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_b + h * 3600 + 60,
                        [
                            {
                                "item_id": 7001,
                                "min_buyout": 2000,
                                "market_value": 2000,
                                "qty": 1,
                                "num_auctions": 1,
                            }
                        ],
                        tz=timezone.utc,
                    )

                # Day C (idx 4): rare BoE with market_value=0 and qty=1 -> falls back to min_buyout median
                for h, mb in enumerate((5000, 6000, 7000)):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        day_c + h * 3600 + 60,
                        [
                            {
                                "item_id": 7002,
                                "min_buyout": mb,
                                "market_value": 0,
                                "qty": 1,
                                "num_auctions": 1,
                            }
                        ],
                        tz=timezone.utc,
                    )

                chron = db.get_chronological_history("Normal-Horde", now_ts=now_ts)
                self.assertEqual(chron["hist7d"][7001][6], 1000)
                self.assertEqual(chron["qty7d"][7001][6], 10)
                self.assertEqual(chron["hist7d"][7001][5], 2000)
                self.assertEqual(chron["hist7d"][7002][4], 6000)
                self.assertEqual(chron["qty7d"][7002][4], 1)


class TestTrackUMicroFrontAndBucketedDepth(unittest.TestCase):
    def test_cumulative_micro_front_trim_defeats_two_lot_and_staggered_bait(
        self,
    ) -> None:
        # 2 separate 1u bait auctions at identical price 100c + 98u @ 1000c (bypassed old 1-lot trim!)
        same_price_two_lots = [
            {"id": 1, "item": {"id": 8170}, "unit_price": 100, "quantity": 1, "time_left": "LONG"},
            {"id": 2, "item": {"id": 8170}, "unit_price": 100, "quantity": 1, "time_left": "LONG"},
            {"id": 3, "item": {"id": 8170}, "unit_price": 1000, "quantity": 98, "time_left": "LONG"},
        ]
        items_same, _ = _parse_blizzard_auctions(None, same_price_two_lots)
        self.assertEqual(items_same[0]["min_buyout"], 100)
        self.assertEqual(items_same[0]["market_value"], 1000)

        # 2 staggered 1u bait auctions (100c, 101c) + 98u @ 1000c
        staggered_two_lots = [
            {"id": 11, "item": {"id": 4304}, "unit_price": 100, "quantity": 1, "time_left": "LONG"},
            {"id": 12, "item": {"id": 4304}, "unit_price": 101, "quantity": 1, "time_left": "LONG"},
            {"id": 13, "item": {"id": 4304}, "unit_price": 1000, "quantity": 98, "time_left": "LONG"},
        ]
        items_stag, _ = _parse_blizzard_auctions(None, staggered_two_lots)
        self.assertEqual(items_stag[0]["min_buyout"], 100)
        self.assertEqual(items_stag[0]["market_value"], 1000)

        # Large book (500u -> trim budget 10u): 6-step geometric ladder below 1000c real wall
        ladder = [
            {"id": 21, "item": {"id": 13463}, "unit_price": 500, "quantity": 1, "time_left": "LONG"},
            {"id": 22, "item": {"id": 13463}, "unit_price": 570, "quantity": 1, "time_left": "LONG"},
            {"id": 23, "item": {"id": 13463}, "unit_price": 650, "quantity": 1, "time_left": "LONG"},
            {"id": 24, "item": {"id": 13463}, "unit_price": 740, "quantity": 1, "time_left": "LONG"},
            {"id": 25, "item": {"id": 13463}, "unit_price": 845, "quantity": 1, "time_left": "LONG"},
            {"id": 26, "item": {"id": 13463}, "unit_price": 965, "quantity": 1, "time_left": "LONG"},
            {"id": 27, "item": {"id": 13463}, "unit_price": 1000, "quantity": 494, "time_left": "LONG"},
        ]
        items_lad, _ = _parse_blizzard_auctions(None, ladder)
        self.assertEqual(items_lad[0]["market_value"], 1000)

        # Legitimate mild undercut (< 15% below anchor) must NOT be trimmed
        mild = [
            {"id": 31, "item": {"id": 13464}, "unit_price": 950, "quantity": 1, "time_left": "LONG"},
            {"id": 32, "item": {"id": 13464}, "unit_price": 960, "quantity": 1, "time_left": "LONG"},
            {"id": 33, "item": {"id": 13464}, "unit_price": 1000, "quantity": 98, "time_left": "LONG"},
        ]
        items_mild, _ = _parse_blizzard_auctions(None, mild)
        # Lowest 30% = 30u: 1@950 + 1@960 + 28@1000 = 29910 / 30 = 997
        self.assertEqual(items_mild[0]["market_value"], 997)

    def test_cumulative_micro_front_trim_preserves_tiny_books_and_real_front_supply(
        self,
    ) -> None:
        # total_qty == 1 and total_qty == 2 must never trim the whole book
        one_unit = [
            {"id": 1, "item": {"id": 9101}, "unit_price": 500, "quantity": 1, "time_left": "LONG"},
        ]
        two_units = [
            {"id": 2, "item": {"id": 9102}, "unit_price": 100, "quantity": 1, "time_left": "LONG"},
            {"id": 3, "item": {"id": 9102}, "unit_price": 1000, "quantity": 1, "time_left": "LONG"},
        ]
        # 20 separate 1u auctions at 100c hold real supply (20u > max_trim 2) -> must NOT trim!
        real_front = [
            {"id": 100 + i, "item": {"id": 9103}, "unit_price": 100, "quantity": 1, "time_left": "LONG"}
            for i in range(20)
        ] + [
            {"id": 200, "item": {"id": 9103}, "unit_price": 1000, "quantity": 80, "time_left": "LONG"},
        ]
        agg = {
            r["item_id"]: r
            for r in aggregate_blizzard_auctions(None, one_unit + two_units + real_front)
        }
        self.assertEqual(agg[9101]["market_value"], 500)
        self.assertEqual(agg[9102]["market_value"], 100)
        # 100u total -> lowest 30% = 30u: 20@100 + 10@1000 = 12000 / 30 = 400
        self.assertEqual(agg[9103]["market_value"], 400)

    def test_six_1c_layering_cannot_blind_real_rungs(self) -> None:
        # 6x 1u auctions stepped by 1c (10000..10005) ahead of real supply at 10006, 10500, 11000
        comm = [
            {"id": 1 + i, "item": {"id": 7068}, "unit_price": 10000 + i, "quantity": 1, "time_left": "LONG"}
            for i in range(6)
        ] + [
            {"id": 20, "item": {"id": 7068}, "unit_price": 10006, "quantity": 500, "time_left": "LONG"},
            {"id": 21, "item": {"id": 7068}, "unit_price": 10500, "quantity": 500, "time_left": "LONG"},
            {"id": 22, "item": {"id": 7068}, "unit_price": 11000, "quantity": 500, "time_left": "LONG"},
        ]
        # Low-price 6x 1c layering (1c..6c) ahead of 50c x 500 real supply
        low_comm = [
            {"id": 50 + i, "item": {"id": 248687}, "unit_price": 1 + i, "quantity": 1, "time_left": "LONG"}
            for i in range(6)
        ] + [
            {"id": 70, "item": {"id": 248687}, "unit_price": 50, "quantity": 500, "time_left": "LONG"},
        ]
        agg = {r["item_id"]: r for r in aggregate_blizzard_auctions(None, comm + low_comm)}

        tiers = agg[7068]["depth_tiers"]
        # Rungs 1-3 remain exact for front-of-book bait detection
        self.assertEqual(tiers[:3], [(10000, 1), (10001, 1), (10002, 1)])
        # Rung 4 merges 10003..10006 (all within 1% of 10003) into one bucket with 503 units!
        self.assertEqual(tiers[3], (10006, 503))
        self.assertEqual(tiers[4], (10500, 500))
        self.assertEqual(tiers[5], (11000, 500))
        self.assertEqual(sum(q for _, q in tiers), 1506)

        low_tiers = agg[248687]["depth_tiers"]
        self.assertEqual(low_tiers[:3], [(1, 1), (2, 1), (3, 1)])
        self.assertIn((50, 500), low_tiers)
        # Strictly ascending prices across all tiers
        for t in (tiers, low_tiers):
            for idx in range(len(t) - 1):
                self.assertLess(t[idx][0], t[idx + 1][0])

    def test_ten_tier_bucketed_depth_db_and_lua_export_schema_compat(self) -> None:
        self.assertEqual(MAX_DEPTH_TIERS, 10)
        self.assertEqual(POLLER_MAX_DEPTH_TIERS, 10)

        # 12 widely-spaced price rungs (>1% apart) -> capped at 10 tiers across poller, DB, and Lua export
        comm = [
            {
                "id": 100 + i,
                "item": {"id": 13468},
                "unit_price": 10000 + i * 1000,
                "quantity": 5 + i,
                "time_left": "LONG",
            }
            for i in range(12)
        ]
        agg = aggregate_blizzard_auctions(None, comm)
        self.assertEqual(len(agg), 1)
        tiers = agg[0]["depth_tiers"]
        self.assertEqual(len(tiers), 10)
        self.assertEqual(tiers[0], (10000, 5))
        self.assertEqual(tiers[9], (19000, 14))

        # Wire-format _format_depth_entry preserves all 10 (price, qty) rungs
        wire = _format_depth_entry(13468, tiers)
        item_str, body = wire.split(":", 1)
        self.assertEqual(int(item_str), 13468)
        decoded = [
            (_decode_base32(seg.split(",")[0]), _decode_base32(seg.split(",")[1]))
            for seg in body.split("|")
        ]
        self.assertEqual(decoded, tiers)

        # Full DB -> SnapshotData.lua round-trip preserves all 10 rungs
        t1 = int(datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            out_dir = tmp_path / "out"
            with SnapshotDB(tmp_path / "depth10.sqlite3") as db:
                db.ingest_snapshot("Normal-Horde", "blizzard", t1, agg, tz=timezone.utc)
                stored = db.get_item_depth("Normal-Horde", 13468)
                self.assertIsNotNone(stored)
                self.assertEqual(stored["tiers"], tiers)

                export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    now_ts=t1,
                )
            lua_txt = (out_dir / "SnapshotData.lua").read_text(encoding="ascii")
            self.assertIn(wire, lua_txt)


class TestTrackUWashCancelVelocity(unittest.TestCase):
    def test_partial_shrink_below_15pct_blocked_including_split_lots(self) -> None:
        t0 = 1_797_000_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "partial_block.sqlite3") as db:
                # Item 16203: single 500u lot @ 10000c + 2u @ 10001c; attacker self-buys 1u @ 10001c
                # (1 < 0.15 * 500 = 75) and cancels 500u -> MUST NOT unlock 475 fake sales!
                # Item 16204: 100 split lots of 5u @ 10000c (= 500u total) + 2u @ 10001c;
                # splitting into small lots must ALSO be blocked by aggregate < 15% check!
                lots_t0 = [
                    (1, 16203, 10000, 500, "LONG", 1),
                    (2, 16203, 10001, 2, "LONG", 1),
                ] + [
                    (100 + i, 16204, 10000, 5, "LONG", 1) for i in range(100)
                ] + [
                    (300, 16204, 10001, 2, "LONG", 1),
                ]
                db.record_blizzard_lots("Normal-Horde", t0, lots_t0)

                lots_t1 = [
                    (2, 16203, 10001, 1, "LONG", 1),
                    (300, 16204, 10001, 1, "LONG", 1),
                ]
                db.record_blizzard_lots("Normal-Horde", t1, lots_t1)

                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertEqual(obs[16203]["raw_vanished"], 501)
                self.assertAlmostEqual(obs[16203]["weighted_sold"], 1.0, places=4)
                self.assertEqual(obs[16204]["raw_vanished"], 501)
                self.assertAlmostEqual(obs[16204]["weighted_sold"], 1.0, places=4)

    def test_partial_shrink_above_15pct_subtracts_reposted_qty(self) -> None:
        t0 = 1_797_100_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "partial_repost.sqlite3") as db:
                # Item 16205: 100u @ 10000c vanishes, 30u @ 10001c shrinks by 20 (>= 15% of 100),
                # AND 80u is newly reposted @ 10000c -> net below = 20 -> 20 + 20*0.95 = 39.0!
                # Item 16206: same legitimate sweep with ZERO repost -> 20 + 100*0.95 = 115.0!
                lots_t0 = [
                    (1, 16205, 10000, 100, "LONG", 1),
                    (2, 16205, 10001, 30, "LONG", 1),
                    (11, 16206, 10000, 100, "LONG", 1),
                    (12, 16206, 10001, 30, "LONG", 1),
                ]
                db.record_blizzard_lots("Normal-Horde", t0, lots_t0)

                lots_t1 = [
                    (2, 16205, 10001, 10, "LONG", 1),
                    (3, 16205, 10000, 80, "LONG", 1),  # reposted at 10000c!
                    (12, 16206, 10001, 10, "LONG", 1),
                ]
                db.record_blizzard_lots("Normal-Horde", t1, lots_t1)

                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertAlmostEqual(obs[16205]["weighted_sold"], 39.0, places=4)
                self.assertAlmostEqual(obs[16206]["weighted_sold"], 115.0, places=4)

    def test_wash_cancel_single_hour_burst_winsorized(self) -> None:
        base_ts = 1_797_200_000
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "burst_win.sqlite3") as db:
                # Seed 7 consecutive hourly polls establishing trailing 7d hourly medians:
                # - Item 16203 (Greater Eternal Essence): 2u/hr -> 1.9/hr -> cap = max(5, 3*1.9) = 5.7
                # - Item 8838  (low-vol): 1u/hr -> 0.95/hr -> cap = max(5, 3*0.95) = 5.0
                # - Item 13463 (liquid):  20u/hr -> 19.0/hr -> cap = max(5, 3*19.0) = 57.0
                # - Item 13464 (liquid, normal 2.5x demand): 20u/hr -> 19.0/hr -> 50u (47.5) NOT clipped!
                for h in range(8):
                    ts = base_ts + h * 3600
                    # Step unit_price slightly upward each hour so prior lot clears cleanly (avail=0 -> 0.95x)
                    lots = [
                        (1000 + h, 16203, 32000 + h * 10, 2, "LONG", 1),
                        (2000 + h, 8838, 800 + h * 10, 1, "LONG", 1),
                        (3000 + h, 13463, 3700 + h * 10, 20, "LONG", 1),
                        (4000 + h, 13464, 3700 + h * 10, 20, "LONG", 1),
                    ]
                    if h == 7:
                        # Stage wash-cancel walls at hour 7 that will vanish at hour 8
                        lots = [
                            (9101, 16203, 32100, 100, "LONG", 1),  # 100u wash-cancel wall
                            (9201, 8838, 900, 100, "LONG", 1),     # 100u wash-cancel wall
                            (9301, 13463, 3800, 200, "LONG", 1),   # 200u wash-cancel wall
                            (9401, 13464, 3800, 50, "LONG", 1),    # 50u normal raid demand
                        ]
                    db.record_blizzard_lots("Normal-Horde", ts, lots)

                # Hour 8: all staged lots vanish (floor_dir = +1, no reposts)
                t_burst = base_ts + 8 * 3600
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t_burst,
                    [
                        (9901, 16203, 33000, 5, "LONG", 1),
                        (9902, 8838, 900, 5, "LONG", 1),
                        (9903, 13463, 3900, 20, "LONG", 1),
                        (9904, 13464, 3900, 20, "LONG", 1),
                    ],
                )

                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t_burst,),
                    ).fetchall()
                }
                self.assertEqual(obs[16203]["raw_vanished"], 100)
                self.assertAlmostEqual(obs[16203]["weighted_sold"], 5.7, places=4)
                self.assertEqual(obs[8838]["raw_vanished"], 100)
                self.assertAlmostEqual(obs[8838]["weighted_sold"], 5.0, places=4)
                self.assertEqual(obs[13463]["raw_vanished"], 200)
                self.assertAlmostEqual(obs[13463]["weighted_sold"], 57.0, places=4)
                # Normal 2.5x demand spike (47.5 <= 57.0) stays untouched!
                self.assertEqual(obs[13464]["raw_vanished"], 50)
                self.assertAlmostEqual(obs[13464]["weighted_sold"], 47.5, places=4)


if __name__ == "__main__":
    unittest.main()
