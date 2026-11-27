"""Cross-platform tests for Linux/macOS paths, credentials.env, schedulers, install_linux.py, and Lua osMode."""

from __future__ import annotations

import base64
import builtins
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import install_linux
import snapshot_builder
from snapshot_builder.__main__ import (
    _sanitize_log_message,
    default_log_path,
    main as cli_main,
)
from snapshot_builder.config import (
    ENV_CLIENT_ID,
    ENV_CLIENT_SECRET,
    _collect_wow_addons_candidates,
    _read_credentials_file,
    _write_credentials_file,
    default_compare_house_map_path,
    default_credentials_path,
    default_data_dir,
    default_db_path,
    default_house_map_path,
    default_runner_config_path,
    detect_wow_addons_dir,
    get_blizzard_credentials,
    has_blizzard_credentials,
    set_blizzard_credentials,
)
from snapshot_builder.lua_exporter import COMPANION_LUA_CONTENT, _read_sync_log_stats
from snapshot_builder.scheduler import (
    CRON_MARKER,
    LAUNCHD_LABEL,
    SYSTEMD_UNIT_NAME,
    build_cron_expression,
    build_cron_line,
    build_launchd_plist,
    build_systemd_units,
    install_task,
    remove_crontab_text,
    task_status,
    uninstall_task,
    upsert_crontab_text,
)
from snapshot_builder.setup_gui import (
    _credential_storage_label,
    launch_gui,
    open_folder_in_file_manager,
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


class TestCrossPlatformDataAndCredPaths(unittest.TestCase):
    def test_package_exports(self) -> None:
        self.assertIs(snapshot_builder.default_data_dir, default_data_dir)
        self.assertIs(snapshot_builder.default_credentials_path, default_credentials_path)
        self.assertEqual(snapshot_builder.ENV_CLIENT_ID, "BLIZZARD_CLIENT_ID")
        self.assertEqual(snapshot_builder.ENV_CLIENT_SECRET, "BLIZZARD_CLIENT_SECRET")

    def test_default_data_dir_all_platforms_and_legacy_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake_home"
            fake_home.mkdir()
            custom_data = Path(tmp) / "override_data"
            xdg_data = Path(tmp) / "custom_xdg_data"
            local_app = Path(tmp) / "LocalAppData"

            with mock.patch.object(Path, "home", return_value=fake_home):
                # MERCHANTMASTER_DATA_DIR override wins on every platform
                with mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_DATA_DIR": str(custom_data)},
                    clear=True,
                ):
                    for plat in ("win32", "darwin", "linux"):
                        self.assertEqual(default_data_dir(plat), custom_data)

                # Windows with and without LOCALAPPDATA
                with mock.patch.dict(
                    os.environ, {"LOCALAPPDATA": str(local_app)}, clear=True
                ):
                    self.assertEqual(
                        default_data_dir("win32"), local_app / "MerchantMaster"
                    )
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(
                        default_data_dir("win32"), fake_home / "MerchantMaster"
                    )

                # macOS Application Support
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(
                        default_data_dir("darwin"),
                        fake_home / "Library" / "Application Support" / "MerchantMaster",
                    )

                # Linux default XDG
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(
                        default_data_dir("linux"),
                        fake_home / ".local" / "share" / "MerchantMaster",
                    )

                # Linux with XDG_DATA_HOME set
                with mock.patch.dict(
                    os.environ, {"XDG_DATA_HOME": str(xdg_data)}, clear=True
                ):
                    self.assertEqual(
                        default_data_dir("linux"), xdg_data / "MerchantMaster"
                    )

                # Linux backward compat: ~/MerchantMaster with snapshots.sqlite3
                legacy_dir = fake_home / "MerchantMaster"
                legacy_dir.mkdir()
                legacy_db = legacy_dir / "snapshots.sqlite3"
                legacy_db.write_bytes(b"")
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(default_data_dir("linux"), legacy_dir)
                # Explicit XDG_DATA_HOME bypasses legacy fallback
                with mock.patch.dict(
                    os.environ, {"XDG_DATA_HOME": str(xdg_data)}, clear=True
                ):
                    self.assertEqual(
                        default_data_dir("linux"), xdg_data / "MerchantMaster"
                    )

                # Linux backward compat: ~/MerchantMaster with runner_config.json only
                legacy_db.unlink()
                (legacy_dir / "runner_config.json").write_text("{}", encoding="utf-8")
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(default_data_dir("linux"), legacy_dir)

                # Once XDG dir exists, XDG dir takes precedence over legacy
                xdg_default = fake_home / ".local" / "share" / "MerchantMaster"
                xdg_default.mkdir(parents=True)
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(default_data_dir("linux"), xdg_default)

    def test_derived_default_paths_and_log_stats_use_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "mm_data"
            data_dir.mkdir()
            (data_dir / "sync.log").write_text(
                "2026-11-26 10:00:00 [INFO] sync start source=blizzard\n"
                "2026-11-26 10:00:01 [INFO] [export] SnapshotData.lua (512 bytes)\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ, {"MERCHANTMASTER_DATA_DIR": str(data_dir)}, clear=True
            ):
                self.assertEqual(default_db_path(), data_dir / "snapshots.sqlite3")
                self.assertEqual(default_house_map_path(), data_dir / "house_map.json")
                self.assertEqual(
                    default_compare_house_map_path(), data_dir / "compare_houses.json"
                )
                self.assertEqual(
                    default_runner_config_path(), data_dir / "runner_config.json"
                )
                self.assertEqual(default_log_path(), data_dir / "sync.log")
                stats = _read_sync_log_stats(Path(":memory:"))
                self.assertEqual(stats["polls"], 1)
                self.assertEqual(stats["exports"], 1)

    def test_default_credentials_path_linux_macos_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "fake_home"
            fake_home.mkdir()
            xdg_cfg = Path(tmp) / "xdg_cfg"
            explicit_creds = Path(tmp) / "custom_creds.env"

            with mock.patch.object(Path, "home", return_value=fake_home):
                with mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_CREDENTIALS_FILE": str(explicit_creds)},
                    clear=True,
                ):
                    self.assertEqual(default_credentials_path("linux"), explicit_creds)
                    self.assertEqual(default_credentials_path("darwin"), explicit_creds)

                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(
                        default_credentials_path("darwin"),
                        fake_home
                        / "Library"
                        / "Application Support"
                        / "MerchantMaster"
                        / "credentials.env",
                    )
                    self.assertEqual(
                        default_credentials_path("linux"),
                        fake_home / ".config" / "merchantmaster" / "credentials.env",
                    )

                with mock.patch.dict(
                    os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}, clear=True
                ):
                    self.assertEqual(
                        default_credentials_path("linux"),
                        xdg_cfg / "merchantmaster" / "credentials.env",
                    )


