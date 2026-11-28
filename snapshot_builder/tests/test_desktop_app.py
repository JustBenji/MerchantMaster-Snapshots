"""Tests for MerchantMasterSync desktop app controller, autostart, and UI assets."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from snapshot_builder.desktop_app import (
    SyncAppController,
    _desktop_ui_path,
    get_autostart_enabled,
    normalize_selected_addons_dir,
    resolve_self_recycle_target,
    set_autostart_enabled,
    shorten_wow_path,
)


class TestDesktopSyncApp(unittest.TestCase):
    def test_ui_asset_exists_and_is_self_contained(self) -> None:
        ui_path = _desktop_ui_path()
        self.assertTrue(ui_path.is_file())
        text = ui_path.read_text(encoding="utf-8")
        self.assertIn("MerchantMasterSync", text)
        self.assertIn("In Sync", text)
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
