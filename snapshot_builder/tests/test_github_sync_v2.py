"""Comprehensive unit and integration tests for SnapshotMaker V2 GitHub Sync, CLI, and GUI."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from snapshot_builder.__main__ import (
    _sanitize_log_message,
    main as cli_main,
)
from snapshot_builder.config import (
    DEFAULT_GITHUB_REPO,
    DEFAULT_GITHUB_TAG,
    SYNC_MODE_BLIZZARD,
    SYNC_MODE_GITHUB,
    SYNC_MODE_PUBLISHER,
    format_bytes_decimal,
    load_runner_config,
    save_runner_config,
    validate_github_repo,
    validate_github_tag,
)
from snapshot_builder.db import SnapshotDB
from snapshot_builder.github_sync import (
    LATEST_LUA_FILENAME,
    MANIFEST_FILENAME,
    META_LATEST_FILENAME,
    build_release_bundle,
    plan_github_pull,
    publish_to_github,
    pull_from_github,
    pull_prebuilt_lua_from_github,
    validate_asset_filename,
)
from snapshot_builder.setup_gui import (
    _schedule_section_title,
    apply_gui_values,
    build_gui_state,
    format_post_sync_summary,
    resolve_sync_mode,
)


def _find_lua_exe() -> Path:
    env_lua = os.environ.get("LUA_BIN", "").strip()
    if env_lua:
        return Path(env_lua)
    for name in ("lua5.1", "lua51", "lua"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for cand in sorted(
        Path.home().glob(
            ".vscode/extensions/actboy168.lua-debug-*/runtime/**/lua51/lua.exe"
        ),
        reverse=True,
    ):
        if cand.is_file():
            return cand
    return Path("lua5.1")


LUA_EXE = _find_lua_exe()


def _utc_ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc).timestamp())


class _FakeReleaseApiClient:
    """In-memory mock of GitHubReleaseClient recording call order and assets."""

    def __init__(self, initial_assets: dict[str, bytes] | None = None) -> None:
        self._next_id = 100
        self.assets: dict[str, dict[str, object]] = {}
        self.asset_bytes: dict[str, bytes] = {}
        self.upload_order: list[str] = []
        self.deleted_names: list[str] = []
        if initial_assets:
            for name, payload in initial_assets.items():
                aid = self._next_id
                self._next_id += 1
                self.assets[name] = {
                    "id": aid,
                    "name": name,
                    "size": len(payload),
                    "browser_download_url": f"https://example.invalid/assets/{name}",
                }
                self.asset_bytes[name] = payload

    def ensure_release(self, repo: str, tag: str) -> dict[str, object]:
        return {
            "id": 1,
            "tag_name": tag,
            "upload_url": f"https://uploads.github.com/repos/{repo}/releases/1/assets{{?name,label}}",
        }

    def list_assets(self, release: dict[str, object]) -> list[dict[str, object]]:
        return list(self.assets.values())

    def download_asset(self, url: str) -> bytes:
        name = url.rsplit("/", 1)[-1]
        return self.asset_bytes[name]

    def delete_asset(self, asset_id: int) -> None:
        for name, meta in list(self.assets.items()):
            if int(meta["id"]) == int(asset_id):
                self.deleted_names.append(name)
                del self.assets[name]
                self.asset_bytes.pop(name, None)
                break

    def upload_asset(
        self,
        release: dict[str, object],
        filename: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict[str, object]:
        aid = self._next_id
        self._next_id += 1
        entry = {
            "id": aid,
            "name": filename,
            "size": len(data),
            "browser_download_url": f"https://example.invalid/assets/{filename}",
        }
        self.assets[filename] = entry
        self.asset_bytes[filename] = data
        self.upload_order.append(filename)
        return entry


class TestDecimalByteFormatting(unittest.TestCase):
    def test_format_bytes_decimal_units_and_no_binary_prefixes(self) -> None:
        cases = (
            (0, "0 B"),
            (512, "512 B"),
            (999, "999 B"),
            (1_000, "1.00 KB"),
            (12_500, "12.5 KB"),
            (412_680, "413 KB"),
            (1_000_000, "1.00 MB"),
            (8_390_000, "8.39 MB"),
            (297_520_000, "298 MB"),
            (1_000_000_000, "1.00 GB"),
            (2_450_000_000, "2.45 GB"),
            (-1_500, "-1.50 KB"),
        )
        for raw, expected in cases:
            formatted = format_bytes_decimal(raw)
            self.assertEqual(formatted, expected, f"raw={raw}")
            for forbidden in ("KiB", "MiB", "GiB", "TiB"):
                self.assertNotIn(forbidden, formatted)


class TestGitHubSyncBundleAndDelta(unittest.TestCase):
    def _seed_hour(
        self,
        db: SnapshotDB,
        ts: int,
        lotus_price: int,
        cloth_price: int,
        with_depth: bool = False,
    ) -> None:
        db.ingest_snapshot(
            "Normal-Horde",
            "blizzard",
            ts,
            [
                {
                    "item_id": 13468,
                    "min_buyout": lotus_price,
                    "market_value": lotus_price + 2000,
                    "qty": 10,
                    "num_auctions": 4,
                    "depth_tiers": [(lotus_price, 4), (lotus_price + 2000, 6)]
                    if with_depth
                    else None,
                },
                {
                    "item_id": 14047,
                    "min_buyout": cloth_price,
                    "market_value": cloth_price + 20,
                    "qty": 40,
                    "num_auctions": 8,
                },
            ],
            tz=timezone.utc,
            include_depth=with_depth,
        )

    def test_build_release_bundle_daily_hourly_meta_cleanup_and_deterministic_sha256(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pub.sqlite3"
            stage_dir = tmp_path / "stage"
            stage_dir.mkdir()

            # Pre-seed stale files that build_release_bundle must delete:
            # 1) expired >30d daily file, 2) compacted prior-day hourly file
            stale_day = stage_dir / "mm-day-2026-09-01.csv.gz"
            stale_hour = stage_dir / "mm-hour-2026-11-26-23.csv.gz"
            stale_day.write_bytes(b"stale-day")
            stale_hour.write_bytes(b"stale-hour")

            now_ts = _utc_ts(2026, 11, 27, 4, 30)
            with SnapshotDB(db_path) as db:
                # 35 days old -> outside 30-day rolling window
                self._seed_hour(db, _utc_ts(2026, 10, 20, 10), 50000, 300)
                # 2 completed past days inside 30-day window
                self._seed_hour(db, _utc_ts(2026, 11, 25, 14), 70000, 450)
                self._seed_hour(db, _utc_ts(2026, 11, 26, 18), 75000, 480)
                # Today's hours 00..03
                for hh in range(4):
                    self._seed_hour(
                        db,
                        _utc_ts(2026, 11, 27, hh, 15),
                        80000 + hh * 1000,
                        500 + hh * 10,
                        with_depth=(hh == 3),
                    )

                b1 = build_release_bundle(
                    db=db, stage_dir=stage_dir, now_ts=now_ts, retention_days=30
                )
                b2 = build_release_bundle(
                    db=db, stage_dir=stage_dir, now_ts=now_ts, retention_days=30
                )

            m1 = b1["manifest"]
            m2 = b2["manifest"]
            self.assertEqual(m1["today_utc"], "2026-11-27")
            self.assertEqual(
                [d["filename"] for d in m1["days"]],
                ["mm-day-2026-11-25.csv.gz", "mm-day-2026-11-26.csv.gz"],
            )
            self.assertEqual(
                [h["filename"] for h in m1["today_hours"]],
                [
                    "mm-hour-2026-11-27-00.csv.gz",
                    "mm-hour-2026-11-27-01.csv.gz",
                    "mm-hour-2026-11-27-02.csv.gz",
                    "mm-hour-2026-11-27-03.csv.gz",
                ],
            )
            self.assertEqual(m1["meta_latest"]["filename"], META_LATEST_FILENAME)
            self.assertEqual(m1["meta_latest"]["item_depth_count"], 1)

            # Stale files cleaned up automatically
            self.assertFalse(stale_day.exists())
            self.assertFalse(stale_hour.exists())
            self.assertIn("mm-day-2026-09-01.csv.gz", b1["deleted_files"])
            self.assertIn("mm-hour-2026-11-26-23.csv.gz", b1["deleted_files"])

            # Deterministic SHA256 across repeated builds
            self.assertEqual(m1, m2)
            self.assertNotIn("KiB", b1["total_bytes_human"])
            self.assertNotIn("MiB", b1["total_bytes_human"])

    def test_pull_from_github_cold_resync_and_missing_hours_catchup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "publisher.sqlite3"
            con_db_path = tmp_path / "consumer.sqlite3"
            stage_dir = tmp_path / "release_stage"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0)\n\tI(14047, "Runecloth", 0)\n',
                encoding="utf-8",
            )

            # Phase 1: Publisher has 2 past days + today hours 00..07 (snapshot at 07:30 UTC)
            t_07 = _utc_ts(2026, 11, 27, 7, 30)
            with SnapshotDB(pub_db_path) as pub_db:
                self._seed_hour(pub_db, _utc_ts(2026, 11, 25, 12), 70000, 400)
                self._seed_hour(pub_db, _utc_ts(2026, 11, 26, 12), 75000, 450)
                for hh in range(8):
                    self._seed_hour(
                        pub_db,
                        _utc_ts(2026, 11, 27, hh, 15),
                        80000 + hh * 1000,
                        500 + hh * 5,
                        with_depth=(hh == 7),
                    )
                build_release_bundle(
                    db=pub_db, stage_dir=stage_dir, now_ts=t_07, retention_days=30
                )

            # Cold pull into empty consumer DB
            with SnapshotDB(con_db_path) as con_db:
                res_cold = pull_from_github(
                    db=con_db,
                    local_dir=stage_dir,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                )
                self.assertTrue(res_cold["ok"])
                # 2 days + 8 hours + 1 meta = 11 packages
                self.assertEqual(res_cold["packages_downloaded"], 11)
                self.assertGreater(res_cold["bytes_downloaded"], 0)
                self.assertEqual(con_db.get_item_latest("Normal-Horde", 13468)["min_buyout"], 87000)

                # Immediate re-sync skips identical SHA256 (0 packages, 0 bytes!)
                res_noop = pull_from_github(
                    db=con_db,
                    local_dir=stage_dir,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                )
                self.assertTrue(res_noop["plan"]["up_to_date"])
                self.assertEqual(res_noop["packages_downloaded"], 0)
                self.assertEqual(res_noop["bytes_downloaded"], 0)
                self.assertEqual(res_noop["bytes_human"], "0 B")

            # Phase 2: PC was off from 07:30 -> 11:30 UTC; publisher adds hours 08, 09, 10, 11
            t_11 = _utc_ts(2026, 11, 27, 11, 30)
            with SnapshotDB(pub_db_path) as pub_db:
                for hh in (8, 9, 10, 11):
                    self._seed_hour(
                        pub_db,
                        _utc_ts(2026, 11, 27, hh, 15),
                        90000 + (hh - 8) * 1000,
                        600 + (hh - 8) * 10,
                        with_depth=(hh == 11),
                    )
                b_11 = build_release_bundle(
                    db=pub_db, stage_dir=stage_dir, now_ts=t_11, retention_days=30
                )

            # Plan against consumer DB: MUST select ONLY hours 08, 09, 10, 11 (zero past days, zero 00..07)
            with SnapshotDB(con_db_path) as con_db:
                plan = plan_github_pull(con_db, b_11["manifest"], retention_days=30)
                self.assertEqual(plan["missing_days"], [])
                self.assertEqual(
                    [h["hour_utc"] for h in plan["missing_hours"]],
                    ["08", "09", "10", "11"],
                )
                self.assertTrue(plan["need_meta"])

                # Spy fetcher verifies ONLY manifest + hours 08..11 + updated meta are downloaded
                fetched_files: list[str] = []

                def spy_fetcher(url: str) -> bytes:
                    fname = url.rsplit("/", 1)[-1]
                    fetched_files.append(fname)
                    return (stage_dir / fname).read_bytes()

                res_catchup = pull_from_github(
                    db=con_db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    out_dir=out_dir,
                    catalog_path=cat_file,
                    fetcher=spy_fetcher,
                )

                self.assertEqual(
                    fetched_files,
                    [
                        MANIFEST_FILENAME,
                        "mm-hour-2026-11-27-08.csv.gz",
                        "mm-hour-2026-11-27-09.csv.gz",
                        "mm-hour-2026-11-27-10.csv.gz",
                        "mm-hour-2026-11-27-11.csv.gz",
                        META_LATEST_FILENAME,
                    ],
                )
                self.assertEqual(res_catchup["packages_downloaded"], 5)
                self.assertEqual(res_catchup["rows_ingested"], 8)  # 4 hours * 2 items
                self.assertEqual(
                    con_db.get_item_latest("Normal-Horde", 13468)["min_buyout"], 93000
                )
                self.assertEqual(
                    con_db.get_item_depth("Normal-Horde", 13468)["tiers"],
                    [(93000, 4), (95000, 6)],
                )
                cells = con_db.get_heatmap_cells("Normal-Horde")
                self.assertIn(13468, cells)
                # 2 past days (hours 12, 12) + 12 distinct hours today (00..11) -> >= 12 slots
                self.assertGreaterEqual(len(cells[13468]), 12)

            snap_lua = out_dir / "SnapshotData.lua"
            self.assertTrue(snap_lua.is_file())
            self.assertGreater(snap_lua.stat().st_size, 0)
            if LUA_EXE.is_file():
                harness = tmp_path / "verify_v2_lua.lua"
                harness.write_text(
                    r"""
