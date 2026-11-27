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