class TestCredentialsEnvPersistence(unittest.TestCase):
    def test_credentials_env_round_trip_partial_updates_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds_file = Path(tmp) / "sec_dir" / "credentials.env"
            open_modes: list[int] = []
            real_open = os.open

            def spy_open(path, flags, mode=0o777, *args, **kwargs):
                open_modes.append(mode)
                return real_open(path, flags, mode, *args, **kwargs)

            with (
                mock.patch.dict(
                    os.environ,
                    {"MERCHANTMASTER_CREDENTIALS_FILE": str(creds_file)},
                    clear=True,
                ),
                mock.patch("snapshot_builder.config.os.open", side_effect=spy_open),
            ):
                ok = set_blizzard_credentials(
                    client_id="linux_cid_1",
                    client_secret="linux_sec_1",
                    platform="linux",
                )
                self.assertTrue(ok)
                self.assertTrue(creds_file.is_file())
                self.assertIn(0o600, open_modes)

                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(creds_file.stat().st_mode), 0o600)
                    self.assertEqual(
                        stat.S_IMODE(creds_file.parent.stat().st_mode), 0o700
                    )

                # Clear os.environ and verify reading back from credentials.env
                os.environ.pop(ENV_CLIENT_ID, None)
                os.environ.pop(ENV_CLIENT_SECRET, None)
                self.assertEqual(
                    get_blizzard_credentials(platform="linux"),
                    ("linux_cid_1", "linux_sec_1"),
                )
                self.assertEqual(
                    has_blizzard_credentials(platform="linux"),
                    {"client_id": True, "client_secret": True, "configured": True},
                )

                # Partial update: updating only client_id keeps client_secret
                set_blizzard_credentials(client_id="linux_cid_2", platform="linux")
                os.environ.pop(ENV_CLIENT_ID, None)
                os.environ.pop(ENV_CLIENT_SECRET, None)
                self.assertEqual(
                    get_blizzard_credentials(platform="linux"),
                    ("linux_cid_2", "linux_sec_1"),
                )

                # Partial update: updating only client_secret keeps client_id
                set_blizzard_credentials(client_secret="linux_sec_2", platform="linux")
                os.environ.pop(ENV_CLIENT_ID, None)
                os.environ.pop(ENV_CLIENT_SECRET, None)
                self.assertEqual(
                    get_blizzard_credentials(platform="linux"),
                    ("linux_cid_2", "linux_sec_2"),
                )

                # os.environ overrides credentials.env on read
                os.environ[ENV_CLIENT_ID] = "env_override_cid"
                self.assertEqual(
                    get_blizzard_credentials(platform="linux"),
                    ("env_override_cid", "linux_sec_2"),
                )

    def test_read_credentials_file_ignores_comments_quotes_and_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds_file = Path(tmp) / "credentials.env"
            lines = [
                "# comment line",
                f'export {ENV_CLIENT_ID}="quoted_cid"',
                f"{ENV_CLIENT_SECRET}='quoted_sec'",
                "UNRELATED_KEY=ignored_val",
                "MALFORMED_LINE_WITHOUT_EQUALS",
            ]
            creds_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = _read_credentials_file(creds_file)
            self.assertEqual(
                parsed,
                {ENV_CLIENT_ID: "quoted_cid", ENV_CLIENT_SECRET: "quoted_sec"},
            )

    def test_credentials_env_zero_log_leaks_and_cli_configure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            creds_file = tmp_path / "credentials.env"
            cfg_file = tmp_path / "runner_config.json"
            hmap_file = tmp_path / "house_map.json"
            cid = "posix_secret_cid_abc123"
            csec = "posix_secret_val_xyz789"
            b64_pair = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")

            out_buf = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MERCHANTMASTER_CREDENTIALS_FILE": str(creds_file),
                        "MERCHANTMASTER_RUNNER_CONFIG": str(cfg_file),
                    },
                    clear=True,
                ),
                mock.patch("snapshot_builder.config.sys.platform", "linux"),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_main(
                    [
                        "configure",
                        "--region",
                        "eu",
                        "--house",
                        "Normal-Horde",
                        "--house-map-file",
                        str(hmap_file),
                        "--client-id",
                        cid,
                        "--client-secret",
                        csec,
                    ]
                )
                self.assertEqual(rc, 0)
                self.assertTrue(creds_file.is_file())

                # Scrubbing works even after clearing os.environ (reads credentials.env)
                os.environ.pop(ENV_CLIENT_ID, None)
                os.environ.pop(ENV_CLIENT_SECRET, None)
                scrubbed = _sanitize_log_message(
                    f"HTTP 500 cid={cid} csec={csec} basic={b64_pair}"
                )
                for secret in (cid, csec, b64_pair):
                    self.assertNotIn(secret, scrubbed)
                    self.assertNotIn(secret, out_buf.getvalue())
                    self.assertNotIn(secret, cfg_file.read_text(encoding="utf-8"))
                    self.assertNotIn(secret, hmap_file.read_text(encoding="utf-8"))


