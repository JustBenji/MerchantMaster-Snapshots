"""Unit test suite for snapshot_builder (synthetic fixtures, temp dirs only)."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import xml.etree.ElementTree as ET

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from snapshot_builder.__main__ import (
    _sanitize_log_message,
    main as cli_main,
)
from snapshot_builder.blizzard_poller import (
    aggregate_blizzard_auctions,
    discover_blizzard_houses,
    extract_blizzard_lots,
    poll_blizzard,
)
from snapshot_builder.config import (
    decode_base32,
    encode_base32,
    get_blizzard_credentials,
    load_blizzard_house_map,
    load_catalog_ids,
    save_blizzard_house_map_entry,
)
from snapshot_builder.db import SnapshotDB
from snapshot_builder.lua_exporter import (
    atomic_write_ascii,
    export_snapshot_lua,
)
from snapshot_builder.scheduler import (
    TASK_XML_NS,
    build_install_command,
    build_query_command,
    build_task_xml,
    build_uninstall_command,
    format_iso_interval,
    install_task,
    task_status,
    uninstall_task,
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


class TestBase32(unittest.TestCase):
    def test_zero_and_small_values(self) -> None:
        self.assertEqual(encode_base32(0), "0")
        self.assertEqual(decode_base32("0"), 0)
        self.assertEqual(decode_base32(""), 0)
        self.assertEqual(encode_base32(31), "V")
        self.assertEqual(decode_base32("V"), 31)
        self.assertEqual(encode_base32(87694), "2LKE")
        self.assertEqual(decode_base32("2LKE"), 87694)

    def test_large_values_above_2_pow_30(self) -> None:
        for val in (
            (1 << 30) - 1,
            1 << 30,
            (1 << 30) + 123456,
            (1 << 35) + 987654321,
            99_999_999_999,
        ):
            enc = encode_base32(val)
            self.assertGreaterEqual(len(enc), 6)
            self.assertEqual(decode_base32(enc), val)
            if len(enc) > 6:
                lo = int(enc[-6:], 32)
                hi = int(enc[:-6], 32)
                self.assertEqual(lo + hi * (1 << 30), val)

    def test_invalid_character_raises(self) -> None:
        with self.assertRaises(ValueError):
            decode_base32("W12")

    def test_lut_matches_reference_divmod_exhaustive(self) -> None:
        alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUV"

        def ref_encode_base32(value: int) -> str:
            n = int(value)
            if n <= 0:
                return "0"
            chars = []
            while n > 0:
                n, rem = divmod(n, 32)
                chars.append(alphabet[rem])
            chars.reverse()
            return "".join(chars)

        # Negative and dense 0..5000 sweep
        for val in range(-10, 5001):
            got = encode_base32(val)
            want = ref_encode_base32(val)
            self.assertEqual(got, want, f"mismatch at {val}")
            if val >= 0:
                self.assertEqual(decode_base32(got), val, f"roundtrip failed at {val}")

        # Boundary powers of 2 and 32 through 2^60
        boundaries = [
            1 << shift
            for shift in (5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60)
        ]
        for b in boundaries:
            for delta in (-1024, -33, -32, -31, -2, -1, 0, 1, 2, 31, 32, 33, 1023, 1024):
                val = b + delta
                if val < 0:
                    continue
                got = encode_base32(val)
                want = ref_encode_base32(val)
                self.assertEqual(got, want, f"boundary mismatch at {val}")
                self.assertEqual(decode_base32(got), val, f"boundary roundtrip failed at {val}")

        # Coercible non-int inputs match reference int() semantics
        for raw in (0.0, 31.9, 1024.7, "87694", True, False):
            self.assertEqual(encode_base32(raw), ref_encode_base32(raw))


class TestBlizzardPoller(unittest.TestCase):
    def test_aggregate_trimmed_mean(self) -> None:
        # 10 units total: lowest 30% = 3 units -> 2 units @ 100c + 1 unit @ 200c -> avg 133c
        non_comm = [
            {"id": 1, "item": {"id": 13468}, "buyout": 200, "quantity": 2},
            {"id": 2, "item": {"id": 13468}, "buyout": 600, "quantity": 3},
            {"id": 3, "item": {"id": 13468}, "buyout": 5000, "quantity": 5},
            # Bid-only auction (buyout=0) ignored
            {"id": 4, "item": {"id": 13468}, "buyout": 0, "bid": 50, "quantity": 1},
        ]
        comm = [
            {"id": 5, "item": {"id": 14047}, "unit_price": 500, "quantity": 20},
            {"id": 6, "item": {"id": 14047}, "unit_price": 900, "quantity": 80},
        ]
        agg = {r["item_id"]: r for r in aggregate_blizzard_auctions(non_comm, comm)}
        self.assertEqual(agg[13468]["min_buyout"], 100)
        self.assertEqual(agg[13468]["market_value"], 133)
        self.assertEqual(agg[13468]["qty"], 10)
        self.assertEqual(agg[13468]["num_auctions"], 3)

        # 100 units: lowest 30% = 30 units -> 20 @ 500 + 10 @ 900 = 19000 / 30 = 633
        self.assertEqual(agg[14047]["min_buyout"], 500)
        self.assertEqual(agg[14047]["market_value"], 633)
        self.assertEqual(agg[14047]["qty"], 100)
        self.assertEqual(agg[14047]["num_auctions"], 2)

    def test_depth_tiers_merge_cap_10_and_extract_lots(self) -> None:
        # 12 distinct widely-spaced unit prices; duplicate prices at tier 1 and tier 10 must merge before capping at 10
        non_comm = [
            {"id": 101, "item": {"id": 13468}, "buyout": 500, "quantity": 5, "time_left": "LONG"},       # 100c x 5
            {"id": 102, "item": {"id": 13468}, "buyout": 200, "quantity": 2, "time_left": "VERY_LONG"},  # 100c x 2 -> merge 7
            {"id": 103, "item": {"id": 13468}, "buyout": 120, "quantity": 1, "time_left": "MEDIUM"},     # 120c x 1
            {"id": 104, "item": {"id": 13468}, "buyout": 150, "quantity": 1, "time_left": "SHORT"},      # 150c x 1
            {"id": 105, "item": {"id": 13468}, "buyout": 200, "quantity": 1, "time_left": "LONG"},       # 200c x 1
            {"id": 106, "item": {"id": 13468}, "buyout": 250, "quantity": 1, "time_left": "LONG"},       # 250c x 1
            {"id": 107, "item": {"id": 13468}, "buyout": 300, "quantity": 1, "time_left": "LONG"},       # 300c x 1 (tier 6)
            {"id": 108, "item": {"id": 13468}, "buyout": 900, "quantity": 3, "time_left": "VERY_LONG"},  # 300c x 3 (merge tier 6 -> 4)
            {"id": 109, "item": {"id": 13468}, "buyout": 800, "quantity": 2, "time_left": "LONG"},       # 400c x 2 (tier 7)
            {"id": 110, "item": {"id": 13468}, "buyout": 500, "quantity": 1, "time_left": "LONG"},       # 500c x 1 (tier 8)
            {"id": 112, "item": {"id": 13468}, "buyout": 600, "quantity": 1, "time_left": "LONG"},       # 600c x 1 (tier 9)
            {"id": 113, "item": {"id": 13468}, "buyout": 700, "quantity": 1, "time_left": "LONG"},       # 700c x 1 (tier 10)
            {"id": 114, "item": {"id": 13468}, "buyout": 1400, "quantity": 2, "time_left": "VERY_LONG"}, # 700c x 2 (merge tier 10 -> 3!)
            {"id": 115, "item": {"id": 13468}, "buyout": 900, "quantity": 1, "time_left": "LONG"},       # 900c x 1 (tier 11 -> dropped)
            {"id": 116, "item": {"id": 13468}, "buyout": 1100, "quantity": 1, "time_left": "LONG"},      # 1100c x 1 (tier 12 -> dropped)
            {"id": 111, "item": {"id": 13468}, "buyout": 0, "bid": 50, "quantity": 1, "time_left": "LONG"},  # bid-only skipped
        ]
        comm = [
            {"id": 201, "item": {"id": 14047}, "unit_price": 400, "quantity": 10, "time_left": "long"},
            {"id": 202, "item": {"id": 14047}, "unit_price": 400, "quantity": 15, "time_left": "VERY_LONG"},
            {"id": 203, "item": {"id": 14047}, "unit_price": 450, "quantity": 5, "time_left": "SHORT"},
        ]
        agg = {r["item_id"]: r for r in aggregate_blizzard_auctions(non_comm, comm)}
        self.assertEqual(
            agg[13468]["depth_tiers"],
            [
                (100, 7),
                (120, 1),
                (150, 1),
                (200, 1),
                (250, 1),
                (300, 4),
                (400, 2),
                (500, 1),
                (600, 1),
                (700, 3),
            ],
        )
        self.assertEqual(len(agg[13468]["depth_tiers"]), 10)
        self.assertEqual(agg[14047]["depth_tiers"], [(400, 25), (450, 5)])

        lots = extract_blizzard_lots(non_comm, comm)
        lot_by_id = {lot[0]: lot for lot in lots}
        self.assertNotIn(111, lot_by_id)  # bid-only excluded
        self.assertEqual(lot_by_id[101], (101, 13468, 100, 5, "LONG", 0))
        self.assertEqual(lot_by_id[201], (201, 14047, 400, 10, "LONG", 1))
        self.assertEqual(agg[13468]["is_commodity"], 0)
        self.assertEqual(agg[14047]["is_commodity"], 1)
        self.assertEqual(len(lots), 18)

    def test_poll_blizzard_force_bypasses_http_cache(self) -> None:
        lm_hdr = "Sat, 21 Nov 2026 23:00:00 GMT"

        def fake_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_f", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                if headers.get("If-Modified-Since") == lm_hdr:
                    return 304, {"last-modified": lm_hdr}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 50, "item": {"id": 14047}, "unit_price": 450, "quantity": 20, "time_left": "VERY_LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_hdr}, payload
            if "/auctions/114?" in url:
                if headers.get("If-Modified-Since") == lm_hdr:
                    return 304, {"last-modified": lm_hdr}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 1, "item": {"id": 13468}, "buyout": 80000, "quantity": 1, "time_left": "LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_hdr}, payload
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "force.sqlite3") as db:
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_f", "BLIZZARD_CLIENT_SECRET": "csec_f"},
                    clear=True,
                ):
                    r1 = poll_blizzard(db=db, region="eu", house_map={(2, 114): "Normal-Horde"}, transport=fake_transport)
                    r2 = poll_blizzard(db=db, region="eu", house_map={(2, 114): "Normal-Horde"}, transport=fake_transport)
                    r3 = poll_blizzard(db=db, region="eu", house_map={(2, 114): "Normal-Horde"}, transport=fake_transport, force=True)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "not_modified")
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(len(r3["economies"]["Normal-Horde"]["lots"]), 2)

    def test_skipped_without_credentials(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch(
                "snapshot_builder.config._read_windows_user_env",
                return_value="",
            ),
            mock.patch(
                "snapshot_builder.config._read_credentials_file",
                return_value={},
            ),
        ):
            res = poll_blizzard(house_map={114: "Normal-Horde"})
        self.assertEqual(res["status"], "skipped")
        self.assertIn("no Blizzard credentials", res["reason"])

    def test_credentials_env_and_winreg_fallback(self) -> None:
        fake_reg = {
            "BLIZZARD_CLIENT_ID": "reg_cid_never_logged",
            "BLIZZARD_CLIENT_SECRET": "reg_csec_never_logged",
        }
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("snapshot_builder.config.sys.platform", "win32"),
            mock.patch(
                "snapshot_builder.config._read_windows_user_env",
                side_effect=lambda k: fake_reg.get(k, ""),
            ),
        ):
            self.assertEqual(
                get_blizzard_credentials(),
                ("reg_cid_never_logged", "reg_csec_never_logged"),
            )

        # os.environ takes precedence over registry
        with (
            mock.patch.dict(
                os.environ,
                {"BLIZZARD_CLIENT_ID": "env_cid"},
                clear=True,
            ),
            mock.patch("snapshot_builder.config.sys.platform", "win32"),
            mock.patch(
                "snapshot_builder.config._read_windows_user_env",
                side_effect=lambda k: fake_reg.get(k, ""),
            ),
        ):
            self.assertEqual(
                get_blizzard_credentials(),
                ("env_cid", "reg_csec_never_logged"),
            )

    def test_house_map_file_fallback_and_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hmap_file = Path(tmp) / "MerchantMaster" / "house_map.json"
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(load_blizzard_house_map(default_path=hmap_file), {})

            saved = save_blizzard_house_map_entry(2, 114, "Normal-Horde", path=hmap_file)
            self.assertEqual(saved, hmap_file)
            self.assertTrue(hmap_file.is_file())

            with mock.patch.dict(os.environ, {}, clear=True):
                loaded = load_blizzard_house_map(default_path=hmap_file)
            self.assertEqual(loaded, {(2, 114): "Normal-Horde"})

            # BLIZZARD_HOUSE_MAP env var overrides house_map.json
            with mock.patch.dict(
                os.environ,
                {"BLIZZARD_HOUSE_MAP": '{"1:113":"PvP-Horde"}'},
                clear=True,
            ):
                override = load_blizzard_house_map(default_path=hmap_file)
            self.assertEqual(override, {(1, 113): "PvP-Horde"})

            # Explicit empty string returns {} without reading default file
            self.assertEqual(load_blizzard_house_map("", default_path=hmap_file), {})

            with self.assertRaises(ValueError):
                save_blizzard_house_map_entry(0, 114, "Normal-Horde", path=hmap_file)
            with self.assertRaises(ValueError):
                save_blizzard_house_map_entry(2, 114, "   ", path=hmap_file)

    def test_partial_304_refetches_unchanged_half(self) -> None:
        lm_old = "Sat, 21 Nov 2026 23:23:24 GMT"
        lm_new = "Sat, 21 Nov 2026 23:23:25 GMT"
        nc_calls = {"n": 0}

        def fake_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_p304", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                # Always returns fresh 200 with newer Last-Modified
                payload = json.dumps(
                    {"auctions": [{"id": 10, "item": {"id": 14047}, "unit_price": 470, "quantity": 20}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new}, payload
            if "/auctions/114?" in url:
                nc_calls["n"] += 1
                if headers.get("If-Modified-Since") == lm_old:
                    return 304, {"last-modified": lm_old}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 1, "item": {"id": 13468}, "buyout": 83191, "quantity": 1}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_old}, payload
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "p304.sqlite3"
            with SnapshotDB(db_path) as db:
                db.set_http_cache(
                    "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu",
                    lm_old,
                    None,
                )
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_p", "BLIZZARD_CLIENT_SECRET": "csec_p"},
                    clear=True,
                ):
                    res = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map={(2, 114): "Normal-Horde"},
                        transport=fake_transport,
                    )
        self.assertEqual(res["status"], "ok")
        # 1st call saw 304, 2nd call re-fetched uncached so both non-comm and comm items are present
        self.assertEqual(nc_calls["n"], 2)
        items = {r["item_id"]: r for r in res["economies"]["Normal-Horde"]["items"]}
        self.assertIn(13468, items)
        self.assertIn(14047, items)

    def test_discover_houses_and_cli_save_house(self) -> None:
        def fake_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return (
                    200,
                    {},
                    json.dumps({"access_token": "tok_disc_secret", "expires_in": 3600}).encode("utf-8"),
                )
            if "/data/wow/ruleset/index" in url:
                return 200, {}, json.dumps({"rulesets": [{"id": 1}, {"id": 2}]}).encode("utf-8")
            if "/data/wow/ruleset/1/auctions/" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "auctions": [
                                {"id": 113, "name": "Horde Auction House"},
                                {"id": 114, "name": "Horde Auction House"},
                            ]
                        }
                    ).encode("utf-8"),
                )
            if "/data/wow/ruleset/2/auctions/" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "auctions": [
                                {"id": 113, "name": "Horde Auction House"},
                                {"id": 114, "name": "Horde Auction House"},
                            ]
                        }
                    ).encode("utf-8"),
                )
            if "/data/wow/ruleset/1?" in url:
                return (
                    200,
                    {},
                    json.dumps({"id": 1, "name": "PvP", "status": {"type": "UP", "name": "Up"}}).encode("utf-8"),
                )
            if "/data/wow/ruleset/2?" in url:
                return (
                    200,
                    {},
                    json.dumps({"id": 2, "name": "Normal", "status": {"type": "UP", "name": "Up"}}).encode("utf-8"),
                )
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            hmap_file = Path(tmp) / "house_map.json"
            with mock.patch.dict(
                os.environ,
                {
                    "BLIZZARD_CLIENT_ID": "disc_cid_secret",
                    "BLIZZARD_CLIENT_SECRET": "disc_csec_secret",
                },
                clear=True,
            ):
                info = discover_blizzard_houses(region="eu", transport=fake_transport)
                self.assertEqual(info["status"], "ok")
                self.assertEqual([r["id"] for r in info["rulesets"]], [1, 2])
                self.assertEqual(info["rulesets"][1]["name"], "Normal")

                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with (
                    mock.patch("sys.stdout", out_buf),
                    mock.patch("sys.stderr", err_buf),
                    mock.patch(
                        "snapshot_builder.__main__.discover_blizzard_houses",
                        return_value=info,
                    ),
                ):
                    rc_ok = cli_main(
                        [
                            "discover",
                            "--region",
                            "eu",
                            "--save-house",
                            "2:114=Normal-Horde",
                            "--house-map-file",
                            str(hmap_file),
                        ]
                    )
                    rc_bad = cli_main(["discover", "--save-house", "invalid-spec"])
                self.assertEqual((rc_ok, rc_bad), (0, 2))
                stdout_txt = out_buf.getvalue()
                stderr_txt = err_buf.getvalue()
                self.assertIn("2: Normal [Up]", stdout_txt)
                self.assertIn("114: Horde Auction House [mapped: 2:114=Normal-Horde]", stdout_txt)
                self.assertIn("ERROR:", stderr_txt)

                saved_raw = hmap_file.read_text(encoding="utf-8")
                self.assertEqual(json.loads(saved_raw), {"2:114": "Normal-Horde"})
                for secret in ("disc_cid_secret", "disc_csec_secret", "tok_disc_secret"):
                    self.assertNotIn(secret, stdout_txt)
                    self.assertNotIn(secret, stderr_txt)
                    self.assertNotIn(secret, saved_raw)

    def test_mocked_oauth_gzip_304_404_and_empty(self) -> None:
        lm_header = "Sat, 21 Nov 2026 20:00:00 GMT"
        seen_urls = []

        def fake_transport(method, url, headers, body, timeout):
            seen_urls.append((method, url, dict(headers)))
            if url == "https://oauth.battle.net/token":
                payload = json.dumps({"access_token": "tok_test", "expires_in": 3600}).encode("utf-8")
                return 200, {"content-type": "application/json"}, payload
            if "/data/wow/ruleset/index" in url:
                payload = gzip.compress(
                    json.dumps({"rulesets": [{"id": 1}, {"id": 2}]}).encode("utf-8")
                )
                return 200, {"content-encoding": "gzip"}, payload
            if "/data/wow/ruleset/1/auctions/?" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 114}, {"id": 115}, {"id": 116}]}
                ).encode("utf-8")
                return 200, {}, payload
            if "/data/wow/ruleset/2/auctions/?" in url:
                payload = json.dumps({"auctions": []}).encode("utf-8")
                return 200, {}, payload
            if "/auctions/114/commodities" in url:
                if headers.get("If-Modified-Since") == lm_header:
                    return 304, {"last-modified": lm_header}, b""
                payload = gzip.compress(
                    json.dumps(
                        {
                            "auctions": [
                                {"id": 10, "item": {"id": 14047}, "unit_price": 500, "quantity": 10}
                            ]
                        }
                    ).encode("utf-8")
                )
                return 200, {"content-encoding": "gzip", "last-modified": lm_header}, payload
            if "/auctions/114?" in url:
                if headers.get("If-Modified-Since") == lm_header:
                    return 304, {"last-modified": lm_header}, b""
                payload = json.dumps(
                    {
                        "auctions": [
                            {"id": 1, "item": {"id": 13468}, "buyout": 90000, "quantity": 1}
                        ]
                    }
                ).encode("utf-8")
                return 200, {"last-modified": lm_header}, payload
            if "/auctions/115" in url:
                # 404 house
                return 404, {}, b""
            if "/auctions/116" in url:
                # Empty house omitting "auctions" key
                return 200, {"last-modified": lm_header}, b"{}"
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "blizz.sqlite3"
            with SnapshotDB(db_path) as db:
                with mock.patch.dict(
                    os.environ,
                    {
                        "BLIZZARD_CLIENT_ID": "test_cid_secret_never_logged",
                        "BLIZZARD_CLIENT_SECRET": "test_csec_secret_never_logged",
                    },
                    clear=False,
                ):
                    hmap = load_blizzard_house_map(
                        '{"114":"Normal-Horde","115":"PvP-Horde","116":"RP-Horde"}'
                    )
                    res1 = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map=hmap,
                        transport=fake_transport,
                    )
                    self.assertEqual(res1["status"], "ok")
                    self.assertEqual(list(res1["economies"].keys()), ["Normal-Horde"])
                    items = {r["item_id"]: r for r in res1["economies"]["Normal-Horde"]["items"]}
                    self.assertEqual(items[13468]["min_buyout"], 90000)
                    self.assertEqual(items[14047]["min_buyout"], 500)
                    # Second poll should send If-Modified-Since and observe 304 Not Modified
                    res2 = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map=hmap,
                        transport=fake_transport,
                    )
                    self.assertEqual(res2["status"], "not_modified")
                    self.assertEqual(res2["economies"], {})

                # Ensure no credential text ever leaked into result payloads or DB
                serialized = json.dumps(res1)
                self.assertNotIn("test_cid_secret_never_logged", serialized)
                self.assertNotIn("test_csec_secret_never_logged", serialized)

    def test_http_cache_not_poisoned_on_corrupt_gzip_or_partial_house_failure(self) -> None:
        lm_old = "Sat, 21 Nov 2026 22:00:00 GMT"
        lm_new = "Sat, 21 Nov 2026 23:00:00 GMT"
        nc_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu"
        c_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114/commodities?namespace=dynamic-forever-eu"

        def corrupt_gzip_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_cg", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114?" in url:
                return 200, {"content-encoding": "gzip", "last-modified": lm_new, "etag": '"new-etag"'}, b"not-valid-gzip"
            return 404, {}, b""

        def partial_house_fail_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_pf", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                return 500, {}, b"internal error"
            if "/auctions/114?" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 1, "item": {"id": 13468}, "buyout": 80000, "quantity": 1}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"nc-new"'}, payload
            return 404, {}, b""

        def non_dict_oauth_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, b"[]"
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "cache_guard.sqlite3") as db:
                db.set_http_cache(nc_url, lm_old, '"old-etag"')
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_cg", "BLIZZARD_CLIENT_SECRET": "csec_cg"},
                    clear=True,
                ):
                    with self.assertRaises(RuntimeError):
                        poll_blizzard(
                            db=db,
                            region="eu",
                            house_map={(2, 114): "Normal-Horde"},
                            transport=corrupt_gzip_transport,
                        )
                    # Corrupt gzip must NOT overwrite previous http_cache
                    self.assertEqual(db.get_http_cache(nc_url)["last_modified"], lm_old)

                    with self.assertRaises(RuntimeError):
                        poll_blizzard(
                            db=db,
                            region="eu",
                            house_map={(2, 114): "Normal-Horde"},
                            transport=partial_house_fail_transport,
                        )
                    # Half-house failure (commodities HTTP 500) must NOT commit nc_url cache
                    self.assertEqual(db.get_http_cache(nc_url)["last_modified"], lm_old)
                    self.assertIsNone(db.get_http_cache(c_url))

                    # Non-dict OAuth JSON must raise RuntimeError (never AttributeError)
                    with self.assertRaises(RuntimeError):
                        poll_blizzard(
                            db=db,
                            region="eu",
                            house_map={(2, 114): "Normal-Horde"},
                            transport=non_dict_oauth_transport,
                        )


class TestDBAndHeatmap(unittest.TestCase):
    def test_pruning_dedup_and_heatmap_summaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "heat.sqlite3"
            with SnapshotDB(db_path) as db:
                # Reference time: Monday 2026-11-16 12:00:00 UTC (dow=0, hour=12)
                mon_12 = int(datetime(2026, 11, 16, 12, 0, 0, tzinfo=timezone.utc).timestamp())
                mon_12_30 = mon_12 + 1800
                tue_20 = int(datetime(2026, 11, 17, 20, 0, 0, tzinfo=timezone.utc).timestamp())
                old_35d = mon_12 - 35 * 86400

                # Old snapshot > 30 days should be pruned
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    old_35d,
                    [{"item_id": 13468, "min_buyout": 1000, "market_value": 1000, "qty": 5, "num_auctions": 5}],
                    tz=timezone.utc,
                )
                # Same hour bucket: two blizzard polls -> latest timestamp (mon_12_30) wins (count=1, not 2!)
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    mon_12,
                    [{"item_id": 13468, "min_buyout": 80000, "market_value": 81000, "historical": 79000, "qty": 10, "num_auctions": 10}],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    mon_12_30,
                    [{"item_id": 13468, "min_buyout": 60000, "market_value": 62000, "qty": 25, "num_auctions": 12}],
                    tz=timezone.utc,
                )
                # Tuesday 20:00 UTC (dow=1, hour=20) higher sell price
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    tue_20,
                    [{"item_id": 13468, "min_buyout": 100000, "market_value": 100000, "qty": 8, "num_auctions": 8}],
                    tz=timezone.utc,
                )

                pruned = db.prune_old(now_ts=tue_20, retention_days=30)
                self.assertEqual(pruned, 1)

                # Historical carried forward on item_latest when newer poll has historical=0
                latest = db.get_item_latest("Normal-Horde", 13468)
                self.assertIsNotNone(latest)
                self.assertEqual(latest["historical"], 79000)

                cells_written = db.rebuild_heatmaps(
                    "Normal-Horde", now_ts=tue_20, retention_days=30
                )
                self.assertEqual(cells_written, 2)

                cells = db.get_heatmap_cells("Normal-Horde")[13468]
                # Slot 12 (Mon 12h) must reflect latest blizzard 60000c with sample_count=1
                # Slot 44 (Tue 20h = 1*24 + 20) must reflect blizzard 100000c with sample_count=1
                self.assertEqual(
                    cells,
                    [
                        (12, 60000, 60000, 25, 1, 12),
                        (44, 100000, 100000, 8, 1, 8),
                    ],
                )

                summary = db.compute_item_summaries("Normal-Horde")[13468]
                self.assertEqual(summary["avg_price"], 80000)
                self.assertEqual(summary["median_price"], 80000)
                self.assertEqual(summary["total_samples"], 2)
                self.assertEqual(summary["cv_pct"], 25)  # std=20000 / mean=80000 = 25%
                self.assertEqual(summary["best_buy"]["slot"], 12)
                self.assertEqual(summary["best_buy"]["price"], 60000)
                self.assertEqual(summary["best_sell"]["slot"], 44)
                self.assertEqual(summary["best_sell"]["price"], 100000)
                self.assertEqual(summary["hourly_24"][12], 60000)
                self.assertEqual(summary["hourly_24"][20], 100000)
                self.assertIsNone(summary["hourly_24"][0])

    def test_sqlite_connect_timeout_and_busy_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lock_test.sqlite3"
            seen_timeouts = []
            real_connect = sqlite3.connect

            def wrapped_connect(path, *args, **kwargs):
                seen_timeouts.append(kwargs.get("timeout"))
                return real_connect(path, *args, **kwargs)

            with mock.patch("snapshot_builder.db.sqlite3.connect", side_effect=wrapped_connect):
                with SnapshotDB(db_path) as db:
                    bt = db.conn.execute("PRAGMA busy_timeout;").fetchone()[0]
                    jm = str(db.conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                    ts = db.conn.execute("PRAGMA temp_store;").fetchone()[0]
                    cs = db.conn.execute("PRAGMA cache_size;").fetchone()[0]
                    self.assertEqual(bt, 30000)
                    self.assertEqual(jm, "wal")
                    self.assertEqual(ts, 2)  # MEMORY
                    self.assertEqual(cs, -32000)
            self.assertEqual(seen_timeouts, [30.0])


class TestVelocityAndDepth(unittest.TestCase):
    def test_disappearance_diff_time_left_shrink_and_floor_weights(self) -> None:
        t0 = 1_795_000_000
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "vel.sqlite3") as db:
                # 1) Initial seed snapshot: stores prev_blizzard_lots, zero velocity_obs
                lots_t0 = [
                    # Item 100 (will move floor UP: 100 -> 150, weight=1.0)
                    (1, 100, 100, 4, "VERY_LONG"),  # will vanish completely (+4)
                    (2, 100, 150, 10, "LONG"),      # will shrink 10 -> 7 (+3)
                    (3, 100, 150, 50, "SHORT"),     # SHORT must be excluded even if vanished
                    (4, 100, 150, 20, "MEDIUM"),    # MEDIUM excluded at dt=1.0h (>0.5h)
                    # Item 200 (floor FLAT: 500 -> 500, weight=0.55)
                    (10, 200, 500, 10, "LONG"),     # will vanish (+10)
                    (11, 200, 500, 5, "VERY_LONG"), # stays at 500
                    # Item 300 (floor DOWN: 500 -> 400, weight=0.20)
                    (20, 300, 500, 10, "VERY_LONG"),  # will vanish (+10)
                    (21, 300, 500, 5, "LONG"),        # stays
                    # Item 400 (complete buyout: new_min is None -> floor_dir=1, weight=1.0)
                    (30, 400, 900, 2, "LONG"),        # will vanish (+2)
                ]
                r0 = db.record_blizzard_lots("Normal-Horde", t0, lots_t0)
                self.assertEqual(r0["status"], "seeded")
                self.assertEqual(r0["lots_stored"], 9)
                self.assertEqual(r0["obs_items"], 0)
                self.assertEqual(r0["velocity_items"], 0)

                # 2) Snapshot at t0 + 1h (dt_hours = 1.0)
                t1 = t0 + 3600
                lots_t1 = [
                    (2, 100, 150, 7, "LONG"),       # shrunk by 3; new_min(100)=150 > 100
                    (11, 200, 500, 5, "VERY_LONG"), # flat; new_min(200)=500 == 500
                    (21, 300, 500, 5, "LONG"),
                    (22, 300, 400, 8, "VERY_LONG"), # undercut; new_min(300)=400 < 500
                    (40, 500, 300, 6, "MEDIUM"),    # MEDIUM lot for next 0.5h test
                ]
                r1 = db.record_blizzard_lots("Normal-Horde", t1, lots_t1)
                self.assertEqual(r1["status"], "diffed")
                self.assertEqual(r1["obs_items"], 4)
                self.assertEqual(r1["obs_hours"], 1)

                obs_rows = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertEqual(obs_rows[100]["raw_vanished"], 7)
                self.assertEqual(obs_rows[100]["floor_dir"], 1)
                self.assertAlmostEqual(obs_rows[100]["weighted_sold"], 6.8)

                self.assertEqual(obs_rows[200]["raw_vanished"], 10)
                self.assertEqual(obs_rows[200]["floor_dir"], 0)
                self.assertAlmostEqual(obs_rows[200]["weighted_sold"], 6.5)

                self.assertEqual(obs_rows[300]["raw_vanished"], 10)
                self.assertEqual(obs_rows[300]["floor_dir"], -1)
                self.assertAlmostEqual(obs_rows[300]["weighted_sold"], 3.5)

                self.assertEqual(obs_rows[400]["raw_vanished"], 2)
                self.assertEqual(obs_rows[400]["floor_dir"], 1)
                self.assertAlmostEqual(obs_rows[400]["weighted_sold"], 1.9)

                # Check 7d item_velocity after 1h observation (Day-1 floor denom=24.0h -> direct cumulative sold)
                v100 = db.get_item_velocity("Normal-Horde", 100)
                self.assertEqual(v100["est_daily_x1000"], 6800)   # 6.8 / max(24, 1) * 24 = 6.8
                self.assertEqual(v100["obs_hours"], 1)
                self.assertEqual(v100["confidence"], 1)
                self.assertEqual(v100["raw_7d"], 7)

                v200 = db.get_item_velocity("Normal-Horde", 200)
                self.assertEqual(v200["est_daily_x1000"], 6500)   # 6.5
                v300 = db.get_item_velocity("Normal-Horde", 300)
                self.assertEqual(v300["est_daily_x1000"], 3500)   # 3.5
                v400 = db.get_item_velocity("Normal-Horde", 400)
                self.assertEqual(v400["est_daily_x1000"], 1900)   # 1.9

                # 3) Duplicate / older timestamp must not touch velocity_obs or prev_blizzard_lots
                r_dup = db.record_blizzard_lots("Normal-Horde", t1, [])
                self.assertEqual(r_dup["status"], "unchanged")
                self.assertEqual(r_dup["lots_stored"], 5)

                # 4) Snapshot at t1 + 0.5h (dt_hours = 0.5 -> fresh MEDIUM lot 40 IS eligible!)
                t2 = t1 + 1800
                lots_t2 = [
                    (2, 100, 150, 7, "LONG"),
                    (11, 200, 500, 5, "VERY_LONG"),
                    (21, 300, 500, 5, "LONG"),
                    (22, 300, 400, 8, "VERY_LONG"),
                    # Lot 40 (item 500, MEDIUM, qty=6) vanished!
                    (41, 500, 300, 2, "LONG"),  # net supply drop at 300 -> 6 * 0.95 = 5.7
                ]
                r2 = db.record_blizzard_lots("Normal-Horde", t2, lots_t2)
                self.assertEqual(r2["status"], "diffed")
                self.assertEqual(r2["obs_items"], 1)
                self.assertEqual(r2["obs_hours"], 2)  # total_hours = 1.0 + 0.5 = 1.5
                v500 = db.get_item_velocity("Normal-Horde", 500)
                # weighted_sold = 6 * 0.95 = 5.7; Day-1 denominator = max(24, 1.5) -> 5.7 -> 5700
                self.assertEqual(v500["est_daily_x1000"], 5700)
                self.assertEqual(v500["raw_7d"], 6)
                # Item 100 remains 6.8 -> 6800 on Day 1
                self.assertEqual(db.get_item_velocity("Normal-Horde", 100)["est_daily_x1000"], 6800)

                # 5) Long PC-off gap (dt_hours = 8.0 > 6.0): replaces prev_blizzard_lots, zero new obs!
                t3 = t2 + 8 * 3600
                lots_t3 = [(99, 600, 1000, 3, "VERY_LONG")]
                r3 = db.record_blizzard_lots("Normal-Horde", t3, lots_t3)
                self.assertEqual(r3["status"], "gap_skipped")
                self.assertEqual(r3["obs_items"], 0)
                self.assertEqual(r3["lots_stored"], 1)
                self.assertEqual(r3["obs_hours"], 2)

                # 6) Too-short gap (dt_hours = 0.1 < 0.25): preserves prev_blizzard_lots baseline, zero new obs!
                t4 = t3 + 360
                r4 = db.record_blizzard_lots("Normal-Horde", t4, [])
                self.assertEqual(r4["status"], "gap_skipped")
                self.assertEqual(r4["obs_items"], 0)
                self.assertEqual(r4["lots_stored"], 1)

    def test_short_dt_024_preserves_baseline_for_subsequent_025_diff(self) -> None:
        t0 = 1_795_400_000
        t_024 = t0 + int(0.24 * 3600)  # 864s -> dt_hours = 0.24 < 0.25
        t_025 = t0 + int(0.25 * 3600)  # 900s -> dt_hours = 0.25 >= 0.25
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "short_dt.sqlite3") as db:
                r0 = db.record_blizzard_lots(
                    "Normal-Horde", t0, [(1, 13468, 80000, 2, "LONG")]
                )
                self.assertEqual(r0["status"], "seeded")

                # Update at dt=0.24h must NOT overwrite prev_blizzard_lots baseline
                r_short = db.record_blizzard_lots("Normal-Horde", t_024, [])
                self.assertEqual(r_short["status"], "gap_skipped")
                self.assertEqual(r_short["lots_stored"], 1)
                stored_ts = db.conn.execute(
                    "SELECT MAX(ts) AS ts FROM prev_blizzard_lots WHERE economy_key = 'Normal-Horde'"
                ).fetchone()["ts"]
                self.assertEqual(stored_ts, t0)

                # Subsequent update at t0 + 0.25h diffs cleanly against preserved t0 baseline!
                r_diff = db.record_blizzard_lots("Normal-Horde", t_025, [])
                self.assertEqual(r_diff["status"], "diffed")
                self.assertEqual(r_diff["obs_items"], 1)
                self.assertEqual(r_diff["obs_hours"], 1)
                self.assertEqual(r_diff["lots_stored"], 0)

    def test_velocity_7d_rollup_confidence_tiers_and_30d_pruning(self) -> None:
        base_ts = 1_795_000_000
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "vel_rollup.sqlite3") as db:
                # Seed 12 hourly obs -> confidence=2
                with db.conn:
                    for h in range(12):
                        db.conn.execute(
                            """
                            INSERT INTO velocity_obs (
                                economy_key, item_id, ts, dt_hours,
                                raw_vanished, weighted_sold, floor_dir
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            ("Normal-Horde", 13468, base_ts + h * 3600, 1.0, 2, 1.1, 0),
                        )
                db.rebuild_velocity("Normal-Horde", now_ts=base_ts + 11 * 3600)
                v12 = db.get_item_velocity("Normal-Horde", 13468)
                self.assertEqual(v12["obs_hours"], 12)
                self.assertEqual(v12["confidence"], 1)
                self.assertEqual(v12["raw_7d"], 24)
                # (12 * 1.1 / max(24.0, 12.0)) * 24 = 13.2 -> 13200
                self.assertEqual(v12["est_daily_x1000"], 13200)

                # Add 36 more hourly obs (total 48 in 7d) + 1 obs 10d old + 1 obs 35d old
                with db.conn:
                    for h in range(12, 48):
                        db.conn.execute(
                            """
                            INSERT INTO velocity_obs (
                                economy_key, item_id, ts, dt_hours,
                                raw_vanished, weighted_sold, floor_dir
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            ("Normal-Horde", 13468, base_ts + h * 3600, 1.0, 1, 1.0, 1),
                        )
                    # 10d old (outside 7d window, inside 30d retention)
                    db.conn.execute(
                        """
                        INSERT INTO velocity_obs (
                            economy_key, item_id, ts, dt_hours,
                            raw_vanished, weighted_sold, floor_dir
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        ("Normal-Horde", 13468, base_ts - 10 * 86400, 1.0, 99, 99.0, 1),
                    )
                    # 35d old (must be pruned by prune_old)
                    db.conn.execute(
                        """
                        INSERT INTO velocity_obs (
                            economy_key, item_id, ts, dt_hours,
                            raw_vanished, weighted_sold, floor_dir
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        ("Normal-Horde", 13468, base_ts - 35 * 86400, 1.0, 50, 50.0, 1),
                    )

                now_48 = base_ts + 47 * 3600
                db.rebuild_velocity("Normal-Horde", now_ts=now_48)
                v48 = db.get_item_velocity("Normal-Horde", 13468)
                self.assertEqual(v48["obs_hours"], 48)
                self.assertEqual(v48["confidence"], 2)
                # 12*2 + 36*1 = 60 (10d old & 35d old excluded!)
                self.assertEqual(v48["raw_7d"], 60)
                # sum_weighted = 12*1.1 + 36*1.0 = 49.2; (49.2 / 48.0) * 24 = 24.6 -> 24600
                self.assertEqual(v48["est_daily_x1000"], 24600)

                pruned = db.prune_old(now_ts=now_48, retention_days=30)
                self.assertEqual(pruned, 1)
                remaining = db.conn.execute(
                    "SELECT COUNT(*) AS c FROM velocity_obs WHERE economy_key = 'Normal-Horde'"
                ).fetchone()["c"]
                self.assertEqual(remaining, 49)  # 48 recent + 1 (10d old)

                # Add 24 more hourly obs (total 72h in 7d) -> confidence=3
                with db.conn:
                    for h in range(48, 72):
                        db.conn.execute(
                            """
                            INSERT INTO velocity_obs (
                                economy_key, item_id, ts, dt_hours,
                                raw_vanished, weighted_sold, floor_dir
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            ("Normal-Horde", 13468, base_ts + h * 3600, 1.0, 1, 1.0, 1),
                        )
                db.rebuild_velocity("Normal-Horde", now_ts=base_ts + 71 * 3600)
                v72 = db.get_item_velocity("Normal-Horde", 13468)
                self.assertEqual(v72["obs_hours"], 72)
                self.assertEqual(v72["confidence"], 3)

    def test_depth_upsert_and_replace_economy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "depth.sqlite3") as db:
                cnt1 = db.upsert_item_depth(
                    "Normal-Horde",
                    1000,
                    [
                        {"item_id": 13468, "depth_tiers": [(80000, 2), (82000, 5)]},
                        {"item_id": 14047, "depth_tiers": [(450, 20)]},
                    ],
                    replace_economy=True,
                )
                self.assertEqual(cnt1, 2)
                self.assertEqual(
                    db.get_item_depth("Normal-Horde", 13468)["tiers"],
                    [(80000, 2), (82000, 5)],
                )
                # Newer full Blizzard snapshot without 14047 removes stale 14047 depth
                cnt2 = db.upsert_item_depth(
                    "Normal-Horde",
                    2000,
                    [{"item_id": 13468, "depth_tiers": [(85000, 1)]}],
                    replace_economy=True,
                )
                self.assertEqual(cnt2, 1)
                self.assertIsNone(db.get_item_depth("Normal-Horde", 14047))
                # Older timestamp does not overwrite newer depth
                db.upsert_item_depth(
                    "Normal-Horde",
                    1500,
                    [{"item_id": 13468, "depth_tiers": [(1000, 99)]}],
                    replace_economy=True,
                )
                self.assertEqual(
                    db.get_item_depth("Normal-Horde", 13468)["tiers"],
                    [(85000, 1)],
                )

    def test_cancel_repost_cap_green_lens_tier_clearing_and_zero_vanish_obs_hours(self) -> None:
        t0 = 1_795_300_000
        t1 = t0 + 3600
        t2 = t1 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "vel_adv.sqlite3") as db:
                # t0:
                # - Item 700 (cancel-repost): 2x10 lots @ 500c (total 20)
                # - Item 10504 (Green Lens, qty==1 random-enchant gear):
                #   6 junk lenses @ 17000c + 1 Eagle lens @ 56500c (total 7)
                # - Item 800 (observed with 0 clears): 1 lot @ 1000c
                lots_t0 = [
                    (1, 700, 500, 10, "LONG"),
                    (2, 700, 500, 10, "VERY_LONG"),
                    (101, 10504, 17000, 1, "LONG"),
                    (102, 10504, 17000, 1, "LONG"),
                    (103, 10504, 17000, 1, "LONG"),
                    (104, 10504, 17000, 1, "LONG"),
                    (105, 10504, 17000, 1, "LONG"),
                    (106, 10504, 17000, 1, "LONG"),
                    (107, 10504, 56500, 1, "LONG"),  # Eagle suffix sells!
                    (201, 800, 1000, 5, "VERY_LONG"),
                ]
                db.record_blizzard_lots("Normal-Horde", t0, lots_t0)

                # t1 (+1h):
                # - Item 700: both lots canceled and undercut-reposted at 450c (new_qty=20 >= prev_qty=20!)
                # - Item 10504: lot 101 canceled & undercut-reposted at 16500c (new_min=16500 < 17000),
                #   lots 102..106 stay @ 17000c, lot 107 (56500c Eagle) SOLD!
                #   prev_tier(<=17000)=6, new_tier(<=17000)=6 (not thinned -> base_weight 0.20)
                #   prev_tier(<=56500)=7, new_tier(<=56500)=6 (thinned by 1 -> tier weight 0.85!)
                # - Item 800: unchanged (0 clears)
                lots_t1 = [
                    (3, 700, 450, 20, "VERY_LONG"),
                    (108, 10504, 16500, 1, "LONG"),
                    (102, 10504, 17000, 1, "LONG"),
                    (103, 10504, 17000, 1, "LONG"),
                    (104, 10504, 17000, 1, "LONG"),
                    (105, 10504, 17000, 1, "LONG"),
                    (106, 10504, 17000, 1, "LONG"),
                    (201, 800, 1000, 5, "VERY_LONG"),
                ]
                r1 = db.record_blizzard_lots("Normal-Horde", t1, lots_t1)
                self.assertEqual(r1["status"], "diffed")
                self.assertEqual(r1["obs_hours"], 1)

                obs_t1 = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                # Deep >=5% cancel-repost crash (-10%): 20 * 0.15 = 3.0
                self.assertEqual(obs_t1[700]["raw_vanished"], 20)
                self.assertEqual(obs_t1[700]["floor_dir"], -1)
                self.assertAlmostEqual(obs_t1[700]["weighted_sold"], 3.0)

                # Green Lens 10504: lot 101 (undercut-reposted, not thinned) = 0.20,
                # lot 107 (56500c tier thinned 7 -> 6) = 0.85 -> total 1.05
                self.assertEqual(obs_t1[10504]["raw_vanished"], 2)
                self.assertEqual(obs_t1[10504]["floor_dir"], -1)
                self.assertAlmostEqual(obs_t1[10504]["weighted_sold"], 1.05)

                # t2 (+1h): ZERO items vanish -> velocityObsHours must still increment to 2!
                r2 = db.record_blizzard_lots("Normal-Horde", t2, lots_t1)
                self.assertEqual(r2["status"], "diffed")
                self.assertEqual(r2["obs_items"], 0)
                self.assertEqual(r2["obs_hours"], 2)
                self.assertEqual(db.get_velocity_obs_hours("Normal-Horde", now_ts=t2), 2)
                # Item 10504 builds Day-1 cumulative rate: 1.05 / max(1 day, 2h) = 1.05/day
                v10504 = db.get_item_velocity("Normal-Horde", 10504)
                self.assertEqual(v10504["obs_hours"], 2)
                self.assertEqual(v10504["est_daily_x1000"], 1050)

    def test_record_blizzard_lots_dict_tuple_dedup_and_time_left_fastpath(self) -> None:
        t0 = 1_795_500_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "lots_fast.sqlite3") as db:
                # Dict input with duplicate auction_id (last wins) + non-canonical time_left
                dict_lots = [
                    {"auction_id": 1, "item_id": 13468, "unit_price": 80000, "qty": 2, "time_left": " long "},
                    {"auction_id": 1, "item_id": 13468, "unit_price": 81000, "qty": 5, "time_left": "VERY_LONG"},
                    {"auction_id": 2, "item_id": 13468, "unit_price": 82000, "qty": 3, "time_left": "short"},
                    {"auction_id": 3, "item_id": 14047, "unit_price": 500, "qty": 10, "time_left": None},
                    {"auction_id": 0, "item_id": 13468, "unit_price": 100, "qty": 1, "time_left": "LONG"},  # invalid
                ]
                r0 = db.record_blizzard_lots("Normal-Horde", t0, dict_lots)
                self.assertEqual(r0["status"], "seeded")
                self.assertEqual(r0["lots_stored"], 3)

                stored = {
                    int(r["auction_id"]): (int(r["unit_price"]), int(r["qty"]), str(r["time_left"]))
                    for r in db.conn.execute(
                        "SELECT auction_id, unit_price, qty, time_left FROM prev_blizzard_lots WHERE economy_key = 'Normal-Horde'"
                    ).fetchall()
                }
                self.assertEqual(stored[1], (81000, 5, "VERY_LONG"))
                self.assertEqual(stored[2], (82000, 3, "SHORT"))
                self.assertEqual(stored[3], (500, 10, ""))

                # Tuple generator input with duplicate auction_id + shrink on lot 1 (5 -> 2)
                tuple_lots = (
                    lot
                    for lot in [
                        (1, 13468, 81000, 4, "VERY_LONG"),
                        (1, 13468, 81000, 2, " very_long "),
                        (2, 13468, 82000, 3, "SHORT"),
                    ]
                )
                r1 = db.record_blizzard_lots("Normal-Horde", t1, tuple_lots)
                self.assertEqual(r1["status"], "diffed")
                self.assertEqual(r1["lots_stored"], 2)
                self.assertEqual(r1["obs_items"], 1)
                v13468 = db.get_item_velocity("Normal-Horde", 13468)
                self.assertEqual(v13468["raw_7d"], 3)


