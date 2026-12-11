"""Unit tests for raw hourly Blizzard snapshot archiving and rclone spool upload."""

from __future__ import annotations

from datetime import datetime, timezone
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

from snapshot_builder.blizzard_poller import poll_blizzard
from snapshot_builder.raw_archive import (
    build_raw_snapshot_relpath,
    prune_raw_archive_spool,
    sanitize_economy_filename,
    upload_raw_spool_rclone,
    write_raw_snapshot_archive,
)


def _utc_ts(year: int, month: int, day: int, hour: int, minute: int = 15) -> int:
    return int(datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc).timestamp())


class TestRawArchive(unittest.TestCase):
    def test_sanitize_and_utc_relpath(self) -> None:
        self.assertEqual(sanitize_economy_filename("Normal-Horde"), "Normal-Horde")
        self.assertEqual(sanitize_economy_filename("RP/PvP Alliance"), "RP_PvP_Alliance")
        self.assertEqual(sanitize_economy_filename(""), "unknown")

        ts = _utc_ts(2026, 12, 11, 22, 38)
        rel = build_raw_snapshot_relpath(ts, "Normal-Horde")
        self.assertEqual(
            rel.as_posix(),
            "2026/12/11/2026-12-11_2200_UTC_Normal-Horde.json",
        )

    def test_write_raw_snapshot_archive_preserves_extra_fields(self) -> None:
        ts = _utc_ts(2026, 12, 11, 5, 10)
        nc_payload = {
            "_links": {"self": {"href": "https://example.invalid/nc"}},
            "auctions": [
                {
                    "id": 1001,
                    "item": {"id": 19019, "modifiers": [{"type": 9, "value": 60}]},
                    "bid": 500000,
                    "buyout": 1200000,
                    "quantity": 1,
                    "time_left": "LONG",
                }
            ],
        }
        c_payload = {
            "auctions": [
                {
                    "id": 2002,
                    "item": {"id": 13468},
                    "unit_price": 45000,
                    "quantity": 5,
                    "time_left": "VERY_LONG",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = write_raw_snapshot_archive(
                tmpdir,
                economy_key="Normal-Horde",
                region="eu",
                namespace="dynamic-forever-eu",
                ruleset_id=2,
                house_id=114,
                snapshot_ts=ts,
                non_comm_payload=nc_payload,
                comm_payload=c_payload,
                non_comm_last_modified="Fri, 11 Dec 2026 05:10:00 GMT",
                comm_last_modified="Fri, 11 Dec 2026 05:10:00 GMT",
            )
            self.assertTrue(out_path.is_file())
            self.assertEqual(
                out_path.relative_to(tmpdir).as_posix(),
                "2026/12/11/2026-12-11_0500_UTC_Normal-Horde.json",
            )
            doc = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["schema_version"], 1)
            self.assertEqual(doc["economy_key"], "Normal-Horde")
            self.assertEqual(doc["snapshot_ts"], ts)
            self.assertEqual(doc["snapshot_utc"], "2026-12-11T05:10:00Z")
            self.assertEqual(doc["non_comm_count"], 1)
            self.assertEqual(doc["comm_count"], 1)
            self.assertEqual(doc["auctions"], nc_payload)
            self.assertEqual(doc["commodities"], c_payload)

    def test_poll_blizzard_raw_archive_modes(self) -> None:
        nc_json = json.dumps(
            {
                "auctions": [
                    {
                        "id": 10,
                        "item": {"id": 2589},
                        "buyout": 200,
                        "bid": 150,
                        "quantity": 2,
                        "time_left": "LONG",
                    }
                ]
            }
        ).encode("utf-8")
        c_json = json.dumps(
            {
                "auctions": [
                    {
                        "id": 20,
                        "item": {"id": 13468},
                        "unit_price": 50000,
                        "quantity": 3,
                        "time_left": "MEDIUM",
                    }
                ]
            }
        ).encode("utf-8")

        def make_transport(status_code: int = 200):
            def _transport(method, url, headers, body, timeout):
                if method == "POST":
                    return 200, {}, json.dumps({"access_token": "tok", "expires_in": 3600}).encode("utf-8")
                if status_code == 304:
                    return 304, {"last-modified": "Fri, 11 Dec 2026 22:38:11 GMT"}, b""
                if url.endswith("/commodities") or "/commodities?" in url:
                    return 200, {"last-modified": "Fri, 11 Dec 2026 22:38:11 GMT"}, c_json
                return 200, {"last-modified": "Fri, 11 Dec 2026 22:38:11 GMT"}, nc_json

            return _transport

        env = {"BLIZZARD_CLIENT_ID": "cid", "BLIZZARD_CLIENT_SECRET": "csec"}
        with mock.patch.dict(os.environ, env, clear=False):
            with tempfile.TemporaryDirectory() as tmpdir:
                spool = Path(tmpdir) / "spool"

                # 1. raw_archive_dir=None writes nothing
                res_none = poll_blizzard(
                    db=None,
                    region="eu",
                    house_map={(2, 114): "Normal-Horde"},
                    transport=make_transport(200),
                    raw_archive_dir=None,
                )
                self.assertEqual(res_none["status"], "ok")
                self.assertFalse(spool.exists())
                self.assertNotIn("raw_archive_path", res_none["economies"]["Normal-Horde"])

                # 2. 304 Not Modified writes nothing even when raw_archive_dir is set
                res_304 = poll_blizzard(
                    db=None,
                    region="eu",
                    house_map={(2, 114): "Normal-Horde"},
                    transport=make_transport(304),
                    raw_archive_dir=spool,
                )
                self.assertEqual(res_304["status"], "not_modified")
                self.assertFalse(spool.exists())

                # 3. HTTP 200 + raw_archive_dir writes raw archive and strips payloads from return dict
                res_ok = poll_blizzard(
                    db=None,
                    region="eu",
                    house_map={(2, 114): "Normal-Horde"},
                    transport=make_transport(200),
                    raw_archive_dir=spool,
                )
                self.assertEqual(res_ok["status"], "ok")
                econ_entry = res_ok["economies"]["Normal-Horde"]
                self.assertNotIn("raw_non_comm_payload", econ_entry)
                self.assertNotIn("raw_comm_payload", econ_entry)
                saved = Path(econ_entry["raw_archive_path"])
                self.assertTrue(saved.is_file())
                self.assertEqual(
                    saved.relative_to(spool).as_posix(),
                    "2026/12/11/2026-12-11_2200_UTC_Normal-Horde.json",
                )

                # 4. Unwritable archive target (existing file as dir) must not break poll_blizzard
                blocker = Path(tmpdir) / "not_a_dir"
                blocker.write_text("x", encoding="utf-8")
                res_err = poll_blizzard(
                    db=None,
                    region="eu",
                    house_map={(2, 114): "Normal-Horde"},
                    transport=make_transport(200),
                    raw_archive_dir=blocker,
                )
                self.assertEqual(res_err["status"], "ok")
                self.assertIn("raw_archive_error", res_err["economies"]["Normal-Horde"])

    def test_prune_spool_enforces_file_and_byte_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            files = []
            for h in range(4):
                p = root / "2026" / "12" / "11" / f"2026-12-11_{h:02d}00_UTC_Normal-Horde.json"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"a" * 100)
                files.append(p)

            pruned = prune_raw_archive_spool(root, max_files=3, max_bytes=250)
            self.assertEqual(pruned, 2)
            self.assertFalse(files[0].exists())
            self.assertFalse(files[1].exists())
            self.assertTrue(files[2].is_file())
            self.assertTrue(files[3].is_file())

    def test_upload_raw_spool_rclone_paths_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            spool = Path(tmpdir)

            # Empty spool -> noop
            res_empty = upload_raw_spool_rclone(spool, "gdrive:Blizzard Snapshots")
            self.assertEqual(res_empty["status"], "noop")
            self.assertEqual(res_empty["uploaded"], 0)

            f1 = write_raw_snapshot_archive(
                spool,
                economy_key="Normal-Horde",
                region="eu",
                namespace="dynamic-forever-eu",
                ruleset_id=2,
                house_id=114,
                snapshot_ts=_utc_ts(2026, 12, 11, 1, 0),
                non_comm_payload={"auctions": []},
                comm_payload={"auctions": []},
            )
            f2 = write_raw_snapshot_archive(
                spool,
                economy_key="Normal-Horde",
                region="eu",
                namespace="dynamic-forever-eu",
                ruleset_id=2,
                house_id=114,
                snapshot_ts=_utc_ts(2026, 12, 11, 2, 0),
                non_comm_payload={"auctions": []},
                comm_payload={"auctions": []},
            )

            # Dry run does not invoke runner or delete files
            calls = []

            def fail_if_called(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            res_dry = upload_raw_spool_rclone(
                spool, "gdrive:Blizzard Snapshots", dry_run=True, runner=fail_if_called
            )
            self.assertEqual(res_dry["status"], "dry_run")
            self.assertEqual(res_dry["planned"], 2)
            self.assertEqual(len(calls), 0)
            self.assertTrue(f1.is_file())
            self.assertTrue(f2.is_file())

            # Partial failure on second file preserves second file and prunes to cap
            def fail_on_second(cmd, **kwargs):
                calls.append(cmd)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(
                    cmd, 1, "", "couldn't fetch token=secret_abc_123: auth failed"
                )

            res_part = upload_raw_spool_rclone(
                spool,
                "gdrive:Blizzard Snapshots",
                rclone_exe="rclone",
                runner=fail_on_second,
            )
            self.assertEqual(res_part["status"], "partial")
            self.assertEqual(res_part["uploaded"], 1)
            self.assertEqual(res_part["remaining"], 1)
            self.assertFalse(f1.exists())
            self.assertTrue(f2.is_file())
            self.assertNotIn("secret_abc_123", res_part["errors"][0])

            # Success uploads remaining file in chronological order and cleans empty dirs
            calls.clear()

            def succeed_all(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            res_ok = upload_raw_spool_rclone(
                spool,
                "gdrive:Blizzard Snapshots",
                rclone_exe="rclone",
                runner=succeed_all,
            )
            self.assertEqual(res_ok["status"], "ok")
            self.assertEqual(res_ok["uploaded"], 1)
            self.assertEqual(res_ok["remaining"], 0)
            self.assertEqual(calls[0][1], "copyto")
            self.assertEqual(
                calls[0][3],
                "gdrive:Blizzard Snapshots/2026/12/11/2026-12-11_0200_UTC_Normal-Horde.json",
            )
            self.assertFalse(f2.exists())
            self.assertFalse((spool / "2026").exists())

            # Missing rclone executable returns non-fatal error and enforces spool cap
            f3 = write_raw_snapshot_archive(
                spool,
                economy_key="Normal-Horde",
                region="eu",
                namespace="dynamic-forever-eu",
                ruleset_id=2,
                house_id=114,
                snapshot_ts=_utc_ts(2026, 12, 11, 3, 0),
                non_comm_payload={"auctions": []},
                comm_payload={"auctions": []},
            )
            with mock.patch("snapshot_builder.raw_archive.find_rclone_executable", return_value=None):
                res_missing = upload_raw_spool_rclone(
                    spool, "gdrive:Blizzard Snapshots", max_spool_files=1
                )
            self.assertEqual(res_missing["status"], "error")
            self.assertIn("not found", res_missing["errors"][0])
            self.assertTrue(f3.is_file())


if __name__ == "__main__":
    unittest.main()