class TestLinuxAndMacWowDetection(unittest.TestCase):
    def _make_addons(self, path: Path, with_catalog: bool = False) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        if with_catalog:
            mm_dir = path / "MerchantMaster"
            mm_dir.mkdir(exist_ok=True)
            (mm_dir / "Data_Recipes.lua").write_text(
                '\tI(13468, "Black Lotus", 0)\n', encoding="utf-8"
            )
        return path

    def test_linux_detects_wine_lutris_heroic_bottles_and_steam_proton(self) -> None:
        layouts = [
            (
                "wine",
                Path(".wine")
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "lutris",
                Path("Games")
                / "battlenet"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "heroic",
                Path("Games")
                / "Heroic"
                / "Prefixes"
                / "default"
                / "Battle.net"
                / "pfx"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "bottles_native",
                Path(".local")
                / "share"
                / "bottles"
                / "bottles"
                / "WoW"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "bottles_flatpak",
                Path(".var")
                / "app"
                / "com.usebottles.bottles"
                / "data"
                / "bottles"
                / "bottles"
                / "BattleNet"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "steam_proton",
                Path(".local")
                / "share"
                / "Steam"
                / "steamapps"
                / "compatdata"
                / "234567890"
                / "pfx"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
            (
                "steam_flatpak",
                Path(".var")
                / "app"
                / "com.valvesoftware.Steam"
                / ".local"
                / "share"
                / "Steam"
                / "steamapps"
                / "compatdata"
                / "345678901"
                / "pfx"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
            ),
        ]

        for label, rel_addons in layouts:
            with self.subTest(layout=label):
                with tempfile.TemporaryDirectory() as tmp:
                    fake_home = Path(tmp) / "home"
                    expected = self._make_addons(fake_home / rel_addons, with_catalog=True)
                    with mock.patch.dict(os.environ, {}, clear=True):
                        detected = detect_wow_addons_dir(home=fake_home, platform="linux")
                    self.assertEqual(detected, expected)

    def test_linux_wineprefix_env_and_merchantmaster_preference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            empty_lutris = self._make_addons(
                fake_home
                / "Games"
                / "battlenet"
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
                with_catalog=False,
            )
            custom_pfx = Path(tmp) / "custom_wine_pfx"
            active_pfx_addons = self._make_addons(
                custom_pfx
                / "drive_c"
                / "Program Files (x86)"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
                with_catalog=True,
            )
            with mock.patch.dict(
                os.environ, {"WINEPREFIX": str(custom_pfx)}, clear=True
            ):
                detected = detect_wow_addons_dir(home=fake_home, platform="linux")
            self.assertEqual(detected, active_pfx_addons)
            self.assertTrue(empty_lutris.is_dir())

    def test_github_source_in_schedulers_and_install_linux(self) -> None:
        import importlib.util
        from snapshot_builder.scheduler import (
            build_cron_line,
            build_launchd_plist,
            build_systemd_units,
            build_task_xml,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "snapshots.sqlite3"
            out_dir = tmp_path / "MerchantMaster_Snapshots"
            log_file = tmp_path / "sync.log"
            py_exe = "/opt/mm/bin/python"

            win_xml = build_task_xml(
                python_exe=r"C:\Python\python.exe",
                out_dir=out_dir,
                db_path=db_path,
                interval_minutes=60,
                source="github",
                repo="JustBenji/MerchantMaster-SnapshotData",
                tag="snapshots-live",
            )
            self.assertIn("--source github", win_xml)
            self.assertIn("--repo JustBenji/MerchantMaster-SnapshotData", win_xml)
            self.assertIn("--tag snapshots-live", win_xml)

            service_txt, timer_txt = build_systemd_units(
                python_exe=py_exe,
                out_dir=out_dir,
                db_path=db_path,
                interval_minutes=60,
                source="github",
                repo="JustBenji/MerchantMaster-SnapshotData",
                tag="snapshots-live",
            )
            self.assertIn("--source", service_txt)
            self.assertIn("github", service_txt)
            self.assertIn("JustBenji/MerchantMaster-SnapshotData", service_txt)
            self.assertIn("OnUnitActiveSec=1h", timer_txt)

            cron_txt = build_cron_line(
                python_exe=py_exe,
                out_dir=out_dir,
                db_path=db_path,
                log_file=log_file,
                interval_minutes=60,
                source="github",
                repo="JustBenji/MerchantMaster-SnapshotData",
                tag="snapshots-live",
            )
            self.assertIn("--source github", cron_txt)
            self.assertIn("--repo JustBenji/MerchantMaster-SnapshotData", cron_txt)

            plist_txt = build_launchd_plist(
                python_exe=py_exe,
                out_dir=out_dir,
                db_path=db_path,
                log_file=log_file,
                interval_minutes=60,
                source="github",
                repo="JustBenji/MerchantMaster-SnapshotData",
                tag="snapshots-live",
            )
            self.assertIn("<string>--source</string>", plist_txt)
            self.assertIn("<string>github</string>", plist_txt)
            self.assertIn("<string>JustBenji/MerchantMaster-SnapshotData</string>", plist_txt)

        installer_path = Path(__file__).resolve().parents[2] / "install_linux.py"
        spec = importlib.util.spec_from_file_location("mm_install_linux", str(installer_path))
        self.assertIsNotNone(spec)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]

        parser = mod.build_parser()
        parsed_default = parser.parse_args([])
        self.assertEqual(parsed_default.sync_mode, "github")
        parsed_custom = parser.parse_args(
            ["--non-interactive", "--addons-dir", "/tmp/AddOns", "--no-sync"]
        )
        self.assertEqual(parsed_custom.addons_dir, "/tmp/AddOns")
        self.assertTrue(parsed_custom.no_sync)
        self.assertEqual(
            mod.choose_post_install_action(
                no_gui=True, non_interactive=False, has_display=False, has_tk=False, sync_mode="github", no_sync=True
            ),
            "none",
        )
        self.assertEqual(
            mod.choose_post_install_action(
                no_gui=True, non_interactive=False, has_display=False, has_tk=False, sync_mode="github", no_sync=False
            ),
            "github",
        )

    def test_macos_wow_addons_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "mac_home"
            user_apps_addons = self._make_addons(
                fake_home
                / "Applications"
                / "World of Warcraft"
                / "_forever_"
                / "Interface"
                / "AddOns",
                with_catalog=True,
            )
            cands = _collect_wow_addons_candidates(home=fake_home, platform="darwin")
            self.assertEqual(
                cands[0],
                Path("/Applications/World of Warcraft/_forever_/Interface/AddOns"),
            )
            self.assertIn(user_apps_addons, cands)
            detected = detect_wow_addons_dir(home=fake_home, platform="darwin")
            self.assertEqual(detected, user_apps_addons)


class TestCrossPlatformSchedulers(unittest.TestCase):
    def test_systemd_units_builder_and_lifecycle(self) -> None:
        svc, tmr = build_systemd_units(
            python_exe="/opt/mm/venv/bin/python",
            interval_minutes=15,
            db_path="/var/tmp/my db/snapshots.sqlite3",
            out_dir="/var/tmp/AddOns/MerchantMaster_Snapshots",
        )
        self.assertIn("Type=oneshot", svc)
        self.assertIn('"/var/tmp/my db/snapshots.sqlite3"', svc)
        self.assertIn("ExecStart=/opt/mm/venv/bin/python -m snapshot_builder sync", svc)
        self.assertIn("OnUnitActiveSec=15m", tmr)
        self.assertIn("Persistent=true", tmr)
        self.assertIn(f"Unit={SYSTEMD_UNIT_NAME}.service", tmr)

        _, tmr60 = build_systemd_units(python_exe="python3", interval_minutes=60)
        self.assertIn("OnUnitActiveSec=1h", tmr60)

        with tempfile.TemporaryDirectory() as tmp:
            xdg_cfg = Path(tmp) / "xdg_config"
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                    return subprocess.CompletedProcess(cmd, 0, "PATH=/usr/bin\n", "")
                if cmd[:3] == ["systemctl", "--user", "show"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        "LoadState=loaded\nActiveState=active\nUnitFileState=enabled\n"
                        "NextElapseUSecRealtime=Thu 2026-11-26 22:15:00 UTC\n",
                        "",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch.dict(
                    os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}, clear=True
                ),
                mock.patch(
                    "snapshot_builder.scheduler.shutil.which",
                    side_effect=lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
                ),
                mock.patch("snapshot_builder.scheduler.subprocess.run", side_effect=fake_run),
            ):
                dry = install_task(dry_run=True, interval_minutes=15, platform="linux")
                self.assertTrue(dry["ok"] and dry["dry_run"])
                self.assertEqual(dry["backend"], "systemd")
                self.assertIn("OnUnitActiveSec=15m", dry["timer"])

                live = install_task(dry_run=False, interval_minutes=15, platform="linux")
                self.assertTrue(live["ok"])
                self.assertEqual(live["backend"], "systemd")
                unit_dir = xdg_cfg / "systemd" / "user"
                self.assertTrue((unit_dir / f"{SYSTEMD_UNIT_NAME}.service").is_file())
                self.assertTrue((unit_dir / f"{SYSTEMD_UNIT_NAME}.timer").is_file())

                st = task_status(platform="linux")
                self.assertTrue(st["ok"] and st["installed"] and st["enabled"])
                self.assertEqual(st["backend"], "systemd")
                self.assertEqual(st["repeat_every"], "15m")
                self.assertIn("2026-11-26", st["next_run_time"])

                uninst = uninstall_task(dry_run=False, platform="linux")
                self.assertTrue(uninst["ok"])
                self.assertEqual(uninst["backend"], "systemd")
                self.assertFalse((unit_dir / f"{SYSTEMD_UNIT_NAME}.timer").exists())
                self.assertFalse((unit_dir / f"{SYSTEMD_UNIT_NAME}.service").exists())

    def test_cron_helpers_and_linux_fallback_when_systemd_unavailable(self) -> None:
        self.assertEqual(build_cron_expression(1), "* * * * *")
        self.assertEqual(build_cron_expression(15), "*/15 * * * *")
        self.assertEqual(build_cron_expression(60), "0 * * * *")
        self.assertEqual(build_cron_expression(120), "0 */2 * * *")
        for bad in (0, -1, 1440, True):
            with self.assertRaises(ValueError):
                build_cron_expression(bad)

        line = build_cron_line(python_exe="/opt/mm/bin/python", interval_minutes=15)
        self.assertTrue(line.startswith("*/15 * * * * "))
        self.assertIn(CRON_MARKER, line)

        existing = "0 3 * * * /usr/local/bin/backup.sh\n"
        updated = upsert_crontab_text(existing, line)
        self.assertIn("/usr/local/bin/backup.sh", updated)
        self.assertEqual(updated.count(CRON_MARKER), 1)

        # Upsert again replaces instead of duplicating
        line2 = build_cron_line(python_exe="/opt/mm/bin/python", interval_minutes=30)
        updated2 = upsert_crontab_text(updated, line2)
        self.assertEqual(updated2.count(CRON_MARKER), 1)
        self.assertIn("*/30 * * * *", updated2)

        cleaned, removed = remove_crontab_text(updated2)
        self.assertTrue(removed)
        self.assertIn("/usr/local/bin/backup.sh", cleaned)
        self.assertNotIn(CRON_MARKER, cleaned)
        _, removed_again = remove_crontab_text(cleaned)
        self.assertFalse(removed_again)

        # Full Linux cron fallback lifecycle when systemctl --user fails
        crontab_state = {"text": "0 3 * * * /usr/local/bin/backup.sh\n"}

        def fake_cron_run(cmd, input=None, **kwargs):
            if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                return subprocess.CompletedProcess(cmd, 1, "", "Failed to connect to bus")
            if cmd == ["crontab", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, crontab_state["text"], "")
            if cmd == ["crontab", "-"]:
                crontab_state["text"] = input or ""
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

        with (
            mock.patch(
                "snapshot_builder.scheduler.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}" if name in ("systemctl", "crontab") else None,
            ),
            mock.patch("snapshot_builder.scheduler.subprocess.run", side_effect=fake_cron_run),
        ):
            dry = install_task(dry_run=True, interval_minutes=15, platform="linux")
            self.assertTrue(dry["ok"] and dry["dry_run"])
            self.assertEqual(dry["backend"], "cron")
            self.assertIn(CRON_MARKER, dry["cron_line"])

            live = install_task(dry_run=False, interval_minutes=15, platform="linux")
            self.assertTrue(live["ok"])
            self.assertEqual(live["backend"], "cron")

            st = task_status(platform="linux")
            self.assertTrue(st["ok"] and st["installed"] and st["enabled"])
            self.assertEqual(st["backend"], "cron")
            self.assertEqual(st["repeat_every"], "*/15 * * * *")

            uninst = uninstall_task(dry_run=False, platform="linux")
            self.assertTrue(uninst["ok"])
            self.assertEqual(uninst["backend"], "cron")

            st_after = task_status(platform="linux")
            self.assertFalse(st_after["installed"])

    def test_linux_no_scheduler_returns_clean_error_dict(self) -> None:
        with mock.patch("snapshot_builder.scheduler.shutil.which", return_value=None):
            res_i = install_task(dry_run=True, interval_minutes=15, platform="linux")
            res_u = uninstall_task(dry_run=True, platform="linux")
            res_s = task_status(platform="linux")
        self.assertFalse(res_i["ok"])
        self.assertEqual(res_i["backend"], "none")
        self.assertIn("No supported Linux scheduler", res_i["stderr"])
        self.assertFalse(res_u["ok"])
        self.assertEqual(res_u["backend"], "none")
        self.assertFalse(res_s["installed"])
        self.assertEqual(res_s["backend"], "none")

    def test_launchd_plist_builder_and_macos_lifecycle(self) -> None:
        plist_xml = build_launchd_plist(
            python_exe="/usr/local/bin/python3",
            interval_minutes=15,
            db_path="/tmp/mm/snapshots.sqlite3",
            out_dir="/tmp/mm/MerchantMaster_Snapshots",
        )
        parsed = plistlib.loads(plist_xml.encode("utf-8"))
        self.assertEqual(parsed["Label"], LAUNCHD_LABEL)
        self.assertEqual(parsed["StartInterval"], 900)
        self.assertTrue(parsed["RunAtLoad"])
        self.assertEqual(
            parsed["ProgramArguments"][:4],
            ["/usr/local/bin/python3", "-m", "snapshot_builder", "sync"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "mac_home"
            fake_home.mkdir()

            def fake_launchctl(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, "ok", "")

            with (
                mock.patch.object(Path, "home", return_value=fake_home),
                mock.patch("snapshot_builder.scheduler.subprocess.run", side_effect=fake_launchctl),
            ):
                dry = install_task(dry_run=True, interval_minutes=15, platform="darwin")
                self.assertTrue(dry["ok"] and dry["dry_run"])
                self.assertEqual(dry["backend"], "launchd")
                self.assertIn(LAUNCHD_LABEL, dry["plist"])

                live = install_task(dry_run=False, interval_minutes=15, platform="darwin")
                self.assertTrue(live["ok"])
                plist_path = (
                    fake_home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
                )
                self.assertTrue(plist_path.is_file())

                st = task_status(platform="darwin")
                self.assertTrue(st["ok"] and st["installed"] and st["enabled"])
                self.assertEqual(st["backend"], "launchd")
                self.assertEqual(st["repeat_every"], "15m")

                uninst = uninstall_task(dry_run=False, platform="darwin")
                self.assertTrue(uninst["ok"])
                self.assertFalse(plist_path.exists())

    def test_cli_install_task_dry_run_prints_linux_and_macos_artifacts(self) -> None:
        # Systemd dry-run
        out_sys = io.StringIO()
        with (
            mock.patch("snapshot_builder.scheduler.sys.platform", "linux"),
            mock.patch("snapshot_builder.scheduler._detect_linux_backend", return_value="systemd"),
            mock.patch("sys.stdout", out_sys),
        ):
            rc = cli_main(["install-task", "--every-minutes", "15", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("OnUnitActiveSec=15m", out_sys.getvalue())
        self.assertIn("ExecStart=", out_sys.getvalue())

        # Cron dry-run
        out_cron = io.StringIO()
        with (
            mock.patch("snapshot_builder.scheduler.sys.platform", "linux"),
            mock.patch("snapshot_builder.scheduler._detect_linux_backend", return_value="cron"),
            mock.patch("sys.stdout", out_cron),
        ):
            rc = cli_main(["install-task", "--every-minutes", "15", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn(CRON_MARKER, out_cron.getvalue())

        # Launchd dry-run
        out_mac = io.StringIO()
        with (
            mock.patch("snapshot_builder.scheduler.sys.platform", "darwin"),
            mock.patch("sys.stdout", out_mac),
        ):
            rc = cli_main(["install-task", "--every-minutes", "15", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn(LAUNCHD_LABEL, out_mac.getvalue())


class TestSetupGuiCrossPlatform(unittest.TestCase):
    def test_credential_storage_labels_and_open_folder(self) -> None:
        self.assertIn("HKCU", _credential_storage_label("win32"))
        self.assertIn("Application Support", _credential_storage_label("darwin"))
        self.assertIn("credentials.env", _credential_storage_label("linux"))

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with mock.patch("snapshot_builder.setup_gui.subprocess.Popen") as popen_mock:
                self.assertTrue(open_folder_in_file_manager(folder, platform="darwin"))
                popen_mock.assert_called_with(["open", str(folder)])

                self.assertTrue(open_folder_in_file_manager(folder, platform="linux"))
                popen_mock.assert_called_with(["xdg-open", str(folder)])

            self.assertFalse(
                open_folder_in_file_manager(folder / "missing_dir", platform="linux")
            )

    def test_launch_gui_clean_fallback_without_tkinter(self) -> None:
        real_import = builtins.__import__

        def block_tkinter(name, *args, **kwargs):
            if name == "tkinter" or name.startswith("tkinter."):
                raise ImportError("No module named '_tkinter'")
            return real_import(name, *args, **kwargs)

        err_buf = io.StringIO()
        with (
            mock.patch("builtins.__import__", side_effect=block_tkinter),
            mock.patch("sys.stderr", err_buf),
        ):
            rc = launch_gui()
        self.assertEqual(rc, 1)
        self.assertIn("mm-snapshots configure --prompt-creds", err_buf.getvalue())


class TestInstallLinuxScript(unittest.TestCase):
    def test_defaults_launcher_and_post_install_decision_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            xdg_data = Path(tmp) / "xdg_data"
            bin_dir = fake_home / ".local" / "bin"
            venv_py = fake_home / ".local" / "share" / "MerchantMaster" / "venv" / "bin" / "python"

            self.assertEqual(
                install_linux.default_data_dir(env={}, home=fake_home),
                fake_home / ".local" / "share" / "MerchantMaster",
            )
            self.assertEqual(
                install_linux.default_data_dir(
                    env={"XDG_DATA_HOME": str(xdg_data)}, home=fake_home
                ),
                xdg_data / "MerchantMaster",
            )
            self.assertEqual(install_linux.default_bin_dir(home=fake_home), bin_dir)

            # Preserves legacy ~/MerchantMaster when XDG_DATA_HOME is unset and xdg_dir does not exist
            legacy_dir = fake_home / "MerchantMaster"
            legacy_dir.mkdir(parents=True)
            legacy_db = legacy_dir / "snapshots.sqlite3"
            legacy_db.write_bytes(b"")
            self.assertEqual(
                install_linux.default_data_dir(env={}, home=fake_home),
                legacy_dir,
            )
            # Explicit XDG_DATA_HOME still overrides legacy fallback
            self.assertEqual(
                install_linux.default_data_dir(
                    env={"XDG_DATA_HOME": str(xdg_data)}, home=fake_home
                ),
                xdg_data / "MerchantMaster",
            )
            # Works for runner_config.json marker too
            legacy_db.unlink()
            (legacy_dir / "runner_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                install_linux.default_data_dir(env={}, home=fake_home),
                legacy_dir,
            )
            # Once XDG dir exists, XDG dir takes precedence
            xdg_default = fake_home / ".local" / "share" / "MerchantMaster"
            xdg_default.mkdir(parents=True)
            self.assertEqual(
                install_linux.default_data_dir(env={}, home=fake_home),
                xdg_default,
            )

            launcher = install_linux.write_launcher(bin_dir, venv_py)
            self.assertTrue(launcher.is_file())
            txt = launcher.read_text(encoding="utf-8")
            self.assertTrue(txt.startswith("#!/usr/bin/env sh\n"))
            self.assertIn('-m snapshot_builder "$@"', txt)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(launcher.stat().st_mode), 0o755)

        self.assertEqual(
            install_linux.choose_post_install_action(False, False, True, True), "gui"
        )
        self.assertEqual(
            install_linux.choose_post_install_action(False, False, False, True), "cli"
        )
        self.assertEqual(
            install_linux.choose_post_install_action(False, False, True, False), "cli"
        )
        self.assertEqual(
            install_linux.choose_post_install_action(True, False, True, True), "cli"
        )
        self.assertEqual(
            install_linux.choose_post_install_action(False, True, True, True), "none"
        )

    def test_missing_venv_prints_distro_hints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            bin_dir = Path(tmp) / "bin"
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with (
                mock.patch(
                    "install_linux.venv.EnvBuilder.create",
                    side_effect=subprocess.CalledProcessError(1, ["ensurepip"]),
                ),
                mock.patch("sys.stderr", err_buf),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = install_linux.main(
                    [
                        "--data-dir",
                        str(data_dir),
                        "--bin-dir",
                        str(bin_dir),
                        "--no-gui",
                        "--non-interactive",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("python3-venv", err_buf.getvalue())
            self.assertIn("dnf install", err_buf.getvalue())
            self.assertIn("pacman -S", err_buf.getvalue())

    def test_install_linux_end_to_end_flow_in_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            bin_dir = tmp_path / "bin"
            fake_addons = tmp_path / "Games" / "battlenet" / "drive_c" / "World of Warcraft" / "_forever_" / "Interface" / "AddOns"
            fake_addons.mkdir(parents=True)

            recorded_cmds: list[list[str]] = []

            def fake_create_venv(self_builder, env_dir: str) -> None:
                py = install_linux.venv_python_path(Path(env_dir))
                py.parent.mkdir(parents=True, exist_ok=True)
                py.write_text("#!/usr/bin/env sh\n", encoding="utf-8")

            def fake_run(cmd, **kwargs):
                recorded_cmds.append(list(cmd))
                joined = " ".join(str(c) for c in cmd)
                if "detect_wow_addons_dir" in joined:
                    return subprocess.CompletedProcess(cmd, 0, f"{fake_addons}\n", "")
                return subprocess.CompletedProcess(cmd, 0, "usage: mm-snapshots\n", "")

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                mock.patch("install_linux.venv.EnvBuilder.create", new=fake_create_venv),
                mock.patch("install_linux.subprocess.run", side_effect=fake_run),
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = install_linux.main(
                    [
                        "--package-source",
                        _REPO_ROOT,
                        "--data-dir",
                        str(data_dir),
                        "--bin-dir",
                        str(bin_dir),
                        "--no-gui",
                        "--non-interactive",
                    ]
                )
            self.assertEqual(rc, 0, err_buf.getvalue())
            self.assertTrue((bin_dir / "mm-snapshots").is_file())
            self.assertIn(str(fake_addons), out_buf.getvalue())
            self.assertTrue(
                any("pip" in c and "--no-deps" in c for c in recorded_cmds)
            )
            self.assertTrue(any("--help" in c for c in recorded_cmds))


class TestCompanionLuaOsModes(unittest.TestCase):
    def test_companion_lua_byte_parity_and_os_modes_in_lua51(self) -> None:
        lua_file = Path(_REPO_ROOT) / "addon" / "MerchantMaster_Snapshots.lua"
        raw = lua_file.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(b < 128 for b in raw))
        self.assertEqual(raw, COMPANION_LUA_CONTENT.encode("ascii"))

        self.assertTrue(LUA_EXE.is_file(), f"lua5.1 missing at {LUA_EXE}")
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "verify_os_modes.lua"
            harness.write_text(
                r"""
local reg = nil
_G.MerchantMasterAPI = {
    RegisterSnapshotExtension = function(ext)
        reg = ext
    end
}
local ns = {}
assert(loadfile(arg[1]))("MerchantMaster_Snapshots", ns)
assert(type(reg) == "table", "extension not registered")
assert(reg.version == "1.1.0", "expected version 1.1.0, got " .. tostring(reg.version))
assert(reg.supportsOsMode == true, "expected supportsOsMode=true")

-- 1. Windows default (omitted osMode) preserves exact existing outputs
local win = reg.buildSetupCommands({ region = "eu", presetKey = "Normal-Horde", intervalMin = 15 })
assert(win.osMode == "windows", win.osMode)
assert(win.guiCmd == "python -m snapshot_builder setup-gui", win.guiCmd)
assert(string.find(win.configureCmd, "^python %-m snapshot_builder configure %-%-region eu ", 1) ~= nil, win.configureCmd)
assert(string.find(win.configureCmd, "--prompt-creds", 1, true) == nil, win.configureCmd)
assert(string.find(win.apiKeyCmd, "setx BLIZZARD_CLIENT_ID", 1, true) ~= nil, win.apiKeyCmd)
assert(win.discoverCmd == "python -m snapshot_builder discover --region eu", win.discoverCmd)

-- 2. Linux mode uses ~/.local/bin/mm-snapshots and --prompt-creds (no setx)
local lin = reg.buildSetupCommands({
    osMode = "linux",
    region = "us",
    presetKey = "PvP-Horde",
    intervalMin = 30,
    dbPath = "~/mm/snapshots.sqlite3",
    outDir = "~/Games/AddOns/MerchantMaster_Snapshots",
})
assert(lin.osMode == "linux", lin.osMode)
assert(lin.guiCmd == "~/.local/bin/mm-snapshots setup-gui", lin.guiCmd)
assert(string.find(lin.configureCmd, "^~/.local/bin/mm%-snapshots configure %-%-prompt%-creds %-%-region us ", 1) ~= nil, lin.configureCmd)
assert(string.find(lin.configureCmd, "1:113=PvP-Horde", 1, true) ~= nil, lin.configureCmd)
assert(string.find(lin.configureCmd, "--every-minutes 30", 1, true) ~= nil, lin.configureCmd)
assert(string.find(lin.apiKeyCmd, "~/.local/bin/mm-snapshots configure --prompt-creds", 1, true) ~= nil, lin.apiKeyCmd)
assert(string.find(lin.apiKeyCmd, "setx", 1, true) == nil, lin.apiKeyCmd)
assert(lin.discoverCmd == "~/.local/bin/mm-snapshots discover --region us", lin.discoverCmd)

-- 3. macOS mode uses python3 -m snapshot_builder and --prompt-creds (no setx)
local mac = reg.buildSetupCommands({
    osMode = "macos",
    region = "eu",
    presetKey = "Normal-Alliance",
    intervalMin = 15,
})
assert(mac.osMode == "macos", mac.osMode)
assert(mac.guiCmd == "python3 -m snapshot_builder setup-gui", mac.guiCmd)
assert(string.find(mac.configureCmd, "^python3 %-m snapshot_builder configure %-%-prompt%-creds %-%-region eu ", 1) ~= nil, mac.configureCmd)
assert(string.find(mac.configureCmd, "2:111=Normal-Alliance", 1, true) ~= nil, mac.configureCmd)
assert(string.find(mac.apiKeyCmd, "python3 -m snapshot_builder configure --prompt-creds", 1, true) ~= nil, mac.apiKeyCmd)
assert(string.find(mac.apiKeyCmd, "setx", 1, true) == nil, mac.apiKeyCmd)
assert(mac.discoverCmd == "python3 -m snapshot_builder discover --region eu", mac.discoverCmd)

print("LUA51_OS_MODES_OK")
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(LUA_EXE), str(harness), str(lua_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Lua 5.1 failed: stdout={proc.stdout!r} stderr={proc.stderr!r}",
            )
            self.assertIn("LUA51_OS_MODES_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