class TestLuaExporterAndLuaRuntime(unittest.TestCase):
    def test_atomic_write_retries_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "SnapshotData.lua"
            real_replace = os.replace
            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("transient WoW lock")
                return real_replace(src, dst)

            with mock.patch("snapshot_builder.lua_exporter.os.replace", side_effect=flaky_replace):
                written = atomic_write_ascii(
                    target, "-- ok\n", max_retries=5, retry_delay_s=0.001
                )
            self.assertEqual(written, 6)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(target.read_bytes(), b"-- ok\n")

    def test_atomic_write_uses_unique_tmp_and_cleans_up_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            target = tmp_dir / "SnapshotData.lua"
            seen_srcs: list[Path] = []
            real_replace = os.replace

            def capture_replace(src, dst):
                seen_srcs.append(Path(src))
                return real_replace(src, dst)

            with mock.patch("snapshot_builder.lua_exporter.os.replace", side_effect=capture_replace):
                atomic_write_ascii(target, "-- a\n")
                atomic_write_ascii(target, "-- b\n")

            self.assertEqual(len(seen_srcs), 2)
            for s in seen_srcs:
                self.assertNotEqual(s.name, "SnapshotData.lua.tmp")
                self.assertIn(f".{os.getpid()}.", s.name)
                self.assertTrue(s.name.endswith(".tmp"))

            # On unrecoverable PermissionError, unique temp file must be cleaned up
            with mock.patch(
                "snapshot_builder.lua_exporter.os.replace",
                side_effect=PermissionError("locked"),
            ):
                with self.assertRaises(PermissionError):
                    atomic_write_ascii(target, "-- fail\n", max_retries=2, retry_delay_s=0.001)
            leftover_tmps = [p for p in tmp_dir.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])

    def test_export_wire_format_cap_and_lua51_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "exp.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            self.assertEqual(load_catalog_ids(cat_file), {13468})

            mon_10 = int(datetime(2026, 11, 16, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            wed_21 = int(datetime(2026, 11, 18, 21, 0, 0, tzinfo=timezone.utc).timestamp())
            big_val = (1 << 30) + 77777

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    mon_10,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 70000,
                            "market_value": 75000,
                            "historical": 72000,
                            "qty": 40,
                            "num_auctions": 40,
                        },
                        {
                            "item_id": 55555,
                            "min_buyout": big_val,
                            "market_value": big_val,
                            "historical": 1000,
                            "qty": 5,
                            "num_auctions": 5,
                        },
                    ],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    wed_21,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 90000,
                            "market_value": 88000,
                            "historical": 72000,
                            "qty": 20,
                            "num_auctions": 20,
                        },
                    ],
                    tz=timezone.utc,
                )
                db.rebuild_heatmaps(
                    "Normal-Horde", now_ts=wed_21, retention_days=30
                )

                # Full Blizzard export
                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=wed_21,
                )
                self.assertFalse(res["truncated"])
                self.assertEqual(res["economies"]["Normal-Horde"]["item_count"], 2)
                self.assertEqual(res["economies"]["Normal-Horde"]["heatmap_count"], 2)

                snap_lua = out_dir / "SnapshotData.lua"
                raw = snap_lua.read_bytes()
                # Zero BOM and pure ASCII (BAD_GLYPHS=0)
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertTrue(all(b < 128 for b in raw))

                # Real Lua 5.1 verification of companion loader + generated SnapshotData.lua
                self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
                harness = tmp_path / "verify.lua"
                harness.write_text(
                    r"""
local calls = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    calls[#calls + 1] = { tag = tag, econ = econ, data = data }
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
local f1 = assert(loadfile(arg[1]))
f1("MerchantMaster_Snapshots", ns)
local f2 = assert(loadfile(arg[2]))
f2("MerchantMaster_Snapshots", ns)

assert(#calls == 10, "expected 10 LoadSnapshots calls, got " .. tostring(#calls))
assert(calls[1].tag == "SYSTEM" and calls[1].econ == "_global")
assert(calls[2].tag == "META" and calls[2].econ == "Normal-Horde")
local metaFn = assert(loadstring(calls[2].data))
setfenv(metaFn, {})
local meta = metaFn()
assert(meta.v == 1 and meta.itemCount == 2 and meta.heatmapCount == 2 and meta.hist24Count == 1 and meta.hist7dCount == 2 and meta.windowDays == 30)

assert(calls[3].tag == "LATEST")
local latest = {}
for rec in string.gmatch(calls[3].data, "[^;]+") do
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
assert(latest[13468].minB == 90000 and latest[13468].dt == 0)
assert(latest[55555].minB == 1073741824 + 77777)
assert(latest[55555].dt > 0)

local by_tag = {}
for _, c in ipairs(calls) do
    by_tag[c.tag] = c
end
assert(by_tag.MACRO ~= nil)
assert(by_tag.HIST24 ~= nil)
assert(by_tag.HIST7D ~= nil)
assert(by_tag.QTY24 ~= nil)
assert(by_tag.QTY7D ~= nil)
assert(by_tag.HEAT24 ~= nil)
assert(by_tag.HEAT7X24 ~= nil)

local h24 = {}
for rec in string.gmatch(by_tag.HEAT24.data, "[^;]+") do
    local id, head, tail = string.match(rec, "^(%d+):([^|]+)|(.*)$")
    assert(id and head and tail, "bad HEAT24 rec: " .. rec)
    local commas = 0
    for _ in string.gmatch(tail, ",") do commas = commas + 1 end
    assert(commas == 23, "expected 23 commas in 24h strip, got " .. commas)
    h24[tonumber(id)] = { head = head, tail = tail }
end
assert(h24[13468] ~= nil and h24[55555] ~= nil)

local h7 = {}
for rec in string.gmatch(by_tag.HEAT7X24.data, "[^;]+") do
    local id, body = string.match(rec, "^(%d+):(.*)$")
    assert(id and body, "bad HEAT7X24 rec: " .. rec)
    local cells = {}
    for cell in string.gmatch(body, "[^|]+") do
        local slot, a, m, q, n = string.match(cell, "^(%d+)=([^,]+),([^,]+),([^,]+),([^,]+)")
        assert(slot, "bad cell: " .. cell)
        cells[tonumber(slot)] = { decodeB32(a), decodeB32(m), decodeB32(q), decodeB32(n) }
    end
    h7[tonumber(id)] = cells
end
assert(h7[13468][10][1] == 70000)
assert(h7[13468][69][1] == 90000) -- Wed (2)*24 + 21 = 69
assert(h7[55555][10][1] == 1073741824 + 77777)
print("LUA51_VERIFY_OK")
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
                self.assertIn("LUA51_VERIFY_OK", proc.stdout)

                # Test tight byte cap prioritizes catalog item 13468 over non-catalog 55555
                tight_bytes = res["bytes"] - 25
                res_cap = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=tight_bytes,
                    now_ts=wed_21,
                )
                self.assertTrue(res_cap["truncated"])
                self.assertLessEqual(res_cap["bytes"], tight_bytes)
                self.assertEqual(res_cap["economies"]["Normal-Horde"]["heatmap_count"], 1)
                cap_text = snap_lua.read_text(encoding="ascii")
                h7_line = [ln for ln in cap_text.splitlines() if '"HEAT7X24"' in ln][0]
                self.assertIn("13468:", h7_line)
                self.assertNotIn("55555:", h7_line)

    def test_export_depth_and_velocity_lua51_and_byte_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "dv_exp.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            t0 = int(datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            t1 = t0 + 3600
            big_val = (1 << 30) + 12345

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t1,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 83000,
                            "market_value": 85000,
                            "qty": 12,
                            "num_auctions": 5,
                            "depth_tiers": [(83000, 2), (85000, 4), (90000, 6)],
                        },
                        {
                            "item_id": 55555,
                            "min_buyout": big_val,
                            "market_value": big_val,
                            "qty": 3,
                            "num_auctions": 2,
                            "depth_tiers": [(big_val, 1), (big_val + 1000, 2)],
                        },
                    ],
                    tz=timezone.utc,
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t0,
                    [
                        (1, 13468, 80000, 5, "VERY_LONG"),
                        (2, 55555, big_val, 4, "LONG"),
                    ],
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t1,
                    [
                        (1, 13468, 83000, 2, "VERY_LONG"),  # shrunk by 3, floor UP (1.0) -> 3.0 * 24 = 72.0/day
                        (2, 55555, big_val, 3, "LONG"),     # shrunk by 1, floor FLAT (0.55) -> 0.55 * 24 = 13.2/day
                    ],
                )
                db.rebuild_heatmaps("Normal-Horde", now_ts=t1, retention_days=30)

                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=t1,
                )
                self.assertFalse(res["truncated"])
                self.assertEqual(res["economies"]["Normal-Horde"]["depth_count"], 2)
                self.assertEqual(res["economies"]["Normal-Horde"]["velocity_count"], 2)

                snap_lua = out_dir / "SnapshotData.lua"
                raw = snap_lua.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertTrue(all(b < 128 for b in raw))

                # Real Lua 5.1 verification of DEPTH + VELOCITY wire tags
                self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
                harness = tmp_path / "verify_dv.lua"
                harness.write_text(
                    r"""
local calls = {}
local byTag = {}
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

assert(#calls == 12, "expected 12 LoadSnapshots calls, got " .. tostring(#calls))
local metaFn = assert(loadstring(byTag["META"]))
setfenv(metaFn, {})
local meta = metaFn()
assert(meta.depthCount == 2 and meta.velocityCount == 2 and meta.hist24Count == 2 and meta.hist7dCount == 2)

local depth = {}
for rec in string.gmatch(byTag["DEPTH"], "[^;]+") do
    local id, body = string.match(rec, "^(%d+):(.*)$")
    assert(id and body, "bad DEPTH rec: " .. rec)
    local tiers = {}
    for tok in string.gmatch(body, "[^|]+") do
        local p, q = string.match(tok, "^([^,]+),([^,]+)$")
        assert(p and q, "bad DEPTH tier: " .. tok)
        tiers[#tiers + 1] = { price = decodeB32(p), qty = decodeB32(q) }
    end
    depth[tonumber(id)] = tiers
end
assert(#depth[13468] == 3)
assert(depth[13468][1].price == 83000 and depth[13468][1].qty == 2)
assert(depth[13468][2].price == 85000 and depth[13468][2].qty == 4)
assert(depth[13468][3].price == 90000 and depth[13468][3].qty == 6)
assert(#depth[55555] == 2)
assert(depth[55555][1].price == 1073741824 + 12345 and depth[55555][1].qty == 1)
assert(depth[55555][2].price == 1073741824 + 13345 and depth[55555][2].qty == 2)

local vel = {}
for rec in string.gmatch(byTag["VELOCITY"], "[^;]+") do
    local id, ed, oh, cf, r7, e24, dh, fl = string.match(rec, "^(%d+):([^,]+),([^,]+),([^,]+),([^,]+),([^,]+),([^,]+),([^,]+)$")
    assert(id, "bad VELOCITY rec: " .. rec)
    -- Verify legacy unanchored 4-capture match still extracts f1..f4 cleanly
    local lid, led, loh, lcf, lr7 = string.match(rec, "^(%d+):([^,]*),([^,]*),([^,]*),([^,%s]*)")
    assert(lid == id and led == ed and loh == oh and lcf == cf and lr7 == r7, "legacy 4-field capture failed")
    vel[tonumber(id)] = {
        estDailyX1000 = decodeB32(ed),
        obsHours = decodeB32(oh),
        confidence = decodeB32(cf),
        raw7d = decodeB32(r7),
        est24hX1000 = decodeB32(e24),
        denomHoursX10 = decodeB32(dh),
        flags = decodeB32(fl),
    }
end
assert(vel[13468].estDailyX1000 == 3000 and vel[13468].obsHours == 1 and vel[13468].confidence == 1 and vel[13468].raw7d == 3)
assert(vel[13468].denomHoursX10 == 240 and vel[13468].flags == 1)
assert(vel[55555].estDailyX1000 == 1000 and vel[55555].obsHours == 1 and vel[55555].confidence == 1 and vel[55555].raw7d == 1)
assert(vel[55555].denomHoursX10 == 240)
assert(meta.velocityTotalHoursX10 == 10 and meta.velocityTruncated == false)
print("LUA51_DEPTH_VELOCITY_OK")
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
                self.assertIn("LUA51_DEPTH_VELOCITY_OK", proc.stdout)

                # Tight byte cap that fits 1 DEPTH entry prioritizes catalog 13468 over 55555
                full_text = snap_lua.read_text(encoding="ascii")
                base_without_var = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in full_text.splitlines()
                    if '"DEPTH"' not in ln
                    and '"VELOCITY"' not in ln
                    and '"QTY24"' not in ln
                    and '"QTY7D"' not in ln
                    and '"HEAT7X24"' not in ln
                )
                depth_line = [ln for ln in full_text.splitlines() if '"DEPTH"' in ln][0]
                # Allow META + LATEST + HEAT24 + 1st DEPTH entry (13468) only
                first_depth_only = depth_line.split(";")[0] + "]])\n"
                tight_cap = base_without_var + len(first_depth_only.encode("ascii")) + 5
                res_cap = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=tight_cap,
                    now_ts=t1,
                )
                self.assertTrue(res_cap["truncated"])
                self.assertLessEqual(res_cap["bytes"], tight_cap)
                self.assertEqual(res_cap["economies"]["Normal-Horde"]["depth_count"], 1)
                cap_text = snap_lua.read_text(encoding="ascii")
                d_line = [ln for ln in cap_text.splitlines() if '"DEPTH"' in ln][0]
                self.assertIn("13468:", d_line)
                self.assertNotIn("55555:", d_line)

    def test_export_velocity_obs_hours_with_zero_clears_lua51(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "vel_obs_exp.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(10504, "Green Lens", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            t0 = int(datetime(2026, 11, 22, 1, 23, 0, tzinfo=timezone.utc).timestamp())
            t1 = t0 + 3600

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t1,
                    [
                        {
                            "item_id": 10504,
                            "min_buyout": 17000,
                            "market_value": 17571,
                            "qty": 45,
                            "num_auctions": 45,
                        }
                    ],
                    tz=timezone.utc,
                )
                # Valid diff with 0 vanishes -> velocityObsHours=1 in META even with velocityCount=0
                db.record_blizzard_lots(
                    "Normal-Horde", t0, [(1, 10504, 17000, 1, "LONG")]
                )
                db.record_blizzard_lots(
                    "Normal-Horde", t1, [(1, 10504, 17000, 1, "LONG")]
                )
                db.rebuild_heatmaps("Normal-Horde", now_ts=t1, retention_days=30)

                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=t1,
                )
                self.assertEqual(res["economies"]["Normal-Horde"]["velocity_obs_hours"], 1)
                self.assertEqual(res["economies"]["Normal-Horde"]["velocity_count"], 0)
                self.assertNotIn("regsale_count", res["economies"]["Normal-Horde"])

                snap_lua = out_dir / "SnapshotData.lua"
                raw = snap_lua.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertTrue(all(b < 128 for b in raw))

                self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
                harness = tmp_path / "verify_vel_obs.lua"
                harness.write_text(
                    r"""
local byTag = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    byTag[tag] = data
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)

assert(byTag["REGSALE"] == nil, "REGSALE must never be emitted")
local metaFn = assert(loadstring(byTag["META"]))
setfenv(metaFn, {})
local meta = metaFn()
assert(meta.regSaleCount == nil, "regSaleCount must not be emitted")
assert(meta.velocityObsHours == 1, "expected velocityObsHours=1, got " .. tostring(meta.velocityObsHours))
assert(meta.velocityCount == 0, "expected velocityCount=0, got " .. tostring(meta.velocityCount))
print("LUA51_VEL_OBS_OK")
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
                self.assertIn("LUA51_VEL_OBS_OK", proc.stdout)

    def test_chronological_history_db_export_lua51_and_budget_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "chron.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0, nil, nil, nil, true)\n'
                '\tI(14047, "Runecloth", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            # Anchor at Sunday 2026-11-22 15:45:00 UTC
            now_ts = int(datetime(2026, 11, 22, 15, 45, 0, tzinfo=timezone.utc).timestamp())
            cur_hour = now_ts // 3600
            start_hour = cur_hour - 23
            cur_day = now_ts // 86400
            start_day = cur_day - 7

            with SnapshotDB(db_path) as db:
                # 8 days ago -> outside 8-UTC-day [cur_day-7..cur_day] window, must NOT appear in hist7d or hist24
                old_8d = (start_day - 1) * 86400 + 12 * 3600
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    old_8d,
                    [{"item_id": 13468, "min_buyout": 11111, "market_value": 11111, "qty": 5, "num_auctions": 2}],
                    tz=timezone.utc,
                )
                # Exact 7 days ago (start_day, idx 0): MUST appear in hist7d so dOff=7 daily backfill has coverage!
                day_m7 = start_day * 86400 + 18 * 3600
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    day_m7,
                    [{"item_id": 13468, "min_buyout": 65000, "market_value": 66000, "qty": 6, "num_auctions": 2}],
                    tz=timezone.utc,
                )
                # 4 days ago (start_day + 3): two polls in distinct hours -> daily median of market_value
                # (73000 & 79000 -> 76000); item 14047 has min_buyout=0, market_value=550 -> 550
                day_m4_early = (start_day + 3) * 86400 + 8 * 3600
                day_m4_close = (start_day + 3) * 86400 + 21 * 3600
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    day_m4_early,
                    [{"item_id": 13468, "min_buyout": 72000, "market_value": 73000, "qty": 10, "num_auctions": 5}],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    day_m4_close,
                    [
                        {"item_id": 13468, "min_buyout": 78000, "market_value": 79000, "qty": 9, "num_auctions": 4},
                        {"item_id": 14047, "min_buyout": 0, "market_value": 550, "qty": 0, "num_auctions": 0},
                    ],
                    tz=timezone.utc,
                )
                # Exact start_hour (cur_hour - 23): two polls in same hour, plus zero-price poll after -> latest non-zero wins!
                h0_early = start_hour * 3600 + 300
                h0_late = start_hour * 3600 + 1800
                h0_zero = start_hour * 3600 + 2700
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    h0_early,
                    [{"item_id": 13468, "min_buyout": 81000, "market_value": 82000, "qty": 12, "num_auctions": 4}],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    h0_late,
                    [{"item_id": 13468, "min_buyout": 83000, "market_value": 84000, "qty": 11, "num_auctions": 4}],
                    tz=timezone.utc,
                )
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    h0_zero,
                    [{"item_id": 13468, "min_buyout": 0, "market_value": 0, "qty": 0, "num_auctions": 0}],
                    tz=timezone.utc,
                )
                # cur_hour - 5 (today): price 91000
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    (cur_hour - 5) * 3600 + 600,
                    [{"item_id": 13468, "min_buyout": 91000, "market_value": 92000, "qty": 8, "num_auctions": 3}],
                    tz=timezone.utc,
                )
                # cur_hour (today): latest price 95000 + non-catalog item 55555
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    now_ts - 60,
                    [
                        {"item_id": 13468, "min_buyout": 95000, "market_value": 96000, "qty": 15, "num_auctions": 6},
                        {"item_id": 55555, "min_buyout": 4200, "market_value": 4500, "qty": 3, "num_auctions": 2},
                    ],
                    tz=timezone.utc,
                )
                # Compare-only realm (Normal-Alliance) with many items so we can test cap trimming
                compare_rows = [
                    {
                        "item_id": 80000 + i,
                        "min_buyout": 5000 + i * 10,
                        "market_value": 5100 + i * 10,
                        "qty": 10,
                        "num_auctions": 3,
                    }
                    for i in range(60)
                ]
                db.ingest_latest_only("Normal-Alliance", "blizzard", now_ts - 30, compare_rows)

                chron = db.get_chronological_history("Normal-Horde", now_ts=now_ts)
                self.assertEqual(chron["start_hour"], start_hour)
                self.assertEqual(chron["cur_hour"], cur_hour)
                self.assertEqual(chron["start_day"], start_day)
                self.assertEqual(chron["cur_day"], cur_day)

                # hist24 assertions: 13468 at idx 0=83000, idx 18=91000, idx 23=95000, all other slots None
                h24_lotus = chron["hist24"][13468]
                self.assertEqual(len(h24_lotus), 24)
                self.assertEqual(h24_lotus[0], 83000)
                self.assertEqual(h24_lotus[18], 91000)
                self.assertEqual(h24_lotus[23], 95000)
                self.assertIsNone(h24_lotus[1])
                self.assertIsNone(h24_lotus[22])
                # 14047 was only seen 4 days ago -> absent from hist24, present in hist7d!
                self.assertNotIn(14047, chron["hist24"])
                self.assertEqual(chron["hist7d"][14047][3], 550)
                # 13468 hist7d (8 UTC days, daily median of hourly market_value):
                # idx 0 (7d ago)=66000, idx 1=None, idx 3 (4d ago)=median(73000,79000)=76000,
                # idx 6 (yesterday, 1 hour latest=84000)=84000, idx 7 (today)=median(92000,96000)=94000
                h7d_lotus = chron["hist7d"][13468]
                self.assertEqual(len(h7d_lotus), 8)
                self.assertEqual(h7d_lotus[0], 66000)
                self.assertIsNone(h7d_lotus[1])
                self.assertEqual(h7d_lotus[3], 76000)
                self.assertEqual(h7d_lotus[6], 84000)
                self.assertEqual(h7d_lotus[7], 94000)

                # Full export + Lua 5.1 wire verification
                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=now_ts,
                )
                self.assertFalse(res["truncated"])
                self.assertEqual(res["economies"]["Normal-Horde"]["hist24_count"], 2)
                self.assertEqual(res["economies"]["Normal-Horde"]["hist7d_count"], 3)
                # Compare-only realm emits ZERO HIST24/HIST7D
                self.assertEqual(res["economies"]["Normal-Alliance"]["hist24_count"], 0)
                self.assertEqual(res["economies"]["Normal-Alliance"]["hist7d_count"], 0)

                snap_lua = out_dir / "SnapshotData.lua"
                raw_txt = snap_lua.read_text(encoding="ascii")
                self.assertNotIn('LoadSnapshots("HIST24", "Normal-Alliance"', raw_txt)
                self.assertNotIn('LoadSnapshots("HIST7D", "Normal-Alliance"', raw_txt)

                self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
                harness = tmp_path / "verify_hist.lua"
                harness.write_text(
                    f"""
local byTag = {{}}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    byTag[econ .. ":" .. tag] = data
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
local ns = {{}}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)

local metaFn = assert(loadstring(byTag["Normal-Horde:META"]))
setfenv(metaFn, {{}})
local meta = metaFn()
assert(meta.hist24Count == 2 and meta.hist7dCount == 3, "meta hist counts mismatch")

local h24 = {{}}
for rec in string.gmatch(byTag["Normal-Horde:HIST24"], "[^;]+") do
    local id, rest = string.match(rec, "^(%d+):(.*)$")
    local toks = {{}}
    local pos = 1
    while true do
        local c = string.find(rest, ",", pos, true)
        if c then toks[#toks + 1] = string.sub(rest, pos, c - 1); pos = c + 1
        else toks[#toks + 1] = string.sub(rest, pos); break end
    end
    assert(#toks == 25, "HIST24 must have 25 tokens (startHour + 24 slots), got " .. #toks)
    h24[tonumber(id)] = toks
end
assert(decodeB32(h24[13468][1]) == {start_hour})
assert(decodeB32(h24[13468][2]) == 83000)
assert(h24[13468][3] == "")
assert(decodeB32(h24[13468][20]) == 91000)
assert(decodeB32(h24[13468][25]) == 95000)

local h7d = {{}}
for rec in string.gmatch(byTag["Normal-Horde:HIST7D"], "[^;]+") do
    local id, rest = string.match(rec, "^(%d+):(.*)$")
    local toks = {{}}
    local pos = 1
    while true do
        local c = string.find(rest, ",", pos, true)
        if c then toks[#toks + 1] = string.sub(rest, pos, c - 1); pos = c + 1
        else toks[#toks + 1] = string.sub(rest, pos); break end
    end
    assert(#toks == 9, "HIST7D must have 9 tokens (startDay + 8 slots), got " .. #toks)
    h7d[tonumber(id)] = toks
end
assert(decodeB32(h7d[13468][1]) == {start_day})
assert(decodeB32(h7d[13468][2]) == 66000)
assert(h7d[13468][3] == "")
assert(decodeB32(h7d[13468][5]) == 76000)
assert(decodeB32(h7d[13468][8]) == 84000)
assert(decodeB32(h7d[13468][9]) == 94000)
assert(decodeB32(h7d[14047][5]) == 550)
print("LUA51_HIST_OK")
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
                self.assertIn("LUA51_HIST_OK", proc.stdout)

                # Tight cap: excludes HEAT7X24 AND trims compare-only Normal-Alliance,
                # while keeping full-history Normal-Horde HIST24 + HIST7D 100% intact!
                core_bytes = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in raw_txt.splitlines()
                    if '"HEAT7X24"' not in ln and '"Normal-Alliance"' not in ln
                )
                tight_cap = core_bytes + 40
                res_tight = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=tight_cap,
                    now_ts=now_ts,
                )
                self.assertTrue(res_tight["truncated"])
                self.assertLessEqual(res_tight["bytes"], tight_cap)
                self.assertEqual(res_tight["economies"]["Normal-Horde"]["hist24_count"], 2)
                self.assertEqual(res_tight["economies"]["Normal-Horde"]["hist7d_count"], 3)
                self.assertEqual(res_tight["economies"]["Normal-Horde"]["heatmap_count"], 0)
                self.assertEqual(res_tight["economies"]["Normal-Alliance"]["item_count"], 0)

    def test_exporter_fair_multi_economy_cap_meta_counts_and_wrap_brackets(self) -> None:
        from snapshot_builder.lua_exporter import _wrap_call

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fair.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(10001, "Catalog Herb", 0)\n', encoding="utf-8")
            now_ts = int(datetime(2026, 11, 22, 15, 45, 0, tzinfo=timezone.utc).timestamp())

            # 1. _wrap_call safely handles "]]", "]=]", and trailing "]" via dynamic Lua long brackets
            samples = [
                'return {note="alpha]]beta"}',
                'raw_payload_ending_with_bracket]',
                'return {note="nested]=]and]]here"}',
            ]
            lines = [_wrap_call("SYSTEM", "_global", s) for s in samples]
            self.assertIn("[=[", lines[0])
            self.assertIn("[=[", lines[1])
            self.assertIn("[==[", lines[2])
            self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
            wrap_lua = tmp_path / "verify_wrap.lua"
            wrap_lua.write_text(
                "local got = {}\n"
                "local ns = { LoadSnapshots = function(tag, econ, data) got[#got + 1] = data end }\n"
                "local fn = assert(loadstring([===[\n"
                + "".join(lines)
                + "]===]))\n"
                "fn('MerchantMaster_Snapshots', ns)\n"
                "assert(#got == 3)\n"
                'assert(got[1] == \'return {note="alpha]]beta"}\')\n'
                'assert(got[2] == "raw_payload_ending_with_bracket]")\n'
                'assert(got[3] == \'return {note="nested]=]and]]here"}\')\n'
                'print("LUA51_WRAP_OK")\n',
                encoding="utf-8",
            )
            proc_w = subprocess.run([str(LUA_EXE), str(wrap_lua)], capture_output=True, text=True, check=False)
            self.assertEqual(proc_w.returncode, 0, f"wrap lua failed: {proc_w.stdout!r} {proc_w.stderr!r}")
            self.assertIn("LUA51_WRAP_OK", proc_w.stdout)

            # 2. Multi-economy fairness (two full-history economies under constrained cap) + META exactness + committed_bytes cap
            with SnapshotDB(db_path) as db:
                rows_a = [
                    {"item_id": 10001 + i, "min_buyout": 50000 + i * 100, "market_value": 51000 + i * 100, "qty": 100 - i, "num_auctions": 5}
                    for i in range(60)
                ]
                rows_b = [
                    {"item_id": 20001 + i, "min_buyout": 60000 + i * 100, "market_value": 61000 + i * 100, "qty": 100 - i, "num_auctions": 5}
                    for i in range(60)
                ]
                for hr_off in (0, 2, 5):
                    ts = now_ts - hr_off * 3600
                    db.ingest_snapshot("Normal-Horde", "blizzard", ts, rows_a, tz=timezone.utc)
                    db.ingest_snapshot("PvP-Horde", "blizzard", ts, rows_b, tz=timezone.utc)

                res_full = export_snapshot_lua(
                    db=db, out_dir=out_dir, catalog_path=cat_file,
                    retention_days=30, max_export_bytes=8 * 1024 * 1024, now_ts=now_ts,
                )
                self.assertFalse(res_full["truncated"])
                full_txt = (out_dir / "SnapshotData.lua").read_text(encoding="ascii")

                # Compute cap covering SYSTEM + META + LATEST for both economies + ~half of combined HIST24
                base_plus_latest = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in full_txt.splitlines()
                    if any(t in ln for t in ('"SYSTEM"', '"META"', '"LATEST"')) or ln.startswith("--")
                )
                hist24_total_bytes = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in full_txt.splitlines()
                    if '"HIST24"' in ln
                )
                fair_cap = base_plus_latest + max(600, hist24_total_bytes // 2)
                res_fair = export_snapshot_lua(
                    db=db, out_dir=out_dir, catalog_path=cat_file,
                    retention_days=30, max_export_bytes=fair_cap, now_ts=now_ts,
                )
                self.assertTrue(res_fair["truncated"])
                self.assertLessEqual(res_fair["bytes"], fair_cap)
                nh_h24 = res_fair["economies"]["Normal-Horde"]["hist24_count"]
                pvp_h24 = res_fair["economies"]["PvP-Horde"]["hist24_count"]
                # Neither full-history economy may be starved to 0 when sharing HIST24 budget!
                self.assertGreater(nh_h24, 5)
                self.assertGreater(pvp_h24, 5)
                self.assertLess(nh_h24, 60)
                self.assertLess(pvp_h24, 60)

                # Verify in Lua 5.1 that emitted META counts match ACTUAL emitted LATEST/HIST24/HIST7D entries
                meta_chk = tmp_path / "verify_meta_fair.lua"
                meta_chk.write_text(
                    """
local chunks = {}
local metas = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    if tag == "META" then
        local fn = assert(loadstring(data))
        setfenv(fn, {})
        metas[econ] = fn()
    elseif tag == "LATEST" or tag == "HIST24" or tag == "HIST7D" then
        local k = econ .. ":" .. tag
        chunks[k] = chunks[k] or {}
        chunks[k][#chunks[k] + 1] = data
    end
end
local function countEntries(list)
    local n = 0
    for _, c in ipairs(list or {}) do
        for _ in string.gmatch(c, "[^;]+") do n = n + 1 end
    end
    return n
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)
for _, econ in ipairs({ "Normal-Horde", "PvP-Horde" }) do
    local m = assert(metas[econ], "missing META for " .. econ)
    assert(m.itemCount == countEntries(chunks[econ .. ":LATEST"]), econ .. " itemCount mismatch")
    assert(m.hist24Count == countEntries(chunks[econ .. ":HIST24"]), econ .. " hist24Count mismatch")
    assert(m.hist7dCount == countEntries(chunks[econ .. ":HIST7D"]), econ .. " hist7dCount mismatch")
end
print("LUA51_FAIR_META_OK")
""",
                    encoding="utf-8",
                )
                proc_m = subprocess.run(
                    [str(LUA_EXE), str(meta_chk), str(out_dir / "MerchantMaster_Snapshots.lua"), str(out_dir / "SnapshotData.lua")],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc_m.returncode, 0, f"meta lua failed: {proc_m.stdout!r} {proc_m.stderr!r}")
                self.assertIn("LUA51_FAIR_META_OK", proc_m.stdout)

                # 3. Enforce max_export_bytes even against full-history LATEST (committed_bytes cap!)
                sys_only_bytes = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in full_txt.splitlines()
                    if '"SYSTEM"' in ln or ln.startswith("--")
                )
                tiny_latest_cap = sys_only_bytes + 1200
                res_tiny = export_snapshot_lua(
                    db=db, out_dir=out_dir, catalog_path=cat_file,
                    retention_days=30, max_export_bytes=tiny_latest_cap, now_ts=now_ts,
                )
                self.assertTrue(res_tiny["truncated"])
                self.assertLessEqual(res_tiny["bytes"], tiny_latest_cap)
                nh_items = res_tiny["economies"]["Normal-Horde"]["item_count"]
                pvp_items = res_tiny["economies"]["PvP-Horde"]["item_count"]
                self.assertGreater(nh_items, 0)
                self.assertGreater(pvp_items, 0)
                self.assertLess(nh_items, 60)
                self.assertLess(pvp_items, 60)

                # Re-run META exactness check on truncated LATEST too!
                proc_m2 = subprocess.run(
                    [str(LUA_EXE), str(meta_chk), str(out_dir / "MerchantMaster_Snapshots.lua"), str(out_dir / "SnapshotData.lua")],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc_m2.returncode, 0, f"tiny meta lua failed: {proc_m2.stdout!r} {proc_m2.stderr!r}")
                self.assertIn("LUA51_FAIR_META_OK", proc_m2.stdout)


class TestSchedulerAndCLI(unittest.TestCase):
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

    def test_scheduler_xml_commands_and_all_24x7_settings(self) -> None:
        self.assertEqual(format_iso_interval(15), "PT15M")
        self.assertEqual(format_iso_interval(60), "PT1H")
        self.assertEqual(format_iso_interval(120), "PT2H")

        xml_15 = build_task_xml(
            python_exe=r"C:\Python311\pythonw.exe",
            entry_script=r"C:\Tools\MerchantMaster_Snapshots\snapshot_builder\__main__.py",
            interval_minutes=15,
            start_boundary="2026-11-22T03:40:00",
            user_id=r"WORKSTATION\Owner",
        )
        self.assertTrue(xml_15.startswith('<?xml version="1.0" encoding="UTF-16"?>'))
        # UTF-16 roundtrip must succeed cleanly
        utf16_bytes = xml_15.encode("utf-16")
        self.assertEqual(utf16_bytes.decode("utf-16"), xml_15)

        root = ET.fromstring(xml_15)
        ns = {"t": TASK_XML_NS}
        self.assertEqual(root.tag, f"{{{TASK_XML_NS}}}Task")

        # 1) Both LogonTrigger and repeating TimeTrigger
        logon = root.find("t:Triggers/t:LogonTrigger", ns)
        self.assertIsNotNone(logon)
        self.assertEqual(logon.findtext("t:Enabled", namespaces=ns), "true")
        self.assertEqual(logon.findtext("t:UserId", namespaces=ns), r"WORKSTATION\Owner")

        time_trig = root.find("t:Triggers/t:TimeTrigger", ns)
        self.assertIsNotNone(time_trig)
        self.assertEqual(time_trig.findtext("t:Repetition/t:Interval", namespaces=ns), "PT15M")
        self.assertIsNone(time_trig.find("t:Repetition/t:Duration", ns))  # indefinite
        self.assertEqual(time_trig.findtext("t:StartBoundary", namespaces=ns), "2026-11-22T03:40:00")

        # 2-6) All 24/7 survival Settings flags
        settings = root.find("t:Settings", ns)
        self.assertIsNotNone(settings)
        self.assertEqual(settings.findtext("t:StartWhenAvailable", namespaces=ns), "true")
        self.assertEqual(settings.findtext("t:DisallowStartIfOnBatteries", namespaces=ns), "false")
        self.assertEqual(settings.findtext("t:StopIfGoingOnBatteries", namespaces=ns), "false")
        self.assertEqual(settings.findtext("t:ExecutionTimeLimit", namespaces=ns), "PT10M")
        self.assertEqual(settings.findtext("t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")

        # Hidden pythonw.exe action
        exec_node = root.find("t:Actions/t:Exec", ns)
        self.assertIsNotNone(exec_node)
        self.assertIn("pythonw.exe", exec_node.findtext("t:Command", namespaces=ns) or "")
        self.assertIn("sync", exec_node.findtext("t:Arguments", namespaces=ns) or "")

        # 60-minute interval uses PT1H
        xml_60 = build_task_xml(
            python_exe=r"C:\Python311\pythonw.exe",
            entry_script=r"C:\Tools\MerchantMaster_Snapshots\snapshot_builder\__main__.py",
            interval_minutes=60,
        )
        root_60 = ET.fromstring(xml_60)
        self.assertEqual(
            root_60.findtext("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval", namespaces=ns),
            "PT1H",
        )

        # Invalid intervals raise ValueError
        for bad in (0, -5, 1440, 2000, True):
            with self.assertRaises(ValueError):
                build_task_xml(interval_minutes=bad)
            with self.assertRaises(ValueError):
                install_task(dry_run=True, interval_minutes=bad, platform="win32")

        cmd_xml = build_install_command(xml_path=r"C:\Temp\task.xml")
        self.assertEqual(
            cmd_xml,
            ["schtasks", "/Create", "/TN", "MerchantMaster-SnapshotSync", "/XML", r"C:\Temp\task.xml", "/F"],
        )

        del_cmd = build_uninstall_command()
        self.assertEqual(
            del_cmd,
            ["schtasks", "/Delete", "/TN", "MerchantMaster-SnapshotSync", "/F"],
        )

        qry_cmd = build_query_command()
        self.assertEqual(
            qry_cmd,
            ["schtasks", "/Query", "/TN", "MerchantMaster-SnapshotSync", "/FO", "LIST", "/V"],
        )

        # Dry-run returns /XML command + XML string without touching live Task Scheduler
        dry_inst = install_task(dry_run=True, interval_minutes=15, platform="win32")
        self.assertTrue(dry_inst["ok"] and dry_inst["dry_run"])
        self.assertEqual(dry_inst["backend"], "schtasks")
        self.assertEqual(dry_inst["command"][:5], ["schtasks", "/Create", "/TN", "MerchantMaster-SnapshotSync", "/XML"])
        self.assertIn("<Interval>PT15M</Interval>", dry_inst["xml"])
        dry_inst_60 = install_task(dry_run=True, interval_minutes=60, platform="win32")
        self.assertIn("<Interval>PT1H</Interval>", dry_inst_60["xml"])
        dry_uninst = uninstall_task(dry_run=True, platform="win32")
        self.assertTrue(dry_uninst["ok"] and dry_uninst["dry_run"])
        self.assertEqual(dry_uninst["backend"], "schtasks")

        # Mocked live install writes UTF-16 temp XML, passes /XML to schtasks, then deletes temp XML
        captured: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            xml_file = Path(cmd[cmd.index("/XML") + 1])
            captured["path"] = xml_file
            captured["existed_during_call"] = xml_file.is_file()
            captured["raw"] = xml_file.read_bytes()
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="SUCCESS", stderr="")

        with mock.patch("snapshot_builder.scheduler.subprocess.run", side_effect=fake_run):
            live_res = install_task(dry_run=False, interval_minutes=15, platform="win32")
        self.assertTrue(live_res["ok"])
        self.assertTrue(captured["existed_during_call"])
        self.assertFalse(captured["path"].exists())  # cleaned up immediately!
        decoded_tmp = captured["raw"].decode("utf-16")
        self.assertIn("<StartWhenAvailable>true</StartWhenAvailable>", decoded_tmp)
        self.assertIn("<LogonTrigger>", decoded_tmp)

    def test_task_status_parsing_and_cli_every_minutes(self) -> None:
        sample_stdout = "\n".join(
            [
                "Folder: \\",
                "HostName:                             WORKSTATION",
                "TaskName:                             \\MerchantMaster-SnapshotSync",
                "Next Run Time:                        11/22/2026 1:00:00 AM",
                "Status:                               Ready",
                "Scheduled Task State:                 Enabled",
                'Task To Run:                          "C:\\Python311\\pythonw.exe" "C:\\Tools\\MM\\__main__.py" sync',
                "Repeat: Every:                        0 Hour(s), 15 Minute(s)",
            ]
        )
        fake_ok = subprocess.CompletedProcess(
            args=build_query_command(),
            returncode=0,
            stdout=sample_stdout,
            stderr="",
        )
        with mock.patch("snapshot_builder.scheduler.subprocess.run", return_value=fake_ok):
            st = task_status(platform="win32")
        self.assertTrue(st["ok"] and st["installed"] and st["enabled"])
        self.assertEqual(st["backend"], "schtasks")
        self.assertEqual(st["status"], "Ready")
        self.assertEqual(st["next_run_time"], "11/22/2026 1:00:00 AM")
        self.assertEqual(st["repeat_every"], "0 Hour(s), 15 Minute(s)")

        fake_missing = subprocess.CompletedProcess(
            args=build_query_command(),
            returncode=1,
            stdout="",
            stderr="ERROR: The system cannot find the file specified.",
        )
        with mock.patch("snapshot_builder.scheduler.subprocess.run", return_value=fake_missing):
            st_missing = task_status(platform="win32")
        self.assertFalse(st_missing["ok"])
        self.assertFalse(st_missing["installed"])
        self.assertFalse(st_missing["enabled"])

        # CLI --every-minutes dry-run + invalid values
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            mock.patch("snapshot_builder.scheduler.sys.platform", "win32"),
            mock.patch("sys.stdout", out_buf),
            mock.patch("sys.stderr", err_buf),
        ):
            rc_15 = cli_main(["install-task", "--every-minutes", "15", "--dry-run"])
            rc_60 = cli_main(["install-task", "--every-minutes", "60", "--dry-run"])
            rc_bad0 = cli_main(["install-task", "--every-minutes", "0", "--dry-run"])
            rc_bad1440 = cli_main(["install-task", "--every-minutes", "1440", "--dry-run"])
        self.assertEqual((rc_15, rc_60, rc_bad0, rc_bad1440), (0, 0, 2, 2))
        self.assertIn("<Interval>PT15M</Interval>", out_buf.getvalue())
        self.assertIn("<Interval>PT1H</Interval>", out_buf.getvalue())
        self.assertIn("<StartWhenAvailable>true</StartWhenAvailable>", out_buf.getvalue())
        self.assertIn("ERROR:", err_buf.getvalue())

    def test_offline_blizzard_isolation_writes_sanitized_log_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "offline.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            with (
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch.dict(
                    os.environ,
                    {
                        "BLIZZARD_CLIENT_ID": "offline_secret_cid_12345",
                        "BLIZZARD_CLIENT_SECRET": "offline_secret_csec_67890",
                    },
                    clear=False,
                ),
                mock.patch(
                    "snapshot_builder.__main__.poll_blizzard",
                    side_effect=urllib.error.URLError(
                        "DNS lookup failed Bearer leaked_tok_999 offline_secret_cid_12345"
                    ),
                ),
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

            self.assertEqual(rc, 1)
            snap_lua = out_dir / "SnapshotData.lua"
            self.assertTrue(snap_lua.is_file())

            # sync_runs recorded status='error' for blizzard without crashing
            with SnapshotDB(db_path) as db:
                err_rows = db.conn.execute(
                    "SELECT source, status, message FROM sync_runs WHERE source = 'blizzard' AND status = 'error'"
                ).fetchall()
                self.assertEqual(len(err_rows), 1)
                db_msg = str(err_rows[0]["message"])
                self.assertIn("URLError", db_msg)
                self.assertNotIn("offline_secret_cid_12345", db_msg)
                self.assertNotIn("leaked_tok_999", db_msg)

            # Rotating sync.log written cleanly with ZERO credential leaks
            self.assertTrue(log_file.is_file())
            log_txt = log_file.read_text(encoding="utf-8")
            self.assertIn("[blizzard] error:", log_txt)
            self.assertIn("[export]", log_txt)
            for secret in (
                "offline_secret_cid_12345",
                "offline_secret_csec_67890",
                "leaked_tok_999",
            ):
                self.assertNotIn(secret, log_txt)
                self.assertNotIn(secret, out_buf.getvalue())
                self.assertNotIn(secret, err_buf.getvalue())

    def test_sanitize_log_message_redacts_bearer_basic_and_hkcu_credentials(self) -> None:
        s1 = _sanitize_log_message(
            "HTTP 401 Authorization: Bearer SUPER_SECRET_JWT_TOKEN_12345"
        )
        self.assertNotIn("SUPER_SECRET_JWT_TOKEN_12345", s1)
        self.assertIn("[REDACTED]", s1)

        s2 = _sanitize_log_message(
            "HTTP 401 Authorization: Basic dXNlcjpzZWNyZXQ="
        )
        self.assertNotIn("dXNlcjpzZWNyZXQ=", s2)
        self.assertIn("[REDACTED]", s2)

        # HKCU\Environment fallback credentials and base64(id:secret) scrubbed even when os.environ is empty
        hkcu_id = "hkcu_cid_987654"
        hkcu_sec = "hkcu_csec_abcdef"
        hkcu_b64 = base64.b64encode(f"{hkcu_id}:{hkcu_sec}".encode("utf-8")).decode("ascii")
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch(
                "snapshot_builder.__main__.get_blizzard_credentials",
                return_value=(hkcu_id, hkcu_sec),
            ),
        ):
            s3 = _sanitize_log_message(
                f"debug id={hkcu_id} sec={hkcu_sec} raw={hkcu_b64}"
            )
        for leak in (hkcu_id, hkcu_sec, hkcu_b64):
            self.assertNotIn(leak, s3)

    def test_incomplete_read_isolated_in_run_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "inc_read.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "inc_sync.log"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch(
                    "snapshot_builder.__main__.poll_blizzard",
                    side_effect=http.client.IncompleteRead(b"truncated"),
                ),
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
            self.assertEqual(rc, 1)
            self.assertTrue((out_dir / "SnapshotData.lua").is_file())
            with SnapshotDB(db_path) as db:
                errs = db.conn.execute(
                    "SELECT source, status, message FROM sync_runs WHERE source = 'blizzard' AND status = 'error'"
                ).fetchall()
                self.assertEqual(len(errs), 1)
                self.assertIn("IncompleteRead", str(errs[0]["message"]))
            self.assertIn("IncompleteRead", log_file.read_text(encoding="utf-8"))

    def test_cli_end_to_end_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "cli.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "cli_sync.log"
            snap_ts = 1795292609
            fake_blizz = {
                "status": "ok",
                "reason": "",
                "economies": {
                    "Normal-Horde": {
                        "snapshot_ts": snap_ts,
                        "source": "blizzard",
                        "items": [
                            {
                                "item_id": 13468,
                                "min_buyout": 87694,
                                "market_value": 89000,
                                "historical": 0,
                                "recent_value": 89000,
                                "qty": 46,
                                "num_auctions": 12,
                                "depth_tiers": [(87694, 10), (90000, 36)],
                            }
                        ],
                        "lots": [(1, 13468, 87694, 10, "LONG")],
                    }
                },
            }

            mock_ts = {
                "ok": True,
                "installed": True,
                "enabled": True,
                "task_name": "MerchantMaster-SnapshotSync",
                "status": "Ready",
                "scheduled_task_state": "Enabled",
                "next_run_time": "11/22/2026 1:00:00 AM",
                "repeat_every": "0 Hour(s), 15 Minute(s)",
                "task_to_run": "",
            }
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            buf = io.StringIO()
            with (
                mock.patch("sys.stdout", buf),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=fake_blizz),
                mock.patch("snapshot_builder.__main__.task_status", return_value=mock_ts),
                mock.patch("snapshot_builder.__main__.time.time", return_value=float(snap_ts)),
            ):
                rc1 = cli_main(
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
                rc2 = cli_main(
                    ["status", "--db", str(db_path), "--out-dir", str(out_dir)]
                )
                rc3 = cli_main(
                    ["inspect", "13468", "--economy", "Normal-Horde", "--db", str(db_path)]
                )
                rc4 = cli_main(
                    [
                        "export",
                        "--db",
                        str(db_path),
                        "--out-dir",
                        str(out_dir),
                    ]
                )
            output = buf.getvalue()
            self.assertEqual((rc1, rc2, rc3, rc4), (0, 0, 0, 0))
            self.assertIn("Normal-Horde", output)
            self.assertIn("Item 13468", output)
            self.assertIn("87694c", output)
            self.assertIn("Depth & Velocity: depth_items=1", output)
            self.assertIn("Scheduled Task: MerchantMaster-SnapshotSync | installed (enabled, status=Ready)", output)
            self.assertTrue((out_dir / "SnapshotData.lua").is_file())

    def test_cli_status_and_inspect_show_depth_and_velocity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "dv_cli.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            t0 = 1_795_200_000
            t1 = t0 + 3600

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t1,
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 83191,
                            "market_value": 85000,
                            "qty": 10,
                            "num_auctions": 4,
                            "depth_tiers": [(83191, 2), (85000, 3), (90000, 5)],
                        }
                    ],
                    tz=timezone.utc,
                )
                db.record_blizzard_lots(
                    "Normal-Horde", t0, [(1, 13468, 80000, 5, "VERY_LONG")]
                )
                db.record_blizzard_lots(
                    "Normal-Horde", t1, [(1, 13468, 83191, 2, "VERY_LONG")]
                )

            mock_ts = {
                "ok": False,
                "installed": False,
                "enabled": False,
                "task_name": "MerchantMaster-SnapshotSync",
                "status": "",
                "scheduled_task_state": "",
                "next_run_time": "",
                "repeat_every": "",
                "task_to_run": "",
            }
            buf = io.StringIO()
            with (
                mock.patch("sys.stdout", buf),
                mock.patch("snapshot_builder.__main__.task_status", return_value=mock_ts),
            ):
                rc_s = cli_main(["status", "--db", str(db_path), "--out-dir", str(out_dir)])
                rc_i = cli_main(["inspect", "13468", "--economy", "Normal-Horde", "--db", str(db_path)])
            out = buf.getvalue()
            self.assertEqual((rc_s, rc_i), (0, 0))
            self.assertIn("Depth & Velocity: depth_items=1 | prev_lots=1 | velocity_items=1 (obs_hours=1, obs_rows=1)", out)
            self.assertIn("Order-Book Depth (top 3 tiers", out)
            self.assertIn("Tier 1: 83191c (8g 31s 91c) x 2", out)
            self.assertIn("Tier 3: 90000c (9g 00s 00c) x 5", out)
            self.assertIn("Sales Velocity (7d rolling): estDailySold=3.000/day | raw7d=3 | obsHours=1 | confidence=1/3", out)

    def test_noop_sync_skips_rebuild_and_export_on_http_304(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "noop.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "noop_sync.log"
            t1 = 1795292609
            t2 = t1 + 3600

            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            cli_args = [
                "sync",
                "--db",
                str(db_path),
                "--out-dir",
                str(out_dir),
                "--log-file",
                str(log_file),
            ]

            snap_v1 = {
                "status": "ok",
                "reason": "",
                "economies": {
                    "Normal-Horde": {
                        "snapshot_ts": t1,
                        "source": "blizzard",
                        "items": [
                            {
                                "item_id": 13468,
                                "min_buyout": 87694,
                                "market_value": 88000,
                                "qty": 46,
                                "num_auctions": 10,
                                "depth_tiers": [(87694, 46)],
                            }
                        ],
                        "lots": [(1, 13468, 87694, 46, "LONG")],
                    }
                },
            }

            with mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file):
                # Run 1: initial Blizzard ingest + export
                out1 = io.StringIO()
                with (
                    mock.patch("sys.stdout", out1),
                    mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=snap_v1),
                    mock.patch("snapshot_builder.__main__.time.time", return_value=float(t1)),
                ):
                    rc1 = cli_main(cli_args)
                self.assertEqual(rc1, 0)

                snap_lua = out_dir / "SnapshotData.lua"
                self.assertTrue(snap_lua.is_file())
                mtime_after_run1 = snap_lua.stat().st_mtime_ns

                # Run 2 (no-op): Blizzard returns 304 Not Modified -> rebuild_heatmaps and export skipped
                out2 = io.StringIO()
                with (
                    mock.patch("sys.stdout", out2),
                    mock.patch(
                        "snapshot_builder.__main__.poll_blizzard",
                        return_value={"status": "not_modified", "reason": "1 house(s) returned 304 Not Modified", "economies": {}},
                    ),
                    mock.patch("snapshot_builder.__main__.time.time", return_value=float(t1 + 900)),
                    mock.patch.object(SnapshotDB, "rebuild_heatmaps") as spy_rebuild,
                    mock.patch("snapshot_builder.__main__.export_snapshot_lua") as spy_export,
                ):
                    rc2 = cli_main(cli_args)
                self.assertEqual(rc2, 0)
                spy_rebuild.assert_not_called()
                spy_export.assert_not_called()
                self.assertEqual(snap_lua.stat().st_mtime_ns, mtime_after_run1)
                self.assertIn("[export] skipped", out2.getvalue())

                # Run 3: new Blizzard snapshot -> rebuilds & re-exports
                time.sleep(0.02)
                snap_v2 = {
                    "status": "ok",
                    "reason": "",
                    "economies": {
                        "Normal-Horde": {
                            "snapshot_ts": t2,
                            "source": "blizzard",
                            "items": [
                                {
                                    "item_id": 13468,
                                    "min_buyout": 90000,
                                    "market_value": 91000,
                                    "qty": 50,
                                    "num_auctions": 12,
                                    "depth_tiers": [(90000, 50)],
                                }
                            ],
                            "lots": [(2, 13468, 90000, 50, "LONG")],
                        }
                    },
                }
                out3 = io.StringIO()
                with (
                    mock.patch("sys.stdout", out3),
                    mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=snap_v2),
                    mock.patch("snapshot_builder.__main__.time.time", return_value=float(t2)),
                ):
                    rc3 = cli_main(cli_args)
                self.assertEqual(rc3, 0)
                self.assertIn("[heatmap] Normal-Horde:", out3.getvalue())
                self.assertIn("[export] ", out3.getvalue())
                self.assertNotEqual(snap_lua.stat().st_mtime_ns, mtime_after_run1)

                # Run 4: delete SnapshotData.lua with HTTP 304 -> export still regenerates missing file
                snap_lua.unlink()
                out4 = io.StringIO()
                with (
                    mock.patch("sys.stdout", out4),
                    mock.patch(
                        "snapshot_builder.__main__.poll_blizzard",
                        return_value={"status": "not_modified", "reason": "1 house(s) returned 304 Not Modified", "economies": {}},
                    ),
                    mock.patch("snapshot_builder.__main__.time.time", return_value=float(t2 + 900)),
                ):
                    rc4 = cli_main(cli_args)
                self.assertEqual(rc4, 0)
                self.assertTrue(snap_lua.is_file())

    def test_single_pass_heatmap_parity_and_scaling_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "indexes.sqlite3"
            # Pre-create legacy unused index to verify SnapshotDB._init_db drops it automatically
            raw_conn = sqlite3.connect(str(db_path))
            raw_conn.execute(
                "CREATE TABLE prev_blizzard_lots ("
                "economy_key TEXT, auction_id INTEGER, item_id INTEGER, "
                "unit_price INTEGER, qty INTEGER, time_left TEXT, ts INTEGER, "
                "PRIMARY KEY (economy_key, auction_id))"
            )
            raw_conn.execute(
                "CREATE INDEX idx_prev_blizzard_lots_econ_item ON prev_blizzard_lots(economy_key, item_id)"
            )
            raw_conn.commit()
            raw_conn.close()

            with SnapshotDB(db_path) as db:
                idx_names = {
                    str(r["name"])
                    for r in db.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }
                self.assertNotIn("idx_prev_blizzard_lots_econ_item", idx_names)
                self.assertIn("idx_snapshots_ts", idx_names)
                self.assertIn("idx_velocity_obs_ts", idx_names)
                self.assertIn("idx_sync_runs_lookup", idx_names)

                # Verify heatmap_cells query uses PK order with ZERO temp B-tree
                plan_rows = db.conn.execute(
                    "EXPLAIN QUERY PLAN SELECT item_id, dow, hour, avg_price, min_price, avg_qty, sample_count "
                    "FROM heatmap_cells WHERE economy_key = ? ORDER BY item_id ASC, dow ASC, hour ASC",
                    ("Normal-Horde",),
                ).fetchall()
                plan_txt = " ".join(str(r[-1]) for r in plan_rows).upper()
                self.assertNotIn("TEMP B-TREE", plan_txt)

                # Verify single-pass get_heatmap_summaries_and_cells matches separate methods identically
                base_ts = int(datetime(2026, 11, 16, 10, 0, 0, tzinfo=timezone.utc).timestamp())
                for h_off, p1, p2 in ((0, 50000, 12000), (3, 70000, 15000), (26, 60000, 10000)):
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        base_ts + h_off * 3600,
                        [
                            {
                                "item_id": 13468,
                                "min_buyout": p1,
                                "market_value": p1,
                                "qty": 10 + h_off,
                                "num_auctions": 4,
                                "depth_tiers": [(p1, 5)],
                            },
                            {
                                "item_id": 14047,
                                "min_buyout": p2,
                                "market_value": p2,
                                "qty": 20,
                                "num_auctions": 6,
                            },
                        ],
                        tz=timezone.utc,
                        include_depth=False,
                    )
                # include_depth=False must not write item_depth rows
                self.assertEqual(db.get_all_item_depths("Normal-Horde"), {})

                db.rebuild_heatmaps("Normal-Horde", now_ts=base_ts + 30 * 3600, retention_days=30)
                combo_summaries, combo_cells = db.get_heatmap_summaries_and_cells("Normal-Horde")
                sep_summaries = db.compute_item_summaries("Normal-Horde")
                sep_cells = db.get_heatmap_cells("Normal-Horde")
                self.assertEqual(combo_summaries, sep_summaries)
                self.assertEqual(combo_cells, sep_cells)

    def test_parallel_blizzard_fetch_concurrency_and_error_isolation(self) -> None:
        lm_old = "Sat, 21 Nov 2026 22:00:00 GMT"
        lm_new = "Sat, 21 Nov 2026 23:00:00 GMT"
        nc_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu"
        c_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114/commodities?namespace=dynamic-forever-eu"

        barrier = threading.Barrier(2, timeout=2.0)
        oauth_calls = {"n": 0}
        oauth_lock = threading.Lock()

        def concurrent_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                with oauth_lock:
                    oauth_calls["n"] += 1
                return 200, {}, json.dumps({"access_token": "tok_par", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                barrier.wait()
                payload = json.dumps(
                    {"auctions": [{"id": 201, "item": {"id": 14047}, "unit_price": 450, "quantity": 10, "time_left": "VERY_LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"c-ok"'}, payload
            if "/auctions/114?" in url:
                barrier.wait()
                payload = json.dumps(
                    {"auctions": [{"id": 101, "item": {"id": 13468}, "buyout": 80000, "quantity": 2, "time_left": "LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"nc-ok"'}, payload
            return 404, {}, b""

        def nc_fails_while_comm_succeeds(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_err", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 201, "item": {"id": 14047}, "unit_price": 450, "quantity": 10, "time_left": "VERY_LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"c-new"'}, payload
            if "/auctions/114?" in url:
                return 503, {}, b"unavailable"
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "par.sqlite3") as db:
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_par", "BLIZZARD_CLIENT_SECRET": "csec_par"},
                    clear=True,
                ):
                    res = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map={(2, 114): "Normal-Horde"},
                        transport=concurrent_transport,
                    )
                # Barrier passed -> both endpoints ran concurrently; OAuth fetched exactly once
                self.assertEqual(oauth_calls["n"], 1)
                self.assertEqual(res["status"], "ok")
                econ = res["economies"]["Normal-Horde"]
                self.assertEqual({r["item_id"] for r in econ["items"]}, {13468, 14047})
                self.assertEqual(len(econ["lots"]), 2)

                # Reset cache to lm_old and verify parallel error on nc_path does NOT poison c_url cache
                db.set_http_cache(nc_url, lm_old, '"nc-old"')
                db.set_http_cache(c_url, lm_old, '"c-old"')
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_par", "BLIZZARD_CLIENT_SECRET": "csec_par"},
                    clear=True,
                ):
                    with self.assertRaises(RuntimeError):
                        poll_blizzard(
                            db=db,
                            region="eu",
                            house_map={(2, 114): "Normal-Horde"},
                            transport=nc_fails_while_comm_succeeds,
                        )
                self.assertEqual(db.get_http_cache(nc_url)["last_modified"], lm_old)
                self.assertEqual(db.get_http_cache(c_url)["last_modified"], lm_old)

    def test_default_32mb_cap_and_prioritize_forever_high_id_catalog_items(self) -> None:
        from snapshot_builder.config import MAX_EXPORT_BYTES
        from snapshot_builder.lua_exporter import _prioritize_catalog_first

        self.assertEqual(MAX_EXPORT_BYTES, 32 * 1024 * 1024)

        # High-volume Forever catalog item (>=200000) must rank ahead of low-volume
        # classic catalog item, while both stay ahead of non-catalog equipment.
        sample_rows = [
            {"id": 1728, "qty": 500},
            {"id": 13468, "qty": 3},
            {"id": 250350, "qty": 120},
        ]
        ordered = _prioritize_catalog_first(
            sample_rows,
            catalog_ids={13468, 250350},
            id_fn=lambda r: r["id"],
            non_cat_key=lambda r: (-r["qty"], r["id"]),
        )
        self.assertEqual([r["id"] for r in ordered], [250350, 13468, 1728])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "forever_cap.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0, nil, nil, nil, true)\n'
                '\tI(250350, "Elixir of Ferocity", 0, nil, nil, nil, true)\n',
                encoding="utf-8",
            )
            t0 = int(datetime(2026, 11, 23, 18, 0, 0, tzinfo=timezone.utc).timestamp())
            with SnapshotDB(db_path) as db:
                for hour_off in range(4):
                    ts = t0 + hour_off * 3600
                    db.ingest_snapshot(
                        "Normal-Horde",
                        "blizzard",
                        ts,
                        [
                            {
                                "item_id": 13468,
                                "min_buyout": 50000,
                                "market_value": 52000,
                                "qty": 2,
                                "num_auctions": 1,
                            },
                            {
                                "item_id": 250350,
                                "min_buyout": 120000,
                                "market_value": 125000,
                                "qty": 80,
                                "num_auctions": 20,
                            },
                            {
                                "item_id": 1728,
                                "min_buyout": 9000000,
                                "market_value": 9500000,
                                "qty": 1,
                                "num_auctions": 1,
                            },
                        ],
                        tz=timezone.utc,
                    )

                res = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    now_ts=t0 + 4 * 3600,
                )
                self.assertFalse(res["truncated"])
                econ_stats = res["economies"]["Normal-Horde"]
                self.assertEqual(econ_stats["item_count"], 3)
                self.assertEqual(econ_stats["heatmap_count"], 3)

                snap_lua = out_dir / "SnapshotData.lua"
                raw_txt = snap_lua.read_text(encoding="ascii")
                self.assertIn("exportCapBytes=33554432", raw_txt)
                self.assertIn("truncated=false", raw_txt)
                h7_lines = [ln for ln in raw_txt.splitlines() if '"HEAT7X24"' in ln]
                self.assertEqual(len(h7_lines), 1)
                h7 = h7_lines[0]
                self.assertIn("250350:", h7)
                self.assertIn("13468:", h7)
                self.assertIn("1728:", h7)
                self.assertLess(h7.index("250350:"), h7.index("13468:"))
                self.assertLess(h7.index("13468:"), h7.index("1728:"))

                # Tight cap fitting only 1 HEAT7X24 item retains high-volume Forever 250350
                non_h7_bytes = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in raw_txt.splitlines()
                    if '"HEAT7X24"' not in ln
                )
                first_entry = h7.split("[[", 1)[1].split("]]", 1)[0].split(";")[0]
                wrapper_len = len(
                    'select(2, ...).LoadSnapshots("HEAT7X24", "Normal-Horde", [[]])\n'
                )
                tight_cap = non_h7_bytes + wrapper_len + len(first_entry) + 12
                res_tight = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=tight_cap,
                    now_ts=t0 + 4 * 3600,
                )
                self.assertTrue(res_tight["truncated"])
                self.assertEqual(
                    res_tight["economies"]["Normal-Horde"]["heatmap_count"], 1
                )
                tight_h7 = [
                    ln
                    for ln in snap_lua.read_text(encoding="ascii").splitlines()
                    if '"HEAT7X24"' in ln
                ][0]
                self.assertIn("250350:", tight_h7)
                self.assertNotIn("13468:", tight_h7)
                self.assertNotIn("1728:", tight_h7)


class TestSalesPerDayV2(unittest.TestCase):
    def test_partial_stack_shrinks_short_and_medium_unconditional_100pct(self) -> None:
        t0 = 1_796_100_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "v2_shrink.sqlite3") as db:
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t0,
                    [
                        (1, 274274, 28000, 10, "SHORT", 1),
                        (2, 274273, 30000, 12, "MEDIUM", 1),
                    ],
                )
                r1 = db.record_blizzard_lots(
                    "Normal-Horde",
                    t1,
                    [
                        (1, 274274, 28000, 4, "SHORT", 1),   # shrunk by 6 -> 6.0 sold!
                        (2, 274273, 30000, 5, "MEDIUM", 1),  # shrunk by 7 -> 7.0 sold!
                    ],
                )
                self.assertEqual(r1["status"], "diffed")
                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertEqual(obs[274274]["raw_vanished"], 6)
                self.assertAlmostEqual(obs[274274]["weighted_sold"], 6.0)
                self.assertEqual(obs[274273]["raw_vanished"], 7)
                self.assertAlmostEqual(obs[274273]["weighted_sold"], 7.0)

    def test_async_304_skew_preserves_stale_half_bounds_and_no_double_hours(self) -> None:
        t0 = 1_796_200_000
        t1_nc = t0 + 3600
        t1_c = t1_nc + 600  # 10m later (< 0.25h from t1_nc, but 1.1667h from t0!)
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "v2_skew.sqlite3") as db:
                # Seed unified snapshot with 1 non-comm lot and 1 comm MEDIUM lot
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t0,
                    [
                        (10, 50001, 50000, 1, "LONG", 0),
                        (20, 274274, 28000, 10, "LONG", 1),
                    ],
                )
                # Poll 1: only /auctions refreshed at t1_nc; /commodities returned 304
                r_nc = db.record_blizzard_lots(
                    "Normal-Horde",
                    t1_nc,
                    [
                        (11, 50001, 55000, 1, "LONG", 0),   # non-comm lot 10 sold
                        (20, 274274, 28000, 10, "LONG", 1),  # re-fetched stale 304 comm half
                    ],
                    updated_commodities=False,
                    updated_non_commodities=True,
                    comm_snapshot_ts=t0,
                    non_comm_snapshot_ts=t1_nc,
                )
                self.assertEqual(r_nc["status"], "diffed")
                # Stale 304 commodity lot 20 MUST retain its original ts=t0 and bounds!
                row_20 = db.conn.execute(
                    "SELECT ts, min_expiry_ts, max_expiry_ts FROM prev_blizzard_lots WHERE auction_id = 20"
                ).fetchone()
                self.assertEqual(int(row_20["ts"]), t0)
                self.assertEqual(int(row_20["min_expiry_ts"]), t0 + 7200)

                # Poll 2 (10m later): only /commodities refreshed at t1_c; /auctions returned 304
                r_c = db.record_blizzard_lots(
                    "Normal-Horde",
                    t1_c,
                    [
                        (11, 50001, 55000, 1, "LONG", 0),   # re-fetched stale 304 non-comm half
                        (21, 274274, 29000, 5, "LONG", 1),  # comm lot 20 sold!
                    ],
                    updated_commodities=True,
                    updated_non_commodities=False,
                    comm_snapshot_ts=t1_c,
                    non_comm_snapshot_ts=t1_nc,
                )
                # MUST diff cleanly (dt = 1.1667h from t0), NOT gap_skipped by 10m!
                self.assertEqual(r_c["status"], "diffed")
                self.assertEqual(r_c["obs_items"], 1)
                # Total elapsed economy hours in velocity_windows MUST equal exact 1.1667h (no 2x double count!)
                total_h = db.get_velocity_total_hours("Normal-Horde", now_ts=t1_c)
                self.assertAlmostEqual(total_h, (t1_c - t0) / 3600.0, places=4)
                # Non-comm lot 11 MUST retain ts=t1_nc untouched
                row_11 = db.conn.execute(
                    "SELECT ts FROM prev_blizzard_lots WHERE auction_id = 11"
                ).fetchone()
                self.assertEqual(int(row_11["ts"]), t1_nc)

                # Poll 3 (next hour): both halves refresh 2s apart (same hourly poll jitter)
                # -> MUST align onto one velocity_windows entry at t2 and converge both halves!
                t2_nc = t1_nc + 3600
                t2_c = t2_nc + 2
                r_both = db.record_blizzard_lots(
                    "Normal-Horde",
                    t2_c,
                    [
                        (12, 50001, 56000, 1, "LONG", 0),
                        (22, 274274, 29500, 5, "LONG", 1),
                    ],
                    updated_commodities=True,
                    updated_non_commodities=True,
                    comm_snapshot_ts=t2_c,
                    non_comm_snapshot_ts=t2_nc,
                )
                self.assertEqual(r_both["status"], "diffed")
                win_rows_t2 = db.conn.execute(
                    "SELECT ts FROM velocity_windows WHERE economy_key = 'Normal-Horde' AND ts >= ?",
                    (t2_nc,),
                ).fetchall()
                self.assertEqual([int(r[0]) for r in win_rows_t2], [t2_c])
                self.assertAlmostEqual(
                    db.get_velocity_total_hours("Normal-Horde", now_ts=t2_c),
                    (t2_c - t0) / 3600.0,
                    places=4,
                )

            # Out-of-order split-half arrival: /commodities arrives at c_ts = t0 + 3602 first,
            # then /auctions arrives later with earlier timestamp nc_ts = t0 + 3600 < c_ts.
            # Successor (t0 + 3602) dt_hours MUST shrink to 2/3600h in velocity_windows & velocity_obs.
            with SnapshotDB(Path(tmp) / "v2_skew_ooo.sqlite3") as db:
                t_ooo = 1_796_250_000
                c_ts_ooo = t_ooo + 3602
                nc_ts_ooo = t_ooo + 3600
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t_ooo,
                    [
                        (10, 50001, 50000, 1, "LONG", 0),
                        (20, 274274, 28000, 10, "LONG", 1),
                    ],
                )
                r_c_first = db.record_blizzard_lots(
                    "Normal-Horde",
                    c_ts_ooo,
                    [
                        (10, 50001, 50000, 1, "LONG", 0),
                        (21, 274274, 29000, 5, "LONG", 1),
                    ],
                    updated_commodities=True,
                    updated_non_commodities=False,
                    comm_snapshot_ts=c_ts_ooo,
                    non_comm_snapshot_ts=t_ooo,
                )
                self.assertEqual(r_c_first["status"], "diffed")
                r_nc_second = db.record_blizzard_lots(
                    "Normal-Horde",
                    nc_ts_ooo,
                    [
                        (11, 50001, 55000, 1, "LONG", 0),
                        (21, 274274, 29000, 5, "LONG", 1),
                    ],
                    updated_commodities=False,
                    updated_non_commodities=True,
                    comm_snapshot_ts=c_ts_ooo,
                    non_comm_snapshot_ts=nc_ts_ooo,
                )
                self.assertEqual(r_nc_second["status"], "diffed")
                succ_win = db.conn.execute(
                    "SELECT dt_hours FROM velocity_windows WHERE economy_key = 'Normal-Horde' AND ts = ?",
                    (c_ts_ooo,),
                ).fetchone()
                succ_obs = db.conn.execute(
                    "SELECT dt_hours FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND item_id = 274274 AND ts = ?",
                    (c_ts_ooo,),
                ).fetchone()
                self.assertAlmostEqual(float(succ_win["dt_hours"]), 2.0 / 3600.0, places=6)
                self.assertAlmostEqual(float(succ_obs["dt_hours"]), 2.0 / 3600.0, places=6)
                self.assertAlmostEqual(
                    db.get_velocity_total_hours("Normal-Horde", now_ts=c_ts_ooo),
                    (c_ts_ooo - t_ooo) / 3600.0,
                    places=6,
                )

        # Also verify poll_blizzard propagates per-half updated_* flags and timestamps on partial 304
        lm_old = "Sat, 21 Nov 2026 23:00:00 GMT"
        lm_new = "Sun, 22 Nov 2026 00:00:00 GMT"

        def partial_304_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_skew", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 10, "item": {"id": 274274}, "unit_price": 28000, "quantity": 10, "time_left": "MEDIUM"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new}, payload
            if "/auctions/114?" in url:
                if headers.get("If-Modified-Since") == lm_old:
                    return 304, {"last-modified": lm_old}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 1, "item": {"id": 50001}, "buyout": 50000, "quantity": 1, "time_left": "LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_old}, payload
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "poll_skew.sqlite3") as db:
                db.set_http_cache(
                    "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu",
                    lm_old,
                    None,
                )
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_s", "BLIZZARD_CLIENT_SECRET": "csec_s"},
                    clear=True,
                ):
                    res = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map={(2, 114): "Normal-Horde"},
                        transport=partial_304_transport,
                    )
        econ = res["economies"]["Normal-Horde"]
        self.assertTrue(econ["updated_commodities"])
        self.assertFalse(econ["updated_non_commodities"])
        self.assertGreater(econ["comm_snapshot_ts"], econ["non_comm_snapshot_ts"])

    def test_uncached_304_refetch_race_promotion_cache_gate_and_snap_ts(self) -> None:
        from snapshot_builder.blizzard_poller import _parse_last_modified

        lm_old = "Sat, 21 Nov 2026 23:00:00 GMT"
        lm_new = "Sun, 22 Nov 2026 00:00:00 GMT"
        lm_new2 = "Sun, 22 Nov 2026 00:00:05 GMT"
        lm_old_ts = _parse_last_modified(lm_old, 0)
        lm_new_ts = _parse_last_modified(lm_new, 0)
        lm_new2_ts = _parse_last_modified(lm_new2, 0)
        nc_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114?namespace=dynamic-forever-eu"
        c_url = "https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/114/commodities?namespace=dynamic-forever-eu"

        # Case A: /auctions initially returns 304, then ticks to lm_new2 during uncached re-fetch
        # -> MUST promote updated_non_commodities=True AND commit lm_new2 to http_cache!
        def race_tick_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_race", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 10, "item": {"id": 274274}, "unit_price": 28000, "quantity": 10, "time_left": "MEDIUM"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"c-new"'}, payload
            if "/auctions/114?" in url:
                if headers.get("If-Modified-Since") == lm_old:
                    return 304, {"last-modified": lm_old}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 2, "item": {"id": 50001}, "buyout": 52000, "quantity": 1, "time_left": "LONG"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new2, "etag": '"nc-new"'}, payload
            return 404, {}, b""

        # Case B: /auctions initially returns 304, uncached re-fetch returns 200 with missing headers
        # -> MUST keep updated_non_commodities=False, preserve old http_cache, and NOT inflate snap_ts to now_ts!
        def missing_lm_refetch_transport(method, url, headers, body, timeout):
            if url == "https://oauth.battle.net/token":
                return 200, {}, json.dumps({"access_token": "tok_nolm", "expires_in": 3600}).encode("utf-8")
            if "/auctions/114/commodities" in url:
                payload = json.dumps(
                    {"auctions": [{"id": 10, "item": {"id": 274274}, "unit_price": 28000, "quantity": 10, "time_left": "MEDIUM"}]}
                ).encode("utf-8")
                return 200, {"last-modified": lm_new, "etag": '"c-new"'}, payload
            if "/auctions/114?" in url:
                if headers.get("If-Modified-Since") == lm_old:
                    return 304, {"last-modified": lm_old}, b""
                payload = json.dumps(
                    {"auctions": [{"id": 1, "item": {"id": 50001}, "buyout": 50000, "quantity": 1, "time_left": "LONG"}]}
                ).encode("utf-8")
                return 200, {}, payload
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "race.sqlite3") as db:
                db.set_http_cache(nc_url, lm_old, '"nc-old"')
                db.set_http_cache(c_url, lm_old, '"c-old"')
                with mock.patch.dict(
                    os.environ,
                    {"BLIZZARD_CLIENT_ID": "cid_r", "BLIZZARD_CLIENT_SECRET": "csec_r"},
                    clear=True,
                ):
                    res_a = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map={(2, 114): "Normal-Horde"},
                        transport=race_tick_transport,
                    )
                econ_a = res_a["economies"]["Normal-Horde"]
                self.assertTrue(econ_a["updated_non_commodities"])
                self.assertTrue(econ_a["updated_commodities"])
                self.assertEqual(econ_a["snapshot_ts"], lm_new2_ts)
                self.assertEqual(econ_a["non_comm_snapshot_ts"], lm_new2_ts)
                self.assertEqual(db.get_http_cache(nc_url)["last_modified"], lm_new2)
                self.assertEqual(db.get_http_cache(nc_url)["etag"], '"nc-new"')
                self.assertEqual(db.get_http_cache(c_url)["last_modified"], lm_new)

            with SnapshotDB(Path(tmp) / "nolm.sqlite3") as db:
                db.set_http_cache(nc_url, lm_old, '"nc-old"')
                db.set_http_cache(c_url, lm_old, '"c-old"')
                with (
                    mock.patch.dict(
                        os.environ,
                        {"BLIZZARD_CLIENT_ID": "cid_n", "BLIZZARD_CLIENT_SECRET": "csec_n"},
                        clear=True,
                    ),
                    mock.patch(
                        "snapshot_builder.blizzard_poller.time.time",
                        return_value=float(lm_new_ts + 1800),
                    ),
                ):
                    res_b = poll_blizzard(
                        db=db,
                        region="eu",
                        house_map={(2, 114): "Normal-Horde"},
                        transport=missing_lm_refetch_transport,
                    )
                econ_b = res_b["economies"]["Normal-Horde"]
                self.assertFalse(econ_b["updated_non_commodities"])
                self.assertTrue(econ_b["updated_commodities"])
                self.assertEqual(econ_b["snapshot_ts"], lm_new_ts)
                self.assertEqual(econ_b["non_comm_snapshot_ts"], lm_old_ts)
                self.assertEqual(db.get_http_cache(nc_url)["last_modified"], lm_old)
                self.assertEqual(db.get_http_cache(nc_url)["etag"], '"nc-old"')
                self.assertEqual(db.get_http_cache(c_url)["last_modified"], lm_new)

    def test_wall_clock_expiry_bounds_medium_lifecycle_and_migrated_zero_bounds(self) -> None:
        t0 = 1_796_300_000
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "v2_expiry.sqlite3") as db:
                # 1) Fresh 2h MEDIUM lot appears at t1 = t0 + 1h, vanishes at t2 = t1 + 1h -> expiry_factor = 1.00
                db.record_blizzard_lots("Normal-Horde", t0, [(1, 9001, 1000, 10, "LONG", 1)])
                t1 = t0 + 3600
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t1,
                    [
                        (1, 9001, 1000, 10, "LONG", 1),
                        (2, 9002, 2000, 10, "MEDIUM", 1),  # fresh 2h lot: min_e=t0+7200, max_e=t1+7200
                        (3, 9003, 3000, 10, "MEDIUM", 1),  # will survive to t2, vanish at t3
                    ],
                )
                t2 = t1 + 3600
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t2,
                    [
                        (1, 9001, 1000, 10, "LONG", 1),
                        # Lot 2 vanished at t2 == min_e -> expiry_factor=1.00, 10 * 0.95 = 9.5
                        (3, 9003, 3000, 10, "MEDIUM", 1),  # survives to 2nd poll: max_e = t1+7200 = t2+3600
                    ],
                )
                obs_t2 = db.conn.execute(
                    "SELECT raw_vanished, weighted_sold FROM velocity_obs WHERE item_id = 9002 AND ts = ?",
                    (t2,),
                ).fetchone()
                self.assertEqual(int(obs_t2["raw_vanished"]), 10)
                self.assertAlmostEqual(float(obs_t2["weighted_sold"]), 9.5)

                # 2) Lot 3 (survived 2nd MEDIUM poll) vanishes at t3 = t2 + 1h == max_e -> expiry_factor = 0.00!
                t3 = t2 + 3600
                db.record_blizzard_lots("Normal-Horde", t3, [(1, 9001, 1000, 10, "LONG", 1)])
                obs_9003 = db.conn.execute(
                    "SELECT * FROM velocity_obs WHERE item_id = 9003 AND ts = ?",
                    (t3,),
                ).fetchone()
                self.assertIsNone(obs_9003)

            # 3) Jittered dt_prev + dt_curr = 2.15h interpolates smoothly (0 < factor < 1)
            with SnapshotDB(Path(tmp) / "v2_jitter.sqlite3") as db:
                db.record_blizzard_lots("Normal-Horde", t0, [(1, 9001, 1000, 10, "LONG", 1)])
                tj1 = t0 + int(1.05 * 3600)
                db.record_blizzard_lots(
                    "Normal-Horde",
                    tj1,
                    [
                        (1, 9001, 1000, 10, "LONG", 1),
                        (2, 9004, 2000, 10, "MEDIUM", 1),
                    ],
                )
                tj2 = tj1 + int(1.10 * 3600)  # total 2.15h from t0
                db.record_blizzard_lots("Normal-Horde", tj2, [(1, 9001, 1000, 10, "LONG", 1)])
                obs_jit = db.conn.execute(
                    "SELECT raw_vanished, weighted_sold FROM velocity_obs WHERE item_id = 9004 AND ts = ?",
                    (tj2,),
                ).fetchone()
                expected_factor = (tj1 + 7200 - tj2) / float((tj1 + 7200) - (t0 + 7200))
                self.assertTrue(0.0 < expected_factor < 1.0)
                self.assertAlmostEqual(
                    float(obs_jit["weighted_sold"]), 10.0 * expected_factor * 0.95, places=4
                )

            # 4) Migrated (0, 0) MEDIUM row at dt=1.0h scores 0.00 without UnboundLocalError
            mig_path = Path(tmp) / "v1_mig_bounds.sqlite3"
            raw_conn = sqlite3.connect(str(mig_path))
            raw_conn.executescript(
                f"""
                CREATE TABLE prev_blizzard_lots (
                    economy_key TEXT NOT NULL, auction_id INTEGER NOT NULL,
                    item_id INTEGER NOT NULL, unit_price INTEGER NOT NULL,
                    qty INTEGER NOT NULL, time_left TEXT NOT NULL, ts INTEGER NOT NULL,
                    PRIMARY KEY (economy_key, auction_id)
                );
                INSERT INTO prev_blizzard_lots VALUES ('Normal-Horde', 50, 9005, 1000, 10, 'MEDIUM', {t0});
                """
            )
            raw_conn.commit()
            raw_conn.close()
            with SnapshotDB(mig_path) as db:
                row_m = db.conn.execute(
                    "SELECT is_commodity, min_expiry_ts, max_expiry_ts FROM prev_blizzard_lots WHERE auction_id = 50"
                ).fetchone()
                self.assertEqual((int(row_m[0]), int(row_m[1]), int(row_m[2])), (1, 0, 0))
                r_mig = db.record_blizzard_lots("Normal-Horde", t0 + 3600, [])
                self.assertEqual(r_mig["status"], "diffed")
                self.assertEqual(r_mig["obs_items"], 0)

    def test_commodity_scoring_rules_ascending_netting_outlier_cap_and_single_unit(self) -> None:
        t0 = 1_796_400_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "v2_comm.sqlite3") as db:
                lots_t0 = [
                    # Item 3001: p_surv=500, partial shrink at 500 (p_partial_max=500),
                    # full vanish at 500 (== p_surv == p_partial_max -> 0.85) and at 800 (> p_surv -> 0.00)
                    (1, 3001, 500, 10, "LONG", 1),  # shrinks 10 -> 6 (4.0 exact)
                    (2, 3001, 500, 5, "LONG", 1),   # untouched survivor -> p_surv = 500
                    (3, 3001, 500, 4, "LONG", 1),   # vanishes @ 500 == p_surv == p_part -> 4 * 0.85 = 3.4
                    (4, 3001, 800, 10, "LONG", 1),  # vanishes @ 800 > p_surv -> 0.00
                    # Item 3002: complete sellout (p_surv is None) with outlier cap 3 * prev_min = 3000
                    (10, 3002, 1000, 5, "LONG", 1),  # vanishes @ 1000 <= 3000 -> 5 * 0.95 = 4.75
                    (11, 3002, 9999, 20, "LONG", 1), # vanishes @ 9999 > 3000 -> 0.00!
                    # Item 3003: strict ascending netting across 2 vanished front tiers:
                    # tier 1000 (qty 10) + tier 1100 (qty 10), newly posted undercut 12 @ 980 (<5% undercut!)
                    # At 1000: avail=12 -> overlap=10 (*0.55=5.5), net=0, used=10
                    # At 1100: avail=2  -> overlap=2 (*0.15=0.30 since 980 <= int(1100*0.95)=1045), net=8 (*0.95=7.6)
                    # Total = 5.5 + 0.30 + 7.6 = 13.40!
                    (20, 3003, 1000, 10, "LONG", 1),
                    (21, 3003, 1100, 10, "LONG", 1),
                    (22, 3003, 1200, 5, "LONG", 1),  # untouched survivor p_surv=1200
                    # Item 3004: single-unit commodity (qty==1, is_commodity==1)
                    (30, 3004, 500, 1, "LONG", 1),   # vanishes @ 500 < p_surv=600 -> 1 * 0.95 = 0.95
                    (31, 3004, 600, 1, "LONG", 1),   # untouched survivor p_surv=600
                    (32, 3004, 900, 1, "LONG", 1),   # vanishes @ 900 > p_surv=600 -> 0.00!
                ]
                db.record_blizzard_lots("Normal-Horde", t0, lots_t0)

                lots_t1 = [
                    (1, 3001, 500, 6, "LONG", 1),
                    (2, 3001, 500, 5, "LONG", 1),
                    # Item 3002 completely gone!
                    (22, 3003, 1200, 5, "LONG", 1),
                    (23, 3003, 980, 12, "LONG", 1),  # newly posted undercut @ 980
                    (31, 3004, 600, 1, "LONG", 1),
                ]
                db.record_blizzard_lots("Normal-Horde", t1, lots_t1)

                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertAlmostEqual(obs[3001]["weighted_sold"], 4.0 + 3.4, places=4)
                self.assertAlmostEqual(obs[3002]["weighted_sold"], 4.75, places=4)
                self.assertAlmostEqual(obs[3003]["weighted_sold"], 13.4, places=4)
                self.assertAlmostEqual(obs[3004]["weighted_sold"], 0.95, places=4)

    def test_non_commodity_multi_unit_scaling_repost_cap_and_empty_snapshots(self) -> None:
        t0 = 1_796_500_000
        t1 = t0 + 3600
        with tempfile.TemporaryDirectory() as tmp:
            with SnapshotDB(Path(tmp) / "v2_noncomm.sqlite3") as db:
                # Empty snapshots table -> econ_min_ts must fall back safely without error
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t0,
                    [
                        # Multi-unit non-commodity (qty==5, is_commodity==0): 2 stacks @ 1000
                        (1, 4001, 1000, 5, "LONG", 0),
                        (2, 4001, 1000, 5, "LONG", 0),
                        # Reposted non-commodity: 1 stack @ 2000 cancelled & reposted @ 1900 (near_repost -> 0.20)
                        (3, 4002, 2000, 5, "LONG", 0),
                    ],
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t1,
                    [
                        (2, 4001, 1000, 5, "LONG", 0),  # lot 1 (qty 5) cleared: net_drop=5 -> 5*0.85=4.25
                        (4, 4002, 1900, 5, "LONG", 0),  # lot 3 reposted @ 1900 (new_tot>=prev_tot, dir=-1 -> 5*0.20=1.0)
                    ],
                )
                obs = {
                    int(r["item_id"]): dict(r)
                    for r in db.conn.execute(
                        "SELECT * FROM velocity_obs WHERE economy_key = 'Normal-Horde' AND ts = ?",
                        (t1,),
                    ).fetchall()
                }
                self.assertAlmostEqual(obs[4001]["weighted_sold"], 4.25, places=4)
                self.assertAlmostEqual(obs[4002]["weighted_sold"], 1.0, places=4)
                v4001 = db.get_item_velocity("Normal-Horde", 4001)
                self.assertIsNotNone(v4001)
                self.assertEqual(v4001["flags"] & 1, 0)  # non-commodity flag bit 0 == 0

    def test_first_seen_prune_survival_dormant_boe_new_item_damping_and_v2_cutover(
        self,
    ) -> None:
        base_ts = 1_795_000_000
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "v2_windows.sqlite3"
            with SnapshotDB(db_path) as db:
                # 1) Seed 35-day-old dormant BoE 50001 and mature commodity 13511 -> prune_old must preserve item_first_seen!
                old_35d = base_ts - 35 * 86400
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    old_35d,
                    [
                        {"item_id": 50001, "min_buyout": 900000, "market_value": 900000, "qty": 1, "num_auctions": 1},
                        {"item_id": 13511, "min_buyout": 37000, "market_value": 37000, "qty": 50, "num_auctions": 10},
                    ],
                    tz=timezone.utc,
                )
                now_ts = base_ts + 168 * 3600
                pruned = db.prune_old(now_ts=now_ts, retention_days=30)
                self.assertEqual(pruned, 2)
                fs_boe = db.conn.execute(
                    "SELECT first_ts FROM item_first_seen WHERE economy_key = 'Normal-Horde' AND item_id = 50001"
                ).fetchone()
                self.assertIsNotNone(fs_boe)
                self.assertEqual(int(fs_boe[0]), old_35d)

                # Populate 168 hourly velocity_windows [base_ts+1h .. base_ts+168h]
                with db.conn:
                    for h in range(1, 169):
                        db.conn.execute(
                            "INSERT INTO velocity_windows (economy_key, ts, dt_hours) VALUES (?, ?, ?)",
                            ("Normal-Horde", base_ts + h * 3600, 1.0),
                        )
                    # Dormant BoE 50001 sells 1 unit at now_ts -> must stay on 168h denominator (0.143/d), is_new=0!
                    db.conn.execute(
                        "INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 50001, now_ts, 1.0, 1, 1.0, 1),
                    )
                    # New commodity 274273 launched 15h before now_ts (first_ts = now_ts - 15*3600) with 63.0 weighted sold
                    db.conn.execute(
                        "INSERT OR REPLACE INTO item_first_seen VALUES (?, ?, ?)",
                        ("Normal-Horde", 274273, now_ts - 15 * 3600),
                    )
                    db.conn.execute(
                        "INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 274273, now_ts, 1.0, 70, 63.0, 1),
                    )
                    # Brand-new commodity 274299 with only 2 diffs (ts > first_ts): <3 diff gate -> est=0, conf=0
                    db.conn.execute(
                        "INSERT OR REPLACE INTO item_first_seen VALUES (?, ?, ?)",
                        ("Normal-Horde", 274299, now_ts - 2 * 3600),
                    )
                    db.conn.execute(
                        "INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 274299, now_ts, 1.0, 10, 9.5, 1),
                    )
                    # Zero-vanish <7d commodity 274298 listed in prev_blizzard_lots (first seen 10h ago) -> unioned!
                    db.conn.execute(
                        "INSERT OR REPLACE INTO item_first_seen VALUES (?, ?, ?)",
                        ("Normal-Horde", 274298, now_ts - 10 * 3600),
                    )
                    db.conn.executemany(
                        """
                        INSERT INTO prev_blizzard_lots (
                            economy_key, auction_id, item_id, unit_price, qty,
                            time_left, ts, is_commodity, min_expiry_ts, max_expiry_ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            ("Normal-Horde", 701, 274273, 30000, 20, "LONG", now_ts, 1, now_ts + 7200, now_ts + 43200),
                            ("Normal-Horde", 702, 274299, 30000, 10, "LONG", now_ts, 1, now_ts + 7200, now_ts + 43200),
                            ("Normal-Horde", 703, 274298, 30000, 15, "LONG", now_ts, 1, now_ts + 7200, now_ts + 43200),
                        ],
                    )

                db.rebuild_velocity("Normal-Horde", now_ts=now_ts)
                v_boe = db.get_item_velocity("Normal-Horde", 50001)
                self.assertEqual(v_boe["obs_hours"], 168)
                self.assertEqual(v_boe["denom_hours_x10"], 1680)
                self.assertEqual(v_boe["flags"] & 2, 0)  # is_new == 0
                self.assertEqual(v_boe["est_daily_x1000"], int(round((1.0 / 168.0) * 24.0 * 1000.0)))

                v_new = db.get_item_velocity("Normal-Horde", 274273)
                self.assertEqual(v_new["obs_hours"], 15)
                self.assertEqual(v_new["denom_hours_x10"], 240)  # max(24.0, 15.0) = 24.0h
                self.assertEqual(v_new["confidence"], 1)
                self.assertEqual(v_new["flags"], 3)  # is_comm(1) | is_new(2); has_24h=0 under 24h
                self.assertEqual(v_new["est_daily_x1000"], 63000)  # 63.0 / max(1d, 15h/24) = 63.0/d
                self.assertEqual(v_new["est_24h_x1000"], 0)

                v_build = db.get_item_velocity("Normal-Horde", 274299)
                self.assertEqual(v_build["est_daily_x1000"], 9500)  # builds Day 1 immediately: 9.5/d
                self.assertEqual(v_build["confidence"], 1)
                self.assertEqual(v_build["denom_hours_x10"], 240)
                self.assertEqual(v_build["flags"] & 4, 0)  # has_24h == 0

                v_zero_new = db.get_item_velocity("Normal-Horde", 274298)
                self.assertIsNotNone(v_zero_new)
                self.assertEqual(v_zero_new["raw_7d"], 0)
                self.assertEqual(v_zero_new["est_daily_x1000"], 0)
                self.assertEqual(v_zero_new["obs_hours"], 10)
                self.assertEqual(v_zero_new["denom_hours_x10"], 240)
                self.assertEqual(v_zero_new["confidence"], 1)
                self.assertEqual(v_zero_new["flags"] & 3, 3)

            # 2) Test 2 polls 1.6h apart (3.2h tracked) -> builds Day 1 immediately (no 3h hiding!)
            with SnapshotDB(tmp_path / "v2_two_polls.sqlite3") as db:
                t_e0 = base_ts
                with db.conn:
                    for h in range(1, 51):
                        db.conn.execute(
                            "INSERT INTO velocity_windows VALUES (?, ?, ?)",
                            ("Normal-Horde", t_e0 + h * 3600, 1.0),
                        )
                    t_launch = t_e0 + 50 * 3600
                    t_p1 = t_launch + int(1.6 * 3600)
                    t_p2 = t_p1 + int(1.6 * 3600)
                    db.conn.execute("INSERT INTO velocity_windows VALUES (?, ?, ?)", ("Normal-Horde", t_p1, 1.6))
                    db.conn.execute("INSERT INTO velocity_windows VALUES (?, ?, ?)", ("Normal-Horde", t_p2, 1.6))
                    db.conn.execute("INSERT INTO item_first_seen VALUES (?, ?, ?)", ("Normal-Horde", 274276, t_launch))
                    db.conn.execute(
                        "INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 274276, t_p2, 1.6, 5, 4.75, 1),
                    )
                    db.conn.execute(
                        "INSERT INTO prev_blizzard_lots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 99, 274276, 37000, 5, "LONG", t_p2, 1, t_p2 + 7200, t_p2 + 43200),
                    )
                db.rebuild_velocity("Normal-Horde", now_ts=t_p2)
                v_two = db.get_item_velocity("Normal-Horde", 274276)
                self.assertEqual(v_two["est_daily_x1000"], 4750)  # 4.75 sold so far on Day 1
                self.assertEqual(v_two["denom_hours_x10"], 240)
                self.assertEqual(v_two["confidence"], 1)

            # 3) Test v1 -> v2 migration setting velocity_v2_min_ts and cutover activating immediately at >= 1 post-cutover window
            # on a mature >=48h DB, keeping is_new, immediate Day-1 build-up, and <7d zero-vanish union intact!
            cut_path = tmp_path / "v1_cutover.sqlite3"
            raw = sqlite3.connect(str(cut_path))
            raw.executescript(
                """
                CREATE TABLE velocity_obs (
                    economy_key TEXT NOT NULL, item_id INTEGER NOT NULL, ts INTEGER NOT NULL,
                    dt_hours REAL NOT NULL, raw_vanished INTEGER NOT NULL, weighted_sold REAL NOT NULL,
                    floor_dir INTEGER NOT NULL, PRIMARY KEY (economy_key, item_id, ts)
                );
                CREATE TABLE velocity_windows (
                    economy_key TEXT NOT NULL, ts INTEGER NOT NULL, dt_hours REAL NOT NULL,
                    PRIMARY KEY (economy_key, ts)
                );
                CREATE TABLE item_velocity (
                    economy_key TEXT NOT NULL, item_id INTEGER NOT NULL, est_daily_x1000 INTEGER NOT NULL,
                    obs_hours INTEGER NOT NULL, confidence INTEGER NOT NULL, raw_7d INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL, PRIMARY KEY (economy_key, item_id)
                );
                CREATE TABLE prev_blizzard_lots (
                    economy_key TEXT NOT NULL, auction_id INTEGER NOT NULL, item_id INTEGER NOT NULL,
                    unit_price INTEGER NOT NULL, qty INTEGER NOT NULL, time_left TEXT NOT NULL,
                    ts INTEGER NOT NULL, PRIMARY KEY (economy_key, auction_id)
                );
                """
            )
            # Populate 72 pre-upgrade hourly windows (base_ts + 1h .. base_ts + 72h)
            for h in range(1, 73):
                raw.execute(
                    "INSERT INTO velocity_windows VALUES ('Normal-Horde', ?, 1.0)",
                    (base_ts + h * 3600,),
                )
            t_v1_end = base_ts + 72 * 3600
            raw.execute(
                "INSERT INTO velocity_obs VALUES ('Normal-Horde', 13511, ?, 1.0, 100, 5.0, -1)",
                (t_v1_end - 3600,),
            )
            raw.execute(
                "INSERT INTO velocity_obs VALUES ('Normal-Horde', 13511, ?, 1.0, 100, 5.0, -1)",
                (t_v1_end,),
            )
            raw.commit()
            raw.close()

            with SnapshotDB(cut_path) as db:
                self.assertEqual(int(db.get_meta("velocity_v2_min_ts")), t_v1_end + 1)
                t_flask_first = t_v1_end - 12 * 3600  # 12h before cutover -> 15h old at Poll 3
                ts3 = t_v1_end + 3600
                ts4 = t_v1_end + 2 * 3600
                ts5 = t_v1_end + 3 * 3600
                with db.conn:
                    db.conn.execute(
                        "INSERT OR REPLACE INTO item_first_seen VALUES ('Normal-Horde', 13511, ?)",
                        (base_ts + 3600,),
                    )
                    db.conn.execute(
                        "INSERT OR REPLACE INTO item_first_seen VALUES ('Normal-Horde', 274274, ?)",
                        (t_flask_first,),
                    )
                    db.conn.execute(
                        "INSERT OR REPLACE INTO prev_blizzard_lots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 801, 274274, 28000, 10, "LONG", ts4, 1, ts4 + 7200, ts4 + 43200),
                    )
                    # Cutover activates immediately at >=1 post-v2 window -> excludes pre-upgrade 0.05x rows!
                    for ts in (ts3, ts4):
                        db.conn.execute("INSERT INTO velocity_windows VALUES (?, ?, ?)", ("Normal-Horde", ts, 1.0))
                        db.conn.execute("INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)", ("Normal-Horde", 13511, ts, 1.0, 20, 20.0, 1))
                        db.conn.execute("INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)", ("Normal-Horde", 274274, ts, 1.0, 5, 4.2, 1))
                db.rebuild_velocity("Normal-Horde", now_ts=ts4)
                self.assertEqual(db.get_velocity_obs_hours("Normal-Horde", now_ts=ts4), 2)
                v_cut2 = db.get_item_velocity("Normal-Horde", 13511)
                self.assertEqual(v_cut2["raw_7d"], 40)
                self.assertEqual(v_cut2["est_daily_x1000"], 40000)  # 40 sold so far on Day 1

                # Add 3rd post-v2 window (3h tracked post-cutover)
                with db.conn:
                    db.conn.execute("INSERT INTO velocity_windows VALUES (?, ?, ?)", ("Normal-Horde", ts5, 1.0))
                    db.conn.execute("INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)", ("Normal-Horde", 13511, ts5, 1.0, 20, 20.0, 1))
                    db.conn.execute("INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)", ("Normal-Horde", 274274, ts5, 1.0, 5, 4.2, 1))
                    # Post-cutover 1-diff brand-new commodity 274299 (first seen at ts4, 19.0 at ts5)
                    db.conn.execute("INSERT OR REPLACE INTO item_first_seen VALUES ('Normal-Horde', 274299, ?)", (ts4,))
                    db.conn.execute("INSERT INTO velocity_obs VALUES (?, ?, ?, ?, ?, ?, ?)", ("Normal-Horde", 274299, ts5, 1.0, 20, 19.0, 1))
                    db.conn.execute(
                        "INSERT OR REPLACE INTO prev_blizzard_lots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 802, 274299, 30000, 10, "LONG", ts5, 1, ts5 + 7200, ts5 + 43200),
                    )
                    # Post-cutover zero-vanish <7d commodity 274298 (first seen at ts4, listed at ts5 with 0 vanishes)
                    db.conn.execute("INSERT OR REPLACE INTO item_first_seen VALUES ('Normal-Horde', 274298, ?)", (ts4,))
                    db.conn.execute(
                        "INSERT OR REPLACE INTO prev_blizzard_lots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("Normal-Horde", 803, 274298, 30000, 10, "LONG", ts5, 1, ts5 + 7200, ts5 + 43200),
                    )
                db.rebuild_velocity("Normal-Horde", now_ts=ts5)
                self.assertEqual(db.get_velocity_obs_hours("Normal-Horde", now_ts=ts5), 3)
                self.assertAlmostEqual(db.get_velocity_total_hours("Normal-Horde", now_ts=ts5), 3.0)
                v_post = db.get_item_velocity("Normal-Horde", 13511)
                self.assertEqual(v_post["raw_7d"], 60)
                self.assertEqual(v_post["est_daily_x1000"], 60000)  # 60 / max(24, 3) * 24 = 60.0/d
                self.assertEqual(v_post["denom_hours_x10"], 240)
                self.assertEqual(v_post["flags"] & 2, 0)  # mature item -> is_new == 0

                # Pre-cutover <7d flask 274274: 3h v2 tracked, 12.6 sold -> 12.6/d Day-1 build-up
                v_flask = db.get_item_velocity("Normal-Horde", 274274)
                self.assertIsNotNone(v_flask)
                self.assertEqual(v_flask["flags"] & 3, 3)  # is_comm | is_new
                self.assertEqual(v_flask["obs_hours"], 3)
                self.assertEqual(v_flask["confidence"], 1)
                self.assertEqual(v_flask["denom_hours_x10"], 240)
                self.assertEqual(v_flask["est_daily_x1000"], 12600)

                # Post-cutover 1-diff commodity 274299: shows 19.0/d immediately on Day 1!
                v_burst = db.get_item_velocity("Normal-Horde", 274299)
                self.assertIsNotNone(v_burst)
                self.assertEqual(v_burst["flags"] & 3, 3)
                self.assertEqual(v_burst["flags"] & 4, 0)
                self.assertEqual(v_burst["est_daily_x1000"], 19000)
                self.assertEqual(v_burst["confidence"], 1)
                self.assertEqual(v_burst["obs_hours"], 1)
                self.assertEqual(v_burst["denom_hours_x10"], 240)

                # Post-cutover zero-vanish <7d commodity 274298: unioned into item_velocity with 0.0/d Day 1
                v_zv = db.get_item_velocity("Normal-Horde", 274298)
                self.assertIsNotNone(v_zv)
                self.assertEqual(v_zv["raw_7d"], 0)
                self.assertEqual(v_zv["est_daily_x1000"], 0)
                self.assertEqual(v_zv["confidence"], 1)
                self.assertEqual(v_zv["denom_hours_x10"], 240)
                self.assertEqual(v_zv["flags"] & 3, 3)

            # 4) Explicit hourly Day-1 build-up (100 -> 200 -> 300) and multi-day averaging (48h: 600/2 = 300)
            with SnapshotDB(tmp_path / "day1_buildup.sqlite3") as db:
                t0 = base_ts
                with db.conn:
                    db.conn.execute("INSERT INTO velocity_windows VALUES ('Normal-Horde', ?, 1.0)", (t0,))
                    db.conn.execute("INSERT INTO velocity_obs VALUES ('Normal-Horde', 274274, ?, 1.0, 100, 100.0, 1)", (t0,))
                db.rebuild_velocity("Normal-Horde", now_ts=t0)
                h1 = db.get_item_velocity("Normal-Horde", 274274)
                self.assertEqual(h1["est_daily_x1000"], 100000)
                self.assertEqual(h1["denom_hours_x10"], 240)
                self.assertEqual(h1["confidence"], 1)

                with db.conn:
                    db.conn.execute("INSERT INTO velocity_windows VALUES ('Normal-Horde', ?, 1.0)", (t0 + 3600,))
                    db.conn.execute("INSERT INTO velocity_obs VALUES ('Normal-Horde', 274274, ?, 1.0, 100, 100.0, 1)", (t0 + 3600,))
                db.rebuild_velocity("Normal-Horde", now_ts=t0 + 3600)
                h2 = db.get_item_velocity("Normal-Horde", 274274)
                self.assertEqual(h2["est_daily_x1000"], 200000)
                self.assertEqual(h2["denom_hours_x10"], 240)

                with db.conn:
                    db.conn.execute("INSERT INTO velocity_windows VALUES ('Normal-Horde', ?, 1.0)", (t0 + 2 * 3600,))
                    db.conn.execute("INSERT INTO velocity_obs VALUES ('Normal-Horde', 274274, ?, 1.0, 100, 100.0, 1)", (t0 + 2 * 3600,))
                db.rebuild_velocity("Normal-Horde", now_ts=t0 + 2 * 3600)
                h3 = db.get_item_velocity("Normal-Horde", 274274)
                self.assertEqual(h3["est_daily_x1000"], 300000)
                self.assertEqual(h3["denom_hours_x10"], 240)

                with db.conn:
                    for h in range(3, 48):
                        ts_h = t0 + h * 3600
                        qty_h = 300.0 if h == 47 else 0.0
                        db.conn.execute("INSERT INTO velocity_windows VALUES ('Normal-Horde', ?, 1.0)", (ts_h,))
                        if qty_h > 0:
                            db.conn.execute("INSERT INTO velocity_obs VALUES ('Normal-Horde', 274274, ?, 1.0, 300, 300.0, 1)", (ts_h,))
                db.rebuild_velocity("Normal-Horde", now_ts=t0 + 47 * 3600)
                h48 = db.get_item_velocity("Normal-Horde", 274274)
                self.assertEqual(h48["est_daily_x1000"], 300000)  # 600 / 2 days = 300/day
                self.assertEqual(h48["denom_hours_x10"], 480)
                self.assertEqual(h48["confidence"], 2)

    def test_meta_velocity_total_hours_x10_and_velocity_truncated_lua51(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "v2_trunc.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")
            t0 = int(datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp())
            t1 = t0 + int(1.5 * 3600)

            with SnapshotDB(db_path) as db:
                items = [
                    {
                        "item_id": 13468 + i,
                        "min_buyout": 50000 + i * 100,
                        "market_value": 51000 + i * 100,
                        "qty": 20,
                        "num_auctions": 4,
                    }
                    for i in range(15)
                ]
                db.ingest_snapshot("Normal-Horde", "blizzard", t1, items, tz=timezone.utc)
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t0,
                    [(100 + i, 13468 + i, 50000 + i * 100, 10, "LONG", 1) for i in range(15)],
                )
                db.record_blizzard_lots(
                    "Normal-Horde",
                    t1,
                    [(100 + i, 13468 + i, 50000 + i * 100, 6, "LONG", 1) for i in range(15)],
                )
                db.rebuild_heatmaps("Normal-Horde", now_ts=t1, retention_days=30)

                res_full = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=8 * 1024 * 1024,
                    now_ts=t1,
                )
                self.assertFalse(res_full["economies"]["Normal-Horde"]["velocity_truncated"])
                self.assertEqual(res_full["economies"]["Normal-Horde"]["velocity_total_hours_x10"], 15)

                full_txt = (out_dir / "SnapshotData.lua").read_text(encoding="ascii")
                base_no_vel_h7 = sum(
                    len((ln + "\n").encode("ascii"))
                    for ln in full_txt.splitlines()
                    if '"VELOCITY"' not in ln
                    and '"QTY24"' not in ln
                    and '"QTY7D"' not in ln
                    and '"HEAT7X24"' not in ln
                )
                vel_line = [ln for ln in full_txt.splitlines() if '"VELOCITY"' in ln][0]
                first_vel_only = vel_line.split(";")[0] + "]])\n"
                tight_cap = base_no_vel_h7 + len(first_vel_only.encode("ascii")) + 10

                res_trunc = export_snapshot_lua(
                    db=db,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    retention_days=30,
                    max_export_bytes=tight_cap,
                    now_ts=t1,
                )
                self.assertTrue(res_trunc["truncated"])
                self.assertLessEqual(res_trunc["bytes"], tight_cap)
                self.assertTrue(res_trunc["economies"]["Normal-Horde"]["velocity_truncated"])
                self.assertLess(res_trunc["economies"]["Normal-Horde"]["velocity_count"], 15)

                self.assertTrue(LUA_EXE.is_file(), f"lua.exe missing at {LUA_EXE}")
                harness = tmp_path / "verify_v2_trunc.lua"
                harness.write_text(
                    r"""
local byTag = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    byTag[tag] = data
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)
local metaFn = assert(loadstring(byTag["META"]))
setfenv(metaFn, {})
local meta = metaFn()
assert(meta.velocityTotalHoursX10 == 15, "expected velocityTotalHoursX10=15, got " .. tostring(meta.velocityTotalHoursX10))
assert(meta.velocityTruncated == true, "expected velocityTruncated=true")
assert(meta.velocityCount > 0 and meta.velocityCount < 15, "expected partial velocityCount, got " .. tostring(meta.velocityCount))
print("LUA51_V2_TRUNC_OK")
""",
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [
                        str(LUA_EXE),
                        str(harness),
                        str(out_dir / "MerchantMaster_Snapshots.lua"),
                        str(out_dir / "SnapshotData.lua"),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("LUA51_V2_TRUNC_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