local tags = {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    tags[tag] = data
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)
assert(tags["META"] ~= nil and tags["LATEST"] ~= nil and tags["DEPTH"] ~= nil)
assert(string.find(tags["LATEST"], "13468:", 1, true) ~= nil)
print("LUA51_V2_PULL_OK")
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
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("LUA51_V2_PULL_OK", proc.stdout)

    def test_latest_only_compare_houses_force_pull_and_source_mode_lua(self) -> None:
        from snapshot_builder.__main__ import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub.sqlite3"
            con_db_path = tmp_path / "con.sqlite3"
            stage_dir = tmp_path / "release_stage"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text(
                '\tI(13468, "Black Lotus", 0)\n\tI(14047, "Runecloth", 0)\n',
                encoding="utf-8",
            )

            now_ts = _utc_ts(2026, 11, 27, 9, 30)
            with SnapshotDB(pub_db_path) as pub_db:
                self._seed_hour(pub_db, _utc_ts(2026, 11, 27, 9, 15), 82000, 520, with_depth=True)
                pub_db.ingest_latest_only(
                    "Normal-Alliance",
                    "blizzard",
                    _utc_ts(2026, 11, 27, 9, 15),
                    [{"item_id": 13468, "min_buyout": 99000, "market_value": 101000, "qty": 5, "num_auctions": 2}],
                )
                pub_db.ingest_latest_only(
                    "PvP-Horde",
                    "blizzard",
                    _utc_ts(2026, 11, 27, 9, 15),
                    [{"item_id": 14047, "min_buyout": 650, "market_value": 700, "qty": 20, "num_auctions": 4}],
                )
                bundle = build_release_bundle(db=pub_db, stage_dir=stage_dir, now_ts=now_ts, retention_days=30)

            import gzip
            meta_payload = json.loads(
                gzip.decompress((stage_dir / META_LATEST_FILENAME).read_bytes()).decode("utf-8")
            )
            self.assertIn("Normal-Alliance", meta_payload.get("latest_only_economies", []))
            self.assertIn("PvP-Horde", meta_payload.get("latest_only_economies", []))

            with SnapshotDB(con_db_path) as con_db:
                res1 = pull_from_github(db=con_db, local_dir=stage_dir, out_dir=out_dir, catalog_path=cat_file)
                self.assertTrue(res1["ok"])
                self.assertEqual(con_db.get_item_latest("Normal-Alliance", 13468)["min_buyout"], 99000)
                self.assertEqual(con_db.get_item_latest("PvP-Horde", 14047)["min_buyout"], 650)
                snap_cnt = con_db.conn.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE economy_key IN ('Normal-Alliance', 'PvP-Horde')"
                ).fetchone()[0]
                self.assertEqual(snap_cnt, 0)

                # force=True re-downloads packages even when consumer DB already matches manifest SHA256
                res_force = pull_from_github(
                    db=con_db, local_dir=stage_dir, out_dir=out_dir, catalog_path=cat_file, force=True
                )
                self.assertFalse(res_force["plan"]["up_to_date"])
                self.assertGreaterEqual(res_force["packages_downloaded"], 2)

            # Exported Lua carries sourceMode="github" and compare economies
            snap_text = (out_dir / "SnapshotData.lua").read_text(encoding="utf-8")
            self.assertIn('sourceMode="github"', snap_text)
            self.assertIn("Normal-Alliance", snap_text)
            self.assertIn("PvP-Horde", snap_text)
            if LUA_EXE.is_file():
                harness = tmp_path / "verify_multi_house.lua"
                harness.write_text(
                    r"""
local tags, loaded_econs = {}, {}
_G.MERCHANTMASTER_LOAD_SNAPSHOTS = function(tag, econ, data)
    tags[tag] = data
    if econ and econ ~= "" then loaded_econs[econ] = true end
end
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(loadfile(arg[2]))("MerchantMaster_Snapshots", ns)
assert(loaded_econs["Normal-Horde"] and loaded_econs["Normal-Alliance"] and loaded_econs["PvP-Horde"])
assert(tags["SYSTEM"] ~= nil)
local sys_tbl = assert(loadstring(tags["SYSTEM"]))()
assert(sys_tbl.sourceMode == "github")
print("LUA51_MULTI_HOUSE_OK")
""",
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [str(LUA_EXE), str(harness), str(out_dir / "MerchantMaster_Snapshots.lua"), str(out_dir / "SnapshotData.lua")],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("LUA51_MULTI_HOUSE_OK", proc.stdout)

            # CLI `sync --source github --force` forwards force=True cleanly
            fake_pull = {"ok": True, "skipped": False, "source": "github", "packages_downloaded": 1}
            with mock.patch("snapshot_builder.__main__.pull_from_github", return_value=fake_pull) as m_pull:
                rc = cli_main(
                    [
                        "sync",
                        "--source",
                        "github",
                        "--force",
                        "--db",
                        str(con_db_path),
                        "--out-dir",
                        str(out_dir),
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(m_pull.call_args.kwargs.get("force"))

    def test_sha256_mismatch_rejects_before_db_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub.sqlite3"
            con_db_path = tmp_path / "con.sqlite3"
            stage_dir = tmp_path / "stage"

            now_ts = _utc_ts(2026, 11, 27, 10, 0)
            with SnapshotDB(pub_db_path) as pub_db:
                self._seed_hour(pub_db, _utc_ts(2026, 11, 26, 12), 70000, 400)
                self._seed_hour(pub_db, _utc_ts(2026, 11, 27, 9), 80000, 500)
                build_release_bundle(db=pub_db, stage_dir=stage_dir, now_ts=now_ts)

            # Corrupt the hourly file AFTER manifest.json was signed with valid SHA256
            hour_file = stage_dir / "mm-hour-2026-11-27-09.csv.gz"
            hour_file.write_bytes(hour_file.read_bytes() + b"TAMPERED")

            with SnapshotDB(con_db_path) as con_db:
                with self.assertRaises(ValueError) as ctx:
                    pull_from_github(db=con_db, local_dir=stage_dir, out_dir=None)
                self.assertIn("SHA256 mismatch", str(ctx.exception))
                # Even the earlier valid day file must NOT have been committed!
                snap_cnt = con_db.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
                pkg_cnt = con_db.conn.execute(
                    "SELECT COUNT(*) FROM github_sync_packages"
                ).fetchone()[0]
                self.assertEqual(snap_cnt, 0)
                self.assertEqual(pkg_cnt, 0)

    def test_repo_tag_and_asset_traversal_rejection(self) -> None:
        for bad_repo in ("", "no-slash", "../evil/repo", "owner/..", "a/b/c", "owner/repo name"):
            with self.assertRaises(ValueError):
                validate_github_repo(bad_repo)
        for bad_tag in ("", "..", "a/b", "v1..2", "tag with space"):
            with self.assertRaises(ValueError):
                validate_github_tag(bad_tag)
        for bad_asset in ("", "..", "../secret.txt", "sub/file.csv.gz", r"a\b.csv.gz", "bad name.gz"):
            with self.assertRaises(ValueError):
                validate_asset_filename(bad_asset)

        # Malicious manifest.json attempting path traversal is rejected cleanly
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stage_dir = tmp_path / "stage"
            stage_dir.mkdir()
            bad_manifest = {
                "schema_version": 2,
                "today_utc": "2026-11-27",
                "generated_at": _utc_ts(2026, 11, 27, 10),
                "days": [
                    {
                        "package_key": "day:2026-11-26",
                        "day_utc": "2026-11-26",
                        "filename": "../outside.csv.gz",
                        "sha256": "0" * 64,
                        "bytes": 10,
                    }
                ],
                "today_hours": [],
                "meta_latest": None,
            }
            (stage_dir / MANIFEST_FILENAME).write_text(
                json.dumps(bad_manifest), encoding="utf-8"
            )
            with SnapshotDB(tmp_path / "con.sqlite3") as con_db:
                with self.assertRaises(ValueError):
                    pull_from_github(db=con_db, local_dir=stage_dir, out_dir=None)

    def test_publish_to_github_dry_run_and_mock_upload_skip_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pub.sqlite3"
            stage_dir = tmp_path / "stage"
            now_ts = _utc_ts(2026, 11, 27, 10, 0)

            with SnapshotDB(db_path) as db:
                self._seed_hour(db, _utc_ts(2026, 11, 26, 12), 75000, 450)
                self._seed_hour(db, _utc_ts(2026, 11, 27, 9), 82000, 520, with_depth=True)

                # 1. Dry-run stages files without requiring token or calling API
                dry = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    dry_run=True,
                    now_ts=now_ts,
                )
                self.assertTrue(dry["ok"] and dry["dry_run"])
                self.assertIn(MANIFEST_FILENAME, dry["planned_assets"])
                self.assertIn("mm-day-2026-11-26.csv.gz", dry["planned_assets"])
                self.assertIn("mm-hour-2026-11-27-09.csv.gz", dry["planned_assets"])
                self.assertNotIn("KiB", dry["total_bundle_bytes_human"])
                self.assertNotIn("MiB", dry["total_bundle_bytes_human"])

                # 2. Live mock upload: uploads data assets BEFORE manifest.json, deletes obsolete remote assets
                fake_client = _FakeReleaseApiClient(
                    initial_assets={
                        "mm-day-2026-09-01.csv.gz": b"expired-day",
                        "mm-hour-2026-11-26-22.csv.gz": b"superseded-hour",
                    }
                )
                live1 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    dry_run=False,
                    now_ts=now_ts,
                    api_client=fake_client,
                )
                self.assertTrue(live1["ok"] and not live1["dry_run"])
                self.assertEqual(fake_client.upload_order[-1], MANIFEST_FILENAME)
                self.assertGreater(live1["bytes_uploaded"], 0)
                self.assertIn("mm-day-2026-09-01.csv.gz", live1["deleted_remote"])
                self.assertIn("mm-hour-2026-11-26-22.csv.gz", live1["deleted_remote"])

                # 3. Re-publish unchanged DB skips all assets (0 bytes uploaded)
                fake_client.upload_order.clear()
                live2 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    dry_run=False,
                    now_ts=now_ts,
                    api_client=fake_client,
                )
                self.assertEqual(live2["uploaded"], [])
                self.assertEqual(live2["bytes_uploaded"], 0)
                self.assertIn(MANIFEST_FILENAME, live2["skipped_unchanged"])


