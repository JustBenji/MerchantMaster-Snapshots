"""Tests for MerchantMasterSync desktop app controller, autostart, and UI assets."""

from __future__ import annotations

from pathlib import Path
import hashlib
import http.client
import io
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict
import unittest
from unittest import mock

from snapshot_builder.desktop_app import (
    APP_VERSION,
    SyncAppController,
    _BridgeApi,
    _desktop_ui_path,
    get_autostart_enabled,
    normalize_selected_addons_dir,
    resolve_self_recycle_target,
    set_autostart_enabled,
    shorten_wow_path,
)
from snapshot_builder.self_update import (
    APP_RELEASE_REPO,
    check_latest_release,
    download_update_asset,
    is_newer_version,
    parse_semver,
    resolve_self_update_target,
    schedule_self_update,
    select_release_asset,
)


class TestDesktopSyncApp(unittest.TestCase):
    def test_ui_asset_exists_and_is_self_contained(self) -> None:
        ui_path = _desktop_ui_path()
        self.assertTrue(ui_path.is_file())
        text = ui_path.read_text(encoding="utf-8")
        self.assertIn("MerchantMasterSync", text)
        self.assertIn("In Sync", text)
        self.assertIn("updateBanner", text)
        self.assertIn("updateActionBtn", text)
        self.assertIn("checkUpdatesBtn", text)
        self.assertIn("prefers-reduced-motion", text)
        self.assertNotIn("https://cdn.", text)
        self.assertNotIn("http://", text)

    def test_folder_normalization_and_shortening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wow_root = Path(tmp).resolve() / "World of Warcraft"
            forever = wow_root / "_forever_"
            iface = forever / "Interface"
            addons = iface / "AddOns"
            snap = addons / "MerchantMaster_Snapshots"
            snap.mkdir(parents=True)

            self.assertEqual(normalize_selected_addons_dir(wow_root), snap)
            self.assertEqual(normalize_selected_addons_dir(forever), snap)
            self.assertEqual(normalize_selected_addons_dir(iface), snap)
            self.assertEqual(normalize_selected_addons_dir(addons), snap)
            self.assertEqual(normalize_selected_addons_dir(snap), snap)
            self.assertIn("MerchantMaster_Snapshots", shorten_wow_path(snap))
            self.assertEqual(shorten_wow_path(None), "Not found automatically")

    def test_controller_setup_sync_and_autostart_toggles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "sync.sqlite3"
            cfg_path = tmp_path / "runner_config.json"
            wow_root = tmp_path / "World of Warcraft"
            forever = wow_root / "_forever_"
            addons = forever / "Interface" / "AddOns"
            addons.mkdir(parents=True)
            autostart_state = {"on": False}

            calls: list[bool] = []

            def fake_sync(db, repo, tag, out_dir, catalog_path=None, force=False, **_kw):
                calls.append(force)
                (Path(out_dir) / "SnapshotData.lua").write_bytes(b"-- test data\n" * 400)
                if len(calls) == 1:
                    return {
                        "ok": True,
                        "not_modified": False,
                        "bytes_downloaded": 12000,
                        "export_skipped": False,
                    }
                return {
                    "ok": True,
                    "not_modified": True,
                    "bytes_downloaded": 0,
                    "export_skipped": True,
                }

            with mock.patch(
                "snapshot_builder.desktop_app.detect_wow_addons_dir", return_value=None
            ):
                ctrl = SyncAppController(
                    db_path=db_path,
                    out_dir=None,
                    runner_config_path=cfg_path,
                    autostart_checker=lambda: autostart_state["on"],
                    autostart_setter=lambda v: autostart_state.__setitem__("on", v) or v,
                    sync_fn=fake_sync,
                )
            st0 = ctrl.get_state()
            self.assertEqual(st0["status"], "setup")
            self.assertEqual(st0["primary_action"], "choose_folder")

            st_folder = ctrl.set_wow_folder(wow_root)
            self.assertEqual(st_folder["primary_action"], "sync")

            st1 = ctrl.sync_once(force=False)
            self.assertEqual(st1["status"], "in_sync")
            self.assertEqual(st1["title"], "In Sync")
            self.assertEqual(calls, [False])
            self.assertNotIn("5200", st1["details_text"])

            # Ultra-light second sync reports 0 KB (up to date)
            st2 = ctrl.sync_once(force=False)
            self.assertEqual(st2["status"], "in_sync")
            self.assertIn("0 KB (up to date)", st2["details_text"])

            st_auto = ctrl.toggle_auto_sync()
            self.assertFalse(st_auto["auto_sync"])
            st_login = ctrl.toggle_autostart()
            self.assertTrue(st_login["autostart"])

    def test_posix_autostart_files_linux_and_macos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake_user"
            fake_home.mkdir()

            self.assertFalse(get_autostart_enabled(platform="linux", home=fake_home))
            set_autostart_enabled(True, platform="linux", home=fake_home)
            self.assertTrue(get_autostart_enabled(platform="linux", home=fake_home))
            desktop_file = fake_home / ".config" / "autostart" / "merchantmastersync.desktop"
            self.assertIn("--minimized", desktop_file.read_text(encoding="utf-8"))
            set_autostart_enabled(False, platform="linux", home=fake_home)
            self.assertFalse(get_autostart_enabled(platform="linux", home=fake_home))

            self.assertFalse(get_autostart_enabled(platform="darwin", home=fake_home))
            set_autostart_enabled(True, platform="darwin", home=fake_home)
            self.assertTrue(get_autostart_enabled(platform="darwin", home=fake_home))
            plist_file = (
                fake_home / "Library" / "LaunchAgents" / "com.merchantmaster.syncapp.plist"
            )
            self.assertIn("com.merchantmaster.syncapp", plist_file.read_text(encoding="utf-8"))
            set_autostart_enabled(False, platform="darwin", home=fake_home)
            self.assertFalse(get_autostart_enabled(platform="darwin", home=fake_home))

    def test_cleanup_database_wipes_sync_files_pauses_auto_and_resyncs_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "snapshots.sqlite3"
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            cfg_path = tmp_path / "runner_config.json"
            cfg_path.write_text('{"sync_mode":"github"}', encoding="utf-8")

            wow_root = tmp_path / "World of Warcraft"
            addons = wow_root / "_forever_" / "Interface" / "AddOns"
            mm_addon = addons / "MerchantMaster"
            mm_addon.mkdir(parents=True)
            (mm_addon / "MerchantMaster.toc").write_text("## Title: MerchantMaster\n", encoding="utf-8")

            from snapshot_builder.db import SnapshotDB

            sync_dir = addons / "MerchantMaster_Snapshots"
            sync_dir.mkdir(parents=True)
            (sync_dir / "SnapshotData.lua").write_bytes(b"-- stale data\n" * 200)
            with SnapshotDB(db_path):
                pass
            wal_path.write_bytes(b"wal" * 512)
            shm_path.write_bytes(b"shm" * 128)

            calls: list[bool] = []

            def fake_sync(db, repo, tag, out_dir, catalog_path=None, force=False, **_kw):
                calls.append(force)
                (Path(out_dir) / "SnapshotData.lua").write_bytes(b"-- fresh sync\n" * 300)
                return {
                    "ok": True,
                    "not_modified": False,
                    "bytes_downloaded": 48000,
                    "export_skipped": False,
                }

            ctrl = SyncAppController(
                db_path=db_path,
                out_dir=sync_dir,
                runner_config_path=cfg_path,
                autostart_checker=lambda: False,
                autostart_setter=lambda _v: True,
                sync_fn=fake_sync,
            )
            st_before = ctrl.get_state()
            self.assertTrue(st_before["has_local_data"])
            self.assertEqual(st_before["status"], "in_sync")

            st_clean = ctrl.cleanup_database()
            self.assertFalse(db_path.exists())
            self.assertFalse(wal_path.exists())
            self.assertFalse(shm_path.exists())
            self.assertTrue(sync_dir.is_dir())
            self.assertTrue((sync_dir / "MerchantMaster_Snapshots.toc").is_file())
            self.assertTrue((sync_dir / "MerchantMaster_Snapshots.lua").is_file())
            self.assertTrue((sync_dir / "SnapshotData.lua").is_file())
            self.assertIn(
                'LoadSnapshots("CLEARED"',
                (sync_dir / "SnapshotData.lua").read_text(encoding="ascii"),
            )
            self.assertNotIn(
                "## Group: MerchantMaster",
                (sync_dir / "MerchantMaster_Snapshots.toc").read_text(encoding="ascii"),
            )
            self.assertTrue(cfg_path.is_file())
            self.assertTrue((mm_addon / "MerchantMaster.toc").is_file())
            self.assertFalse(st_clean["has_local_data"])
            self.assertEqual(st_clean["title"], "Database Deleted")
            self.assertIn("add-on kept intact", st_clean["subtitle"])
            self.assertEqual(st_clean["status"], "setup")
            self.assertTrue(ctrl._cleaned_waiting)

            # Manual Sync Now recreates everything fresh and restores In Sync
            st_resync = ctrl.sync_once(force=False)
            self.assertEqual(calls, [False])
            self.assertFalse(ctrl._cleaned_waiting)
            self.assertTrue(st_resync["has_local_data"])
            self.assertEqual(st_resync["status"], "in_sync")
            self.assertEqual(st_resync["title"], "In Sync")
            self.assertTrue((sync_dir / "SnapshotData.lua").is_file())
            self.assertNotIn(
                'LoadSnapshots("CLEARED"',
                (sync_dir / "SnapshotData.lua").read_text(encoding="ascii"),
            )

    def test_controller_direct_sync_removes_legacy_db_and_reports_no_local_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "snapshots.sqlite3"
            wal_path = Path(f"{db_path}-wal")
            shm_path = Path(f"{db_path}-shm")
            db_path.write_bytes(b"legacy-sqlite-data" * 100)
            wal_path.write_bytes(b"wal" * 50)
            shm_path.write_bytes(b"shm" * 50)
            cfg_path = tmp_path / "runner_config.json"

            wow_root = tmp_path / "World of Warcraft"
            sync_dir = wow_root / "_forever_" / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
            sync_dir.mkdir(parents=True)

            def fake_prebuilt_sync(out_dir, state_path, repo, tag, force=False, interval_minutes=15):
                lua_body = (
                    b"-- header\n"
                    b'select(2, ...).LoadSnapshots("META", "Normal-Horde", [[return {itemCount=10}]])\n'
                    b'select(2, ...).LoadSnapshots("META", "Normal-Alliance", [[return {itemCount=8}]])\n'
                ) + (b"-- pad\n" * 60)
                (Path(out_dir) / "SnapshotData.lua").write_bytes(lua_body)
                Path(state_path).write_text('{"realm_count":2}', encoding="utf-8")
                return {
                    "ok": True,
                    "not_modified": False,
                    "bytes_downloaded": 4096,
                    "export_bytes": len(lua_body),
                    "export_skipped": False,
                    "realm_count": 2,
                }

            ctrl = SyncAppController(
                db_path=db_path,
                out_dir=sync_dir,
                runner_config_path=cfg_path,
                autostart_checker=lambda: False,
                autostart_setter=lambda _v: True,
                sync_fn=fake_prebuilt_sync,
            )
            st = ctrl.sync_once(force=False)
            self.assertFalse(db_path.exists())
            self.assertFalse(wal_path.exists())
            self.assertFalse(shm_path.exists())
            self.assertEqual(st["status"], "in_sync")
            self.assertIn("2 EU Realms", st["subtitle"])
            self.assertIn("No local DB", st["cleanup_sub"])

    def test_resolve_self_recycle_target_guards_and_macos_bundle(self) -> None:
        self.assertIsNone(
            resolve_self_recycle_target("C:/Downloads/MerchantMasterSync.exe", frozen=False, platform="win32")
        )
        self.assertIsNone(
            resolve_self_recycle_target("C:/Python/python.exe", frozen=True, platform="win32")
        )
        win_exe = resolve_self_recycle_target("C:/Downloads/MerchantMasterSync.exe", frozen=True, platform="win32")
        self.assertIsNotNone(win_exe)
        self.assertEqual(win_exe.name, "MerchantMasterSync.exe")

        mac_app = resolve_self_recycle_target(
            "/Applications/MerchantMasterSync.app/Contents/MacOS/MerchantMasterSync",
            frozen=True,
            platform="darwin",
        )
        self.assertIsNotNone(mac_app)
        self.assertEqual(mac_app.name, "MerchantMasterSync.app")

    def test_uninstall_disables_autostart_and_respects_remove_database_choice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "snapshots.sqlite3"
            cfg_path = tmp_path / "runner_config.json"
            cfg_path.write_text('{"sync_mode":"github"}', encoding="utf-8")

            wow_root = tmp_path / "World of Warcraft"
            addons = wow_root / "_forever_" / "Interface" / "AddOns"
            mm_addon = addons / "MerchantMaster"
            mm_addon.mkdir(parents=True)
            (mm_addon / "MerchantMaster.toc").write_text("## Title: MerchantMaster\n", encoding="utf-8")

            sync_dir = addons / "MerchantMaster_Snapshots"
            sync_dir.mkdir(parents=True)
            (sync_dir / "SnapshotData.lua").write_bytes(b"-- data\n" * 120)

            from snapshot_builder.db import SnapshotDB

            with SnapshotDB(db_path):
                pass

            autostart_state = {"on": True}
            recycle_calls: list[str] = []

            ctrl = SyncAppController(
                db_path=db_path,
                out_dir=sync_dir,
                runner_config_path=cfg_path,
                autostart_checker=lambda: autostart_state["on"],
                autostart_setter=lambda v: autostart_state.__setitem__("on", v) or v,
                sync_fn=lambda **_kw: {"ok": True},
            )

            # Option A: remove_database=False keeps Sync DB + WoW pack intact
            res_keep = ctrl.uninstall(
                remove_database=False,
                recycle_self_fn=lambda: recycle_calls.append("recycled") or True,
            )
            self.assertTrue(res_keep["ok"])
            self.assertFalse(autostart_state["on"])
            self.assertFalse(res_keep["database_removed"])
            self.assertTrue(res_keep["self_recycle_scheduled"])
            self.assertEqual(recycle_calls, ["recycled"])
            self.assertTrue(db_path.is_file())
            self.assertTrue(sync_dir.is_dir())

            # Option B: remove_database=True deletes Sync DB + WoW pack, keeps MerchantMaster & config
            autostart_state["on"] = True
            res_wipe = ctrl.uninstall(
                remove_database=True,
                recycle_self_fn=lambda: recycle_calls.append("recycled2") or True,
            )
            self.assertFalse(autostart_state["on"])
            self.assertTrue(res_wipe["database_removed"])
            self.assertFalse(db_path.exists())
            self.assertFalse(sync_dir.exists())
            self.assertTrue(cfg_path.is_file())
            self.assertTrue((mm_addon / "MerchantMaster.toc").is_file())

    def test_self_update_semver_and_asset_selection(self) -> None:
        self.assertEqual(parse_semver("v2.3.0"), (2, 3, 0))
        self.assertEqual(parse_semver("2.10.4"), (2, 10, 4))
        self.assertIsNone(parse_semver("snapshots-live"))
        self.assertTrue(is_newer_version("v2.3.1", "2.3.0"))
        self.assertTrue(is_newer_version("3.0.0", "2.9.9"))
        self.assertFalse(is_newer_version("v2.3.0", "2.3.0"))
        self.assertFalse(is_newer_version("2.2.2", "2.3.0"))

        sha = "a" * 64
        rel = {
            "tag_name": "v2.3.1",
            "html_url": f"https://github.com/{APP_RELEASE_REPO}/releases/tag/v2.3.1",
            "assets": [
                {
                    "name": "MerchantMasterSync-Windows.exe",
                    "browser_download_url": f"https://github.com/{APP_RELEASE_REPO}/releases/download/v2.3.1/MerchantMasterSync-Windows.exe",
                    "size": 22920379,
                    "digest": f"sha256:{sha}",
                },
                {
                    "name": "MerchantMasterSync-Linux",
                    "browser_download_url": "https://evil.example.com/MerchantMasterSync-Linux",
                    "size": 100,
                },
            ],
        }
        win_asset = select_release_asset(rel, platform="win32")
        self.assertIsNotNone(win_asset)
        assert win_asset is not None
        self.assertEqual(win_asset["sha256"], sha)
        self.assertEqual(win_asset["size"], 22920379)
        self.assertIsNone(select_release_asset(rel, platform="linux"))

        self.assertIsNone(resolve_self_update_target("C:/Temp/MerchantMasterSync.exe", frozen=False, platform="win32"))
        self.assertIsNone(resolve_self_update_target("C:/Python/python.exe", frozen=True, platform="win32"))
        resolved = resolve_self_update_target("C:/Sync/MerchantMasterSync-Windows.exe", frozen=True, platform="win32")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.name, "MerchantMasterSync-Windows.exe")
        mac_app = resolve_self_update_target(
            "/Applications/MerchantMasterSync.app/Contents/MacOS/MerchantMasterSync",
            frozen=True,
            platform="darwin",
        )
        self.assertIsNotNone(mac_app)
        self.assertEqual(mac_app.name, "MerchantMasterSync.app")

    def test_check_latest_release_and_download_verification(self) -> None:
        payload_bytes = b"MZ\x90\x00" + (b"\x00" * 512)
        payload_sha = hashlib.sha256(payload_bytes).hexdigest()
        release_json = {
            "tag_name": "v9.9.9",
            "html_url": f"https://github.com/{APP_RELEASE_REPO}/releases/tag/v9.9.9",
            "draft": False,
            "assets": [
                {
                    "name": "MerchantMasterSync-Windows.exe",
                    "browser_download_url": f"https://github.com/{APP_RELEASE_REPO}/releases/download/v9.9.9/MerchantMasterSync-Windows.exe",
                    "size": len(payload_bytes),
                    "digest": f"sha256:{payload_sha}",
                }
            ],
        }

        class _FakeResp(io.BytesIO):
            def __init__(self, data: bytes) -> None:
                super().__init__(data)
                self.headers = {"Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        import json

        res = check_latest_release(
            APP_VERSION,
            platform="win32",
            opener=lambda *_a, **_kw: _FakeResp(json.dumps(release_json).encode("utf-8")),
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["update_available"])
        self.assertEqual(res["latest_version"], "9.9.9")

        with tempfile.TemporaryDirectory() as tmp:
            dl_url = res["asset"]["url"]
            dest = Path(tmp) / "MerchantMasterSync-Windows.exe.update.tmp"
            progress: list[tuple[int, int]] = []
            out = download_update_asset(
                dl_url,
                dest,
                expected_sha256=payload_sha,
                expected_size=len(payload_bytes),
                platform="win32",
                on_progress=lambda d, t: progress.append((d, t)),
                opener=lambda *_a, **_kw: _FakeResp(payload_bytes),
            )
            self.assertEqual(out, dest)
            self.assertTrue(dest.is_file())
            self.assertTrue(any(d == len(payload_bytes) for d, _ in progress))

            # SHA-256 mismatch cleans temp file
            with self.assertRaises(RuntimeError):
                download_update_asset(
                    dl_url,
                    dest,
                    expected_sha256="0" * 64,
                    expected_size=len(payload_bytes),
                    platform="win32",
                    opener=lambda *_a, **_kw: _FakeResp(payload_bytes),
                )
            self.assertFalse(dest.exists())

            # Non-PE HTML error body cleans temp file
            html_bad = b"<!DOCTYPE html>not an exe"
            with self.assertRaises(RuntimeError):
                download_update_asset(
                    dl_url,
                    dest,
                    expected_sha256=hashlib.sha256(html_bad).hexdigest(),
                    expected_size=len(html_bad),
                    platform="win32",
                    opener=lambda *_a, **_kw: _FakeResp(html_bad),
                )
            self.assertFalse(dest.exists())

            # Reject foreign URLs
            with self.assertRaises(RuntimeError):
                download_update_asset("https://evil.example.com/app.exe", dest)

    def test_controller_update_check_and_install_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "snapshots.sqlite3"
            cfg_path = tmp_path / "runner_config.json"
            target_exe = tmp_path / "MerchantMasterSync-Windows.exe"
            target_exe.write_bytes(b"MZ_OLD")

            state_ref: Dict[str, Any] = {
                "resp": {
                    "ok": True,
                    "current_version": APP_VERSION,
                    "latest_version": APP_VERSION,
                    "update_available": False,
                    "release_url": f"https://github.com/{APP_RELEASE_REPO}/releases/latest",
                    "asset": None,
                    "error": "",
                }
            }
            scheduled: list[tuple[Path, Path]] = []
            quit_calls: list[str] = []
            opened_urls: list[str] = []

            def fake_download(url, dest_path, on_progress=None, **_kw):
                p = Path(dest_path)
                p.write_bytes(b"MZ_NEW")
                if on_progress:
                    on_progress(3, 6)
                    on_progress(6, 6)
                return p

            ctrl = SyncAppController(
                db_path=db_path,
                out_dir=tmp_path / "out",
                runner_config_path=cfg_path,
                autostart_checker=lambda: False,
                autostart_setter=lambda v: v,
                sync_fn=lambda **_kw: {"ok": True},
                update_check_fn=lambda **_kw: state_ref["resp"],
                update_download_fn=fake_download,
                update_target_fn=lambda: target_exe,
                update_schedule_fn=lambda t, s: scheduled.append((Path(t), Path(s))) or True,
                open_url_fn=lambda u: opened_urls.append(u) or True,
            )

            # Silent check when up-to-date keeps banner hidden
            st_bg = ctrl.check_for_updates(manual=False)
            self.assertEqual(st_bg["update_status"], "idle")
            self.assertEqual(st_bg["update_message"], "")

            # Manual check shows 'Up to date' and dismiss hides it
            st_man = ctrl.check_for_updates(manual=True)
            self.assertEqual(st_man["update_status"], "up_to_date")
            self.assertIn("Up to date", st_man["update_message"])
            st_dis = ctrl.dismiss_update_notice()
            self.assertEqual(st_dis["update_status"], "idle")

            # New version found -> self-install downloads, schedules swap, and quits
            state_ref["resp"] = {
                "ok": True,
                "current_version": APP_VERSION,
                "latest_version": "9.9.9",
                "update_available": True,
                "release_url": f"https://github.com/{APP_RELEASE_REPO}/releases/tag/v9.9.9",
                "asset": {
                    "name": "MerchantMasterSync-Windows.exe",
                    "url": f"https://github.com/{APP_RELEASE_REPO}/releases/download/v9.9.9/MerchantMasterSync-Windows.exe",
                    "size": 6,
                    "sha256": None,
                },
                "error": "",
            }
            st_avail = ctrl.check_for_updates(manual=False)
            self.assertTrue(st_avail["update_available"])
            self.assertTrue(st_avail["update_can_self_install"])
            self.assertEqual(st_avail["update_version"], "9.9.9")

            st_inst = ctrl.install_update(on_ready_to_quit=lambda: quit_calls.append("quit"))
            self.assertEqual(st_inst["update_status"], "installing")
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(scheduled[0][0], target_exe)
            self.assertEqual(quit_calls, ["quit"])

            # Unfrozen fallback opens release page in browser
            ctrl_src = SyncAppController(
                db_path=db_path,
                out_dir=tmp_path / "out",
                runner_config_path=cfg_path,
                autostart_checker=lambda: False,
                autostart_setter=lambda v: v,
                sync_fn=lambda **_kw: {"ok": True},
                update_check_fn=lambda **_kw: state_ref["resp"],
                update_target_fn=lambda: None,
                open_url_fn=lambda u: opened_urls.append(u) or True,
            )
            st_web = ctrl_src.install_update()
            self.assertEqual(len(opened_urls), 1)
            self.assertIn("releases/tag/v9.9.9", opened_urls[0])
            self.assertIn("browser", st_web["update_message"].lower())

            api = _BridgeApi(ctrl, lambda: None)
            self.assertIn("update_status", api.get_state())
            self.assertIn("update_status", api.dismiss_update_notice())

    @unittest.skipUnless(sys.platform == "win32", "Windows detached PowerShell E2E")
    def test_schedule_self_update_windows_replaces_and_relaunches_real_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "MerchantMasterSync-Test.cmd"
            staged = tmp_path / ".MerchantMasterSync-Test.cmd.update.tmp"
            sentinel = tmp_path / "relaunched.txt"

            target.write_bytes(b"@echo off\r\necho V1\r\n")
            staged_body = (
                f'@echo off\r\necho RELAUNCHED_V2> "{sentinel}"\r\n'
            ).encode("ascii")
            staged.write_bytes(staged_body)

            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                ok = schedule_self_update(
                    target,
                    staged,
                    pid=child.pid,
                    platform="win32",
                    relaunch=True,
                )
                self.assertTrue(ok)
            finally:
                child.terminate()
                child.wait(timeout=5)

            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if (
                    sentinel.is_file()
                    and not staged.exists()
                    and not Path(f"{target}.bak").exists()
                    and target.read_bytes() == staged_body
                ):
                    break
                time.sleep(0.2)

            self.assertEqual(target.read_bytes(), staged_body)
            self.assertFalse(staged.exists())
            self.assertFalse(Path(f"{target}.bak").exists())
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_text(encoding="ascii").strip(), "RELAUNCHED_V2")