class TestCLIV2AndTokenSanitization(unittest.TestCase):
    def test_sanitize_log_message_scrubs_github_tokens_and_env(self) -> None:
        ghp_tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD"
        pat_tok = "github_pat_11ABCDEFG0123456789_secretValue999"
        env_tok = "custom_env_github_secret_token_777"
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": env_tok}, clear=False):
            msg = (
                f"upload failed ghp={ghp_tok} pat={pat_tok} "
                f"url=https://api.github.com/x?token=inline_query_tok_888&a=1 "
                f"env={env_tok}"
            )
            cleaned = _sanitize_log_message(msg)
        for secret in (ghp_tok, pat_tok, env_tok, "inline_query_tok_888"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertIn("&a=1", cleaned)

    def test_cli_pull_publish_sync_routing_and_os_scheduler_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub.sqlite3"
            con_db_path = tmp_path / "con.sqlite3"
            stage_dir = tmp_path / "stage"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"
            cfg_file = tmp_path / "runner_config.json"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")

            now_ts = _utc_ts(2026, 11, 27, 11, 0)
            with SnapshotDB(pub_db_path) as pub_db:
                pub_db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    _utc_ts(2026, 11, 27, 10, 15),
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 88000,
                            "market_value": 90000,
                            "qty": 5,
                            "num_auctions": 2,
                        }
                    ],
                    tz=timezone.utc,
                )
                build_release_bundle(db=pub_db, stage_dir=stage_dir, now_ts=now_ts)

            # 1. CLI pull-github --check-only and live pull
            out_chk = io.StringIO()
            with (
                mock.patch("sys.stdout", out_chk),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
            ):
                rc_chk = cli_main(
                    [
                        "pull-github",
                        "--local-dir",
                        str(stage_dir),
                        "--db",
                        str(con_db_path),
                        "--out-dir",
                        str(out_dir),
                        "--log-file",
                        str(log_file),
                        "--check-only",
                    ]
                )
            self.assertEqual(rc_chk, 0)
            self.assertIn("check-only", out_chk.getvalue())
            self.assertIn("10:00", out_chk.getvalue())
            self.assertNotIn("KiB", out_chk.getvalue())
            self.assertNotIn("MiB", out_chk.getvalue())

            out_pull = io.StringIO()
            with (
                mock.patch("sys.stdout", out_pull),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
            ):
                rc_pull = cli_main(
                    [
                        "pull-github",
                        "--local-dir",
                        str(stage_dir),
                        "--db",
                        str(con_db_path),
                        "--out-dir",
                        str(out_dir),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_pull, 0)
            self.assertIn("caught up hours", out_pull.getvalue())
            self.assertIn("[export]", out_pull.getvalue())
            self.assertNotIn("KiB", out_pull.getvalue())
            self.assertNotIn("MiB", out_pull.getvalue())
            self.assertTrue((out_dir / "SnapshotData.lua").is_file())

            # 2. CLI publish-github --dry-run & missing token rejection
            out_pub = io.StringIO()
            err_pub = io.StringIO()
            with (
                mock.patch("sys.stdout", out_pub),
                mock.patch("sys.stderr", err_pub),
                mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_DATA_DIR": str(tmp_path)},
                    clear=True,
                ),
            ):
                rc_dry = cli_main(
                    [
                        "publish-github",
                        "--db",
                        str(pub_db_path),
                        "--out-dir",
                        str(out_dir),
                        "--stage-dir",
                        str(tmp_path / "pub_stage"),
                        "--log-file",
                        str(log_file),
                        "--dry-run",
                    ]
                )
                rc_notok = cli_main(
                    [
                        "publish-github",
                        "--db",
                        str(pub_db_path),
                        "--out-dir",
                        str(out_dir),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_dry, 0)
            self.assertIn("dry-run", out_pub.getvalue())
            self.assertNotIn("KiB", out_pub.getvalue())
            self.assertNotIn("MiB", out_pub.getvalue())
            self.assertEqual(rc_notok, 2)
            self.assertIn("GITHUB_TOKEN", err_pub.getvalue())

            # 3. CLI sync routing via runner_config sync_mode="github" (ZERO Blizzard creds!)
            save_runner_config(
                {
                    "sync_mode": SYNC_MODE_GITHUB,
                    "github_repo": DEFAULT_GITHUB_REPO,
                    "github_tag": DEFAULT_GITHUB_TAG,
                },
                path=cfg_file,
            )
            out_sync_gh = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MERCHANTMASTER_DATA_DIR": str(tmp_path),
                        "MERCHANTMASTER_RUNNER_CONFIG": str(cfg_file),
                    },
                    clear=True,
                ),
                mock.patch("sys.stdout", out_sync_gh),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch(
                    "snapshot_builder.__main__.poll_blizzard",
                    side_effect=AssertionError("poll_blizzard must not run in github mode"),
                ),
            ):
                rc_gh_sync = cli_main(
                    [
                        "sync",
                        "--local-dir",
                        str(stage_dir),
                        "--db",
                        str(tmp_path / "sync_gh.sqlite3"),
                        "--out-dir",
                        str(tmp_path / "out_gh"),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_gh_sync, 0)
            self.assertIn("[github-pull]", out_sync_gh.getvalue())

            # 4. CLI sync --source publisher: warns cleanly without GITHUB_TOKEN, publishes with GITHUB_TOKEN
            fake_blizz = {
                "status": "ok",
                "reason": "",
                "economies": {
                    "Normal-Horde": {
                        "snapshot_ts": now_ts,
                        "source": "blizzard",
                        "items": [
                            {
                                "item_id": 13468,
                                "min_buyout": 91000,
                                "market_value": 92000,
                                "qty": 4,
                                "num_auctions": 2,
                                "depth_tiers": [(91000, 4)],
                            }
                        ],
                        "lots": [(1, 13468, 91000, 4, "LONG")],
                    }
                },
            }
            out_pub_warn = io.StringIO()
            err_pub_warn = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_DATA_DIR": str(tmp_path)},
                    clear=True,
                ),
                mock.patch("sys.stdout", out_pub_warn),
                mock.patch("sys.stderr", err_pub_warn),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=fake_blizz),
                mock.patch("snapshot_builder.__main__.time.time", return_value=float(now_ts)),
            ):
                rc_warn = cli_main(
                    [
                        "sync",
                        "--source",
                        SYNC_MODE_PUBLISHER,
                        "--db",
                        str(tmp_path / "pub_sync.sqlite3"),
                        "--out-dir",
                        str(tmp_path / "out_pub"),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_warn, 0)
            self.assertIn("GITHUB_TOKEN not set", err_pub_warn.getvalue())

            out_pub_ok = io.StringIO()
            pub_calls: list[dict[str, object]] = []

            def fake_publish(**kwargs: object) -> dict[str, object]:
                pub_calls.append(kwargs)
                return {
                    "ok": True,
                    "repo": DEFAULT_GITHUB_REPO,
                    "tag": DEFAULT_GITHUB_TAG,
                    "uploaded": ["mm-hour-2026-11-27-11.csv.gz", MANIFEST_FILENAME],
                    "skipped_unchanged": [],
                    "deleted_remote": [],
                    "bytes_uploaded": 150000,
                    "total_bundle_bytes": 5000000,
                }

            secret_gh_tok = "ghp_SecretTokenMustNeverAppearInOutput123456"
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MERCHANTMASTER_DATA_DIR": str(tmp_path),
                        "GITHUB_TOKEN": secret_gh_tok,
                    },
                    clear=True,
                ),
                mock.patch("sys.stdout", out_pub_ok),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch("snapshot_builder.__main__.poll_blizzard", return_value=fake_blizz),
                mock.patch("snapshot_builder.__main__.publish_to_github", side_effect=fake_publish),
                mock.patch("snapshot_builder.__main__.time.time", return_value=float(now_ts + 3600)),
            ):
                rc_pub_ok = cli_main(
                    [
                        "sync",
                        "--source",
                        SYNC_MODE_PUBLISHER,
                        "--force",
                        "--db",
                        str(tmp_path / "pub_sync.sqlite3"),
                        "--out-dir",
                        str(tmp_path / "out_pub"),
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc_pub_ok, 0)
            self.assertEqual(len(pub_calls), 1)
            self.assertEqual(pub_calls[0]["token"], secret_gh_tok)
            self.assertIn("150 KB", out_pub_ok.getvalue())
            self.assertIn("5.00 MB", out_pub_ok.getvalue())
            self.assertNotIn(secret_gh_tok, out_pub_ok.getvalue())
            self.assertNotIn(secret_gh_tok, log_file.read_text(encoding="utf-8"))

            # 5. install-task --dry-run explicitly prints OS background scheduler name
            for plat, backend, expected_label in (
                ("win32", None, "Windows Task Scheduler"),
                ("linux", "systemd", "Linux systemd user timer"),
                ("darwin", None, "macOS launchd agent"),
            ):
                buf = io.StringIO()
                patches = [
                    mock.patch("snapshot_builder.scheduler.sys.platform", plat),
                    mock.patch("sys.stdout", buf),
                ]
                if backend is not None:
                    patches.append(
                        mock.patch(
                            "snapshot_builder.scheduler._detect_linux_backend",
                            return_value=backend,
                        )
                    )
                with patches[0], patches[1]:
                    if len(patches) == 3:
                        with patches[2]:
                            rc_i = cli_main(["install-task", "--dry-run"])
                    else:
                        rc_i = cli_main(["install-task", "--dry-run"])
                self.assertEqual(rc_i, 0)
                self.assertIn(expected_label, buf.getvalue())


class TestSetupGuiV2(unittest.TestCase):
    def test_apply_gui_values_github_mode_no_blizzard_creds_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "runner_config.json"
            hmap_file = tmp_path / "house_map.json"

            with (
                mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_DATA_DIR": str(tmp_path)},
                    clear=True,
                ),
                mock.patch(
                    "snapshot_builder.setup_gui.has_blizzard_credentials",
                    return_value={"client_id": False, "client_secret": False, "configured": False},
                ),
            ):
                res = apply_gui_values(
                    {
                        "sync_mode": "GitHub Community Sync (V2 - No API Key)",
                        "github_repo": "JustBenji/MerchantMaster-SnapshotData",
                        "github_tag": "snapshots-live",
                        "interval_minutes": 15,
                        "retention_days": 30,
                    },
                    runner_config_path=cfg_file,
                    house_map_path=hmap_file,
                    apply_task=False,
                )
            self.assertTrue(res["ok"])
            self.assertFalse(res["creds"]["configured"])
            self.assertEqual(res["config"]["sync_mode"], SYNC_MODE_GITHUB)
            self.assertEqual(res["config"]["github_repo"], DEFAULT_GITHUB_REPO)
            self.assertEqual(res["config"]["github_tag"], DEFAULT_GITHUB_TAG)

            loaded = load_runner_config(cfg_file)
            self.assertEqual(loaded["sync_mode"], SYNC_MODE_GITHUB)
            self.assertEqual(loaded["github_repo"], DEFAULT_GITHUB_REPO)
            self.assertEqual(loaded["github_tag"], DEFAULT_GITHUB_TAG)

            state = build_gui_state(
                runner_config_path=cfg_file,
                house_map_path=hmap_file,
                skip_task_status=True,
            )
            self.assertEqual(state["sync_mode"], SYNC_MODE_GITHUB)
            self.assertEqual(state["github_repo"], DEFAULT_GITHUB_REPO)
            self.assertEqual(state["github_tag"], DEFAULT_GITHUB_TAG)

            # Label resolution and invalid rejection
            self.assertEqual(resolve_sync_mode("Direct Battle.net API"), SYNC_MODE_BLIZZARD)
            self.assertEqual(
                resolve_sync_mode("Publisher (Blizzard + GitHub Release)"),
                SYNC_MODE_PUBLISHER,
            )
            with self.assertRaises(ValueError):
                resolve_sync_mode("invalid-mode")

    def test_schedule_section_titles_and_post_sync_summary_decimal(self) -> None:
        self.assertEqual(
            _schedule_section_title("win32"),
            "3. Background Schedule (Windows Task Scheduler) & Storage Paths",
        )
        self.assertEqual(
            _schedule_section_title("linux"),
            "3. Background Schedule (Linux systemd user timer) & Storage Paths",
        )
        self.assertEqual(
            _schedule_section_title("darwin"),
            "3. Background Schedule (macOS launchd agent) & Storage Paths",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "summary.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            out_dir.mkdir()
            (out_dir / "SnapshotData.lua").write_bytes(b"-- lua\n" * 2000)

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    _utc_ts(2026, 11, 27, 10),
                    [
                        {
                            "item_id": 13468,
                            "min_buyout": 80000,
                            "market_value": 85000,
                            "qty": 5,
                            "num_auctions": 2,
                        },
                        {
                            "item_id": 14047,
                            "min_buyout": 500,
                            "market_value": 520,
                            "qty": 20,
                            "num_auctions": 4,
                        },
                    ],
                    tz=timezone.utc,
                )

            ok_line = format_post_sync_summary(0, db_path, out_dir)
            self.assertIn("[sync] OK (exit=0)", ok_line)
            self.assertIn("(2 rows)", ok_line)
            self.assertIn("SnapshotData.lua: 14.0 KB", ok_line)
            self.assertIn("type /reload in WoW", ok_line)
            self.assertNotIn("KiB", ok_line)
            self.assertNotIn("MiB", ok_line)

            fail_line = format_post_sync_summary(1, db_path, out_dir)
            self.assertIn("FAILED (exit=1)", fail_line)

    def test_super_light_304_skip_self_heal_and_publisher_noop(self) -> None:
        from snapshot_builder.github_sync import pull_from_github, publish_to_github

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub.sqlite3"
            con_db_path = tmp_path / "con.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            stage_dir = tmp_path / "stage"
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")

            t0 = _utc_ts(2026, 11, 27, 10, 0)
            with SnapshotDB(pub_db_path) as pub_db:
                pub_db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    _utc_ts(2026, 11, 27, 9, 15),
                    [{"item_id": 13468, "min_buyout": 82000, "market_value": 85000, "qty": 10, "num_auctions": 4}],
                    tz=timezone.utc,
                    include_depth=True,
                )
                lua_src = tmp_path / "fake_export.lua"
                lua_src.write_bytes(b"-- snap v1\n")

                fake_client = _FakeReleaseApiClient()
                p1 = publish_to_github(
                    db=pub_db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=lua_src,
                    now_ts=t0,
                    api_client=fake_client,
                )
                self.assertGreater(len(p1["uploaded"]), 0)

                # Even at a later now_ts + regenerated lua mtime, unchanged DB skips ALL uploads (preserves ETag)
                lua_src.write_bytes(b"-- snap v1 with newer timestamp\n")
                p2 = publish_to_github(
                    db=pub_db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=lua_src,
                    now_ts=t0 + 900,
                    api_client=fake_client,
                )
                self.assertEqual(p2["uploaded"], [])
                self.assertEqual(p2["bytes_uploaded"], 0)

            manifest_url = f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{DEFAULT_GITHUB_TAG}/{MANIFEST_FILENAME}"
            seen_if_none_match: list[Optional[str]] = []
            cond_mode = {"return_304": False}

            def mock_cond(url: str, etag=None, last_modified=None, timeout=60.0):
                if url == manifest_url:
                    seen_if_none_match.append(etag)
                    if cond_mode["return_304"] and etag == '"etag-v1"':
                        return None, last_modified, etag, True
                    return (stage_dir / MANIFEST_FILENAME).read_bytes(), "Fri, 27 Nov 2026 10:00:00 GMT", '"etag-v1"', False
                fname = url.rsplit("/", 1)[-1]
                return (stage_dir / fname).read_bytes(), None, None, False

            with mock.patch("snapshot_builder.github_sync._http_get_conditional", side_effect=mock_cond):
                with SnapshotDB(con_db_path) as con_db:
                    r1 = pull_from_github(
                        db=con_db,
                        repo=DEFAULT_GITHUB_REPO,
                        tag=DEFAULT_GITHUB_TAG,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                    )
                    self.assertFalse(r1["not_modified"])
                    self.assertFalse(r1["export_skipped"])
                    snap_file = out_dir / "SnapshotData.lua"
                    self.assertTrue(snap_file.is_file())
                    snap_file.write_bytes(snap_file.read_bytes())
                    old_mtime_ns = snap_file.stat().st_mtime_ns

                    # 2. HTTP 304 Not Modified returns immediately with zero disk write
                    cond_mode["return_304"] = True
                    r2 = pull_from_github(
                        db=con_db,
                        repo=DEFAULT_GITHUB_REPO,
                        tag=DEFAULT_GITHUB_TAG,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                    )
                    self.assertTrue(r2["not_modified"])
                    self.assertTrue(r2["export_skipped"])
                    self.assertEqual(r2["bytes_downloaded"], 0)
                    self.assertEqual(seen_if_none_match[-1], '"etag-v1"')
                    self.assertEqual(snap_file.stat().st_mtime_ns, old_mtime_ns)

                    # 3. Deleting SnapshotData.lua triggers self-heal even when conditional check returns 304
                    snap_file.unlink()
                    r3 = pull_from_github(
                        db=con_db,
                        repo=DEFAULT_GITHUB_REPO,
                        tag=DEFAULT_GITHUB_TAG,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                    )
                    self.assertFalse(r3["export_skipped"])
                    self.assertTrue(snap_file.is_file())

                    # 4. 200 OK with unchanged SHAs still skips rewriting SnapshotData.lua unless force=True
                    cond_mode["return_304"] = False
                    old_mtime_ns2 = snap_file.stat().st_mtime_ns
                    r4 = pull_from_github(
                        db=con_db,
                        repo=DEFAULT_GITHUB_REPO,
                        tag=DEFAULT_GITHUB_TAG,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                    )
                    self.assertTrue(r4["export_skipped"])
                    self.assertEqual(snap_file.stat().st_mtime_ns, old_mtime_ns2)

                    r5 = pull_from_github(
                        db=con_db,
                        repo=DEFAULT_GITHUB_REPO,
                        tag=DEFAULT_GITHUB_TAG,
                        out_dir=out_dir,
                        catalog_path=cat_file,
                        force=True,
                    )
                    self.assertFalse(r5["export_skipped"])

    def test_pull_prebuilt_lua_sanitizes_system_uses_304_and_resyncs_after_clear(self) -> None:
        from snapshot_builder.lua_exporter import clear_snapshot_lua_data, is_snapshot_lua_populated

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub.sqlite3"
            stage_dir = tmp_path / "stage"
            out_dir = tmp_path / "WoW" / "_forever_" / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
            state_path = tmp_path / "sync_data" / "sync_state.json"

            t0 = _utc_ts(2026, 11, 28, 1, 0)
            sample_lua = (
                "-- Auto-generated by MerchantMaster Snapshot Builder. Do not edit.\n"
                'select(2, ...).LoadSnapshots("SYSTEM", "_global", [[return {v=1,exportedAt=1795825850,'
                'exportBytes=999,exportCapBytes=8388608,truncated=false,retentionDays=30,'
                'dbPath="D:\\\\PrivateOwner\\\\snapshots.sqlite3",'
                'outDir="D:\\\\PrivateOwner\\\\AddOns",dbBytes=315000000,'
                'sourceMode="publisher",intervalMin=15,totalRuns=9,tables={{n="snapshots",r=100}}}]])\n'
                'select(2, ...).LoadSnapshots("META", "Normal-Horde", [[return {itemCount=100,heatmapCount=50}]])\n'
                'select(2, ...).LoadSnapshots("META", "PvP-Horde", [[return {itemCount=90,heatmapCount=0}]])\n'
                'select(2, ...).LoadSnapshots("HEAT24", "Normal-Horde", [[13468:1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24]])\n'
            ).encode("ascii")
            lua_src = tmp_path / "source_export.lua"
            lua_src.write_bytes(sample_lua + (b"-- pad\n" * 60))

            with SnapshotDB(pub_db_path) as pub_db:
                pub_db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t0,
                    [{"item_id": 13468, "min_buyout": 80000, "market_value": 85000, "qty": 5, "num_auctions": 2}],
                    tz=timezone.utc,
                )
                bundle = build_release_bundle(
                    db=pub_db,
                    stage_dir=stage_dir,
                    lua_path=lua_src,
                    now_ts=t0,
                )
                self.assertIn(LATEST_LUA_FILENAME, bundle["files"])

            # Public uploaded SnapshotData.lua.gz must NOT leak owner's local paths
            import gzip

            staged_lua_bytes = gzip.decompress((stage_dir / LATEST_LUA_FILENAME).read_bytes())
            self.assertNotIn(b"PrivateOwner", staged_lua_bytes)
            self.assertIn(b'dbPath=""', staged_lua_bytes)
            self.assertIn(b'sourceMode="github"', staged_lua_bytes)

            manifest_url = f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{DEFAULT_GITHUB_TAG}/{MANIFEST_FILENAME}"
            cond_mode = {"return_304": False}

            def mock_cond(url: str, etag=None, last_modified=None, timeout=60.0):
                if url == manifest_url:
                    if cond_mode["return_304"] and etag == '"etag-prebuilt"':
                        return None, last_modified, etag, True
                    return (stage_dir / MANIFEST_FILENAME).read_bytes(), "Sat, 28 Nov 2026 01:00:00 GMT", '"etag-prebuilt"', False
                fname = url.rsplit("/", 1)[-1]
                return (stage_dir / fname).read_bytes(), None, None, False

            with mock.patch("snapshot_builder.github_sync._http_get_conditional", side_effect=mock_cond):
                r1 = pull_prebuilt_lua_from_github(
                    out_dir=out_dir,
                    state_path=state_path,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                )
                self.assertTrue(r1["ok"])
                self.assertFalse(r1["not_modified"])
                self.assertEqual(r1["realm_count"], 2)
                self.assertTrue((out_dir / "MerchantMaster_Snapshots.toc").is_file())
                self.assertNotIn("## Group: MerchantMaster", (out_dir / "MerchantMaster_Snapshots.toc").read_text(encoding="ascii"))
                snap_file = out_dir / "SnapshotData.lua"
                self.assertTrue(is_snapshot_lua_populated(snap_file))
                written_txt = snap_file.read_text(encoding="ascii")
                self.assertIn('HEAT24', written_txt)
                self.assertIn(f"exportBytes={snap_file.stat().st_size}", written_txt)
                self.assertNotIn("PrivateOwner", written_txt)

                # Second check hits 304 and skips disk write completely
                cond_mode["return_304"] = True
                old_mtime = snap_file.stat().st_mtime_ns
                r2 = pull_prebuilt_lua_from_github(
                    out_dir=out_dir,
                    state_path=state_path,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                )
                self.assertTrue(r2["not_modified"])
                self.assertTrue(r2["export_skipped"])
                self.assertEqual(r2["bytes_downloaded"], 0)
                self.assertEqual(snap_file.stat().st_mtime_ns, old_mtime)

                # Clear Database keeps add-on intact with CLEARED marker; Sync Now re-pulls even under 304
                clear_snapshot_lua_data(out_dir)
                self.assertFalse(is_snapshot_lua_populated(snap_file))
                self.assertTrue((out_dir / "MerchantMaster_Snapshots.toc").is_file())
                r3 = pull_prebuilt_lua_from_github(
                    out_dir=out_dir,
                    state_path=state_path,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                )
                self.assertFalse(r3["not_modified"])
                self.assertTrue(is_snapshot_lua_populated(snap_file))

    def test_publish_export_lua_deterministic_repairs_stale_remote_and_cli_ignores_out_dir(
        self,
    ) -> None:
        import gzip

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "pub.sqlite3"
            stage_dir = tmp_path / "stage"
            wow_out = tmp_path / "WoW" / "AddOns" / "MerchantMaster_Snapshots"
            wow_out.mkdir(parents=True)
            (wow_out / "SnapshotData.lua").write_text("-- STALE_ADDONS_FILE\n", encoding="ascii")
            cat_file = tmp_path / "Data_Recipes.lua"
            cat_file.write_text('\tI(13468, "Black Lotus", 0)\n', encoding="utf-8")

            t0 = _utc_ts(2026, 11, 28, 1, 0)
            t1 = _utc_ts(2026, 11, 28, 2, 0)
            t2 = _utc_ts(2026, 11, 28, 8, 20)

            with SnapshotDB(db_path) as db:
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t1,
                    [{"item_id": 13468, "min_buyout": 80000, "market_value": 85000, "qty": 5, "num_auctions": 2}],
                    tz=timezone.utc,
                    include_depth=True,
                )
                fake_client = _FakeReleaseApiClient()

                # 1. Direct DB Lua export produces clean SnapshotData.lua.gz with zero stray .lua/.toc files in stage_dir
                p1 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=None,
                    export_lua=True,
                    catalog_path=cat_file,
                    now_ts=t1 + 300,
                    api_client=fake_client,
                )
                self.assertIn(LATEST_LUA_FILENAME, p1["uploaded"])
                self.assertIn(MANIFEST_FILENAME, p1["uploaded"])
                self.assertFalse((stage_dir / "SnapshotData.lua").exists())
                self.assertFalse((stage_dir / "MerchantMaster_Snapshots.toc").exists())

                lua_gz_1 = gzip.decompress((stage_dir / LATEST_LUA_FILENAME).read_bytes()).decode("ascii")
                self.assertIn('dbPath=""', lua_gz_1)
                self.assertIn('outDir=""', lua_gz_1)
                self.assertIn('sourceMode="github"', lua_gz_1)
                self.assertIn(f"updatedAt={t1}", lua_gz_1)

                # 2. Repeat publish on unchanged DB at later now_ts uploads 0 B (preserves ETag)
                p2 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=None,
                    export_lua=True,
                    catalog_path=cat_file,
                    now_ts=t1 + 1200,
                    api_client=fake_client,
                )
                self.assertEqual(p2["uploaded"], [])
                self.assertEqual(p2["bytes_uploaded"], 0)

                # 3. Stale remote SnapshotData.lua.gz with matching CSV/meta assets auto-repairs
                stale_gz = gzip.compress(b"-- STALE_REMOTE_LUA\n", compresslevel=6, mtime=0)
                stale_sha = "0" * 64
                remote_manifest = json.loads(fake_client.asset_bytes[MANIFEST_FILENAME].decode("utf-8"))
                remote_manifest["latest_lua"] = {
                    "filename": LATEST_LUA_FILENAME,
                    "sha256": stale_sha,
                    "bytes": len(stale_gz),
                    "raw_bytes": 19,
                }
                fake_client.asset_bytes[LATEST_LUA_FILENAME] = stale_gz
                fake_client.assets[LATEST_LUA_FILENAME]["size"] = len(stale_gz)
                manifest_bytes = json.dumps(remote_manifest).encode("utf-8")
                fake_client.asset_bytes[MANIFEST_FILENAME] = manifest_bytes
                fake_client.assets[MANIFEST_FILENAME]["size"] = len(manifest_bytes)

                p3 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=None,
                    export_lua=True,
                    catalog_path=cat_file,
                    now_ts=t1 + 1800,
                    api_client=fake_client,
                )
                self.assertEqual(p3["uploaded"], [LATEST_LUA_FILENAME, MANIFEST_FILENAME])
                self.assertIn("mm-meta-latest.json.gz", p3["skipped_unchanged"])

                # 4. Ingesting newer snapshot uploads fresh updatedAt and never reads AddOns/SnapshotData.lua
                db.ingest_snapshot(
                    "Normal-Horde",
                    "blizzard",
                    t2,
                    [{"item_id": 13468, "min_buyout": 91000, "market_value": 92000, "qty": 9, "num_auctions": 3}],
                    tz=timezone.utc,
                    include_depth=True,
                )
                p4 = publish_to_github(
                    db=db,
                    repo=DEFAULT_GITHUB_REPO,
                    tag=DEFAULT_GITHUB_TAG,
                    stage_dir=stage_dir,
                    lua_path=None,
                    export_lua=True,
                    catalog_path=cat_file,
                    now_ts=t2 + 300,
                    api_client=fake_client,
                )
                self.assertIn(LATEST_LUA_FILENAME, p4["uploaded"])
                lua_gz_2 = gzip.decompress((stage_dir / LATEST_LUA_FILENAME).read_bytes()).decode("ascii")
                self.assertIn(f"updatedAt={t2}", lua_gz_2)
                self.assertNotIn("STALE_ADDONS_FILE", lua_gz_2)

            # 5. CLI publish-github passes export_lua=True and lua_path=None even when --out-dir has stale Lua
            pub_calls: list[dict[str, object]] = []

            def fake_cli_publish(**kwargs: object) -> dict[str, object]:
                pub_calls.append(kwargs)
                return {
                    "ok": True,
                    "repo": DEFAULT_GITHUB_REPO,
                    "tag": DEFAULT_GITHUB_TAG,
                    "uploaded": [LATEST_LUA_FILENAME, MANIFEST_FILENAME],
                    "skipped_unchanged": [],
                    "deleted_remote": [],
                    "bytes_uploaded": 1024,
                    "total_bundle_bytes": 2048,
                }

            log_file = tmp_path / "pub.log"
            with (
                mock.patch.dict(os.environ, {"MERCHANTMASTER_DATA_DIR": str(tmp_path)}, clear=True),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("snapshot_builder.__main__.DEFAULT_CATALOG_PATH", cat_file),
                mock.patch("snapshot_builder.__main__.publish_to_github", side_effect=fake_cli_publish),
            ):
                rc = cli_main(
                    [
                        "publish-github",
                        "--db",
                        str(db_path),
                        "--out-dir",
                        str(wow_out),
                        "--stage-dir",
                        str(stage_dir),
                        "--dry-run",
                        "--log-file",
                        str(log_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(len(pub_calls), 1)
            self.assertIsNone(pub_calls[0]["lua_path"])
            self.assertTrue(pub_calls[0]["export_lua"])
            self.assertEqual(t0 + 3600, t1)

    def test_meta_v2_item_velocity_10col_item_first_seen_and_replica_rebuild_guard(
        self,
    ) -> None:
        import gzip

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pub_db_path = tmp_path / "pub_v2.sqlite3"
            con_db_path = tmp_path / "con_v2.sqlite3"
            stage_dir = tmp_path / "stage_v2"
            t_start = _utc_ts(2026, 11, 20, 0, 0)
            t_now = t_start + 72 * 3600

            with SnapshotDB(pub_db_path) as pub_db:
                # Seed 72 hourly polls so item 13468 is mature and 274274 is a newly launched commodity (15h old)
                for h in range(73):
                    ts = t_start + h * 3600
                    rows = [
                        {
                            "item_id": 13468,
                            "min_buyout": 80000,
                            "market_value": 82000,
                            "qty": 20,
                            "num_auctions": 4,
                            "is_commodity": 1,
                        }
                    ]
                    if h >= 57:
                        rows.append(
                            {
                                "item_id": 274274,
                                "min_buyout": 28000,
                                "market_value": 28500,
                                "qty": 40,
                                "num_auctions": 6,
                                "is_commodity": 1,
                            }
                        )
                    pub_db.ingest_snapshot("Normal-Horde", "blizzard", ts, rows, tz=timezone.utc)
                    lots = [(1000 + h, 13468, 80000, 10, "LONG", 1)]
                    if h >= 57:
                        lots.append((2000 + h, 274274, 28000, 10, "LONG", 1))
                    pub_db.record_blizzard_lots("Normal-Horde", ts, lots)

                pub_v_lotus = pub_db.get_item_velocity("Normal-Horde", 13468)
                pub_v_flask = pub_db.get_item_velocity("Normal-Horde", 274274)
                self.assertIsNotNone(pub_v_lotus)
                self.assertIsNotNone(pub_v_flask)
                self.assertEqual(pub_v_flask["obs_hours"], 15)
                self.assertEqual(pub_v_flask["denom_hours_x10"], 240)
                self.assertEqual(pub_v_flask["flags"] & 3, 3)

                build_release_bundle(
                    db=pub_db, stage_dir=stage_dir, now_ts=t_now, retention_days=30
                )

            meta_payload = json.loads(
                gzip.decompress((stage_dir / META_LATEST_FILENAME).read_bytes()).decode(
                    "utf-8"
                )
            )
            self.assertEqual(meta_payload["schema_version"], 2)
            self.assertIn("item_first_seen", meta_payload)
            vel_by_id = {int(r[1]): r for r in meta_payload["item_velocity"]}
            self.assertEqual(len(vel_by_id[274274]), 10)
            self.assertEqual(vel_by_id[274274][8], 240)

            with SnapshotDB(con_db_path) as con_db:
                res = pull_from_github(
                    db=con_db, local_dir=stage_dir, out_dir=None, retention_days=30
                )
                self.assertTrue(res["ok"])

                con_v_flask = con_db.get_item_velocity("Normal-Horde", 274274)
                self.assertIsNotNone(con_v_flask)
                self.assertEqual(con_v_flask["est_daily_x1000"], pub_v_flask["est_daily_x1000"])
                self.assertEqual(con_v_flask["est_24h_x1000"], pub_v_flask["est_24h_x1000"])
                self.assertEqual(con_v_flask["denom_hours_x10"], 240)
                self.assertEqual(con_v_flask["flags"], pub_v_flask["flags"])
                self.assertAlmostEqual(con_v_flask["denom_hours"], 24.0)

                fs_row = con_db.conn.execute(
                    "SELECT first_ts FROM item_first_seen WHERE economy_key = 'Normal-Horde' AND item_id = 274274"
                ).fetchone()
                self.assertIsNotNone(fs_row)
                self.assertEqual(int(fs_row[0]), t_start + 57 * 3600)

                # Meta-synced replica has 0 local velocity_obs and 0 prev_blizzard_lots:
                # rebuild_velocity() MUST preserve item_velocity instead of wiping it!
                rebuilt = con_db.rebuild_velocity("Normal-Horde", now_ts=t_now)
                self.assertEqual(rebuilt["velocity_items"], 2)
                self.assertIsNotNone(con_db.get_item_velocity("Normal-Horde", 274274))
                self.assertIsNotNone(con_db.get_item_velocity("Normal-Horde", 13468))

                # Also test dict entries + legacy 7-element list fallback in ingest_latest_meta_payload
                con_db.ingest_latest_meta_payload(
                    {
                        "schema_version": 2,
                        "economies": ["PvP-Horde"],
                        "item_velocity": [
                            ["PvP-Horde", 1001, 12000, 48, 2, 24, t_now],  # legacy 7-element list
                            {
                                "economy_key": "PvP-Horde",
                                "item_id": 1002,
                                "est_daily_x1000": 48000,
                                "obs_hours": 15,
                                "confidence": 1,
                                "raw_7d": 30,
                                "updated_at": t_now,
                                "est_24h_x1000": 48000,
                                "denom_hours_x10": 210,
                                "flags": 7,
                            },
                        ],
                        "item_first_seen": [
                            {"economy_key": "PvP-Horde", "item_id": 1002, "first_ts": t_now - 15 * 3600},
                            ["PvP-Horde", 1001, t_start],
                        ],
                    }
                )
                v1001 = con_db.get_item_velocity("PvP-Horde", 1001)
                v1002 = con_db.get_item_velocity("PvP-Horde", 1002)
                self.assertEqual((v1001["est_24h_x1000"], v1001["denom_hours_x10"], v1001["flags"]), (0, 0, 0))
                self.assertEqual((v1002["est_24h_x1000"], v1002["denom_hours_x10"], v1002["flags"]), (48000, 210, 7))
                fs_1002 = con_db.conn.execute(
                    "SELECT first_ts FROM item_first_seen WHERE economy_key = 'PvP-Horde' AND item_id = 1002"
                ).fetchone()
                self.assertEqual(int(fs_1002[0]), t_now - 15 * 3600)


class TestGitHubSyncResilienceAndErrors(unittest.TestCase):
    def test_ssl_context_and_transient_retry(self) -> None:
        import ssl
        import urllib.error
        from snapshot_builder import github_sync

        ctx = github_sync._get_ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)

        attempts = {"n": 0}

        class _FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body
                self.headers = {"ETag": '"abc"', "Last-Modified": "Tue, 08 Dec 2026 16:30:50 GMT"}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def fake_urlopen(req: object, timeout: float = 0.0, context: object = None) -> _FakeResp:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.URLError("temporary reset")
            return _FakeResp(b'{"ok":true}')

        with (
            mock.patch.object(github_sync.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(github_sync.time, "sleep", return_value=None),
        ):
            body, lm, etag, not_mod = github_sync._http_get_conditional("https://example.invalid/manifest.json")

        self.assertEqual(attempts["n"], 2)
        self.assertEqual(body, b'{"ok":true}')
        self.assertEqual(etag, '"abc"')
        self.assertFalse(not_mod)

    def test_friendly_error_message_classification(self) -> None:
        from snapshot_builder.desktop_app import _friendly_error_message

        ssl_msg = _friendly_error_message(RuntimeError("<urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed>"))
        self.assertIn("SSL certificate error", ssl_msg)
        to_msg = _friendly_error_message(RuntimeError("<urlopen error timed out>"))
        self.assertIn("timed out", to_msg)
        http_msg = _friendly_error_message(RuntimeError("HTTP Error 503: Service Unavailable"))
        self.assertIn("HTTP 503", http_msg)
        net_msg = _friendly_error_message(RuntimeError("<urlopen error [Errno 11001] getaddrinfo failed>"))
        self.assertIn("Could not reach GitHub", net_msg)


if __name__ == "__main__":
    unittest.main()
