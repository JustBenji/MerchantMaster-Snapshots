#!/usr/bin/env python3
"""Standalone Linux / Steam Deck installer for MerchantMaster Snapshots.

Uses Python 3.11+ standard library only. Creates an isolated virtual environment
under the user's data directory, installs MerchantMaster Snapshots via pip,
writes an executable ~/.local/bin/mm-snapshots launcher, detects WoW Forever
AddOns paths, and opens the Setup GUI (or falls back cleanly to terminal setup).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Mapping, Optional, Sequence
import venv

DEFAULT_PACKAGE_SOURCE = (
    "https://github.com/JustBenji/MerchantMaster-Snapshots/archive/refs/heads/main.zip"
)
MIN_PYTHON = (3, 11)

DISTRO_VENV_HINT = (
    "Your Linux Python installation is missing the built-in venv/pip module.\n"
    "Install it with your package manager, then re-run this installer:\n"
    "  Ubuntu / Debian / Mint / Pop!_OS:  sudo apt update && sudo apt install -y python3-venv python3-tk\n"
    "  Fedora / Nobara / Bazzite:         sudo dnf install -y python3-tkinter\n"
    "  Arch / Manjaro / SteamOS:          sudo pacman -S python tk"
)


def default_data_dir(
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Resolve default Linux data directory, preserving legacy ~/MerchantMaster if present."""
    environ = env if env is not None else os.environ
    override = str(environ.get("MERCHANTMASTER_DATA_DIR", "") or "").strip()
    if override:
        return Path(override).expanduser()
    xdg_data = str(environ.get("XDG_DATA_HOME", "") or "").strip()
    if xdg_data:
        return Path(xdg_data).expanduser() / "MerchantMaster"
    home_dir = Path(home) if home is not None else Path.home()
    xdg_dir = home_dir / ".local" / "share" / "MerchantMaster"
    if not xdg_dir.exists():
        legacy_dir = home_dir / "MerchantMaster"
        if (
            (legacy_dir / "snapshots.sqlite3").is_file()
            or (legacy_dir / "runner_config.json").is_file()
        ):
            return legacy_dir
    return xdg_dir


def default_bin_dir(home: Optional[Path] = None) -> Path:
    """Resolve default per-user launcher directory (~/.local/bin)."""
    home_dir = Path(home) if home is not None else Path.home()
    return home_dir / ".local" / "bin"


def venv_python_path(venv_dir: Path, platform: Optional[str] = None) -> Path:
    """Return the Python executable inside a virtual environment."""
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def build_launcher_script(venv_python: Path) -> str:
    """Build the POSIX shell wrapper script for ~/.local/bin/mm-snapshots."""
    quoted_py = shlex.quote(str(venv_python))
    return (
        "#!/usr/bin/env sh\n"
        f'exec {quoted_py} -m snapshot_builder "$@"\n'
    )


def write_launcher(bin_dir: Path, venv_python: Path) -> Path:
    """Write an executable (0755) mm-snapshots launcher script into bin_dir."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher_path = bin_dir / "mm-snapshots"
    script_text = build_launcher_script(venv_python)
    launcher_path.write_text(script_text, encoding="utf-8", newline="\n")
    if os.name != "nt":
        os.chmod(launcher_path, 0o755)
    return launcher_path


def has_gui_display(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when X11 or Wayland display environment variables are set."""
    environ = env if env is not None else os.environ
    return bool(
        str(environ.get("DISPLAY", "") or "").strip()
        or str(environ.get("WAYLAND_DISPLAY", "") or "").strip()
    )


def choose_post_install_action(
    no_gui: bool,
    non_interactive: bool,
    has_display: bool,
    has_tk: bool,
    sync_mode: str = "blizzard",
    no_sync: bool = False,
) -> str:
    """Decide whether to run automatic 'github', 'gui', CLI 'cli', or stop ('none')."""
    if non_interactive or no_sync:
        return "none"
    if str(sync_mode or "").strip().lower() == "github":
        return "github"
    if not no_gui and has_display and has_tk:
        return "gui"
    return "cli"


def create_or_update_venv(venv_dir: Path) -> Path:
    """Create or verify the isolated virtual environment with pip installed."""
    py_path = venv_python_path(venv_dir)
    needs_create = not py_path.is_file()
    if not needs_create:
        probe = subprocess.run(
            [str(py_path), "-B", "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        needs_create = probe.returncode != 0

    if needs_create:
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            builder = venv.EnvBuilder(with_pip=True)
            builder.create(str(venv_dir))
        except (subprocess.CalledProcessError, RuntimeError, OSError, ImportError) as exc:
            raise RuntimeError(f"{exc}\n\n{DISTRO_VENV_HINT}") from exc

    if not py_path.is_file():
        raise RuntimeError(
            f"Virtual environment python not found at {py_path}.\n\n{DISTRO_VENV_HINT}"
        )
    return py_path


def install_package(venv_python: Path, package_source: str) -> None:
    """Install or upgrade MerchantMaster Snapshots inside the isolated venv."""
    env = dict(os.environ)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    cmd = [
        str(venv_python),
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--no-deps",
        package_source,
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        details = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"pip install failed (exit {proc.returncode}): {details}"
        )


def verify_cli_help(launcher_path: Path, venv_python: Path) -> None:
    """Verify the installed mm-snapshots CLI responds cleanly to --help."""
    cmd = (
        [str(venv_python), "-B", "-m", "snapshot_builder", "--help"]
        if sys.platform == "win32"
        else [str(launcher_path), "--help"]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        details = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"CLI verification failed (exit {proc.returncode}): {details}")


def detect_wow_addons_with_venv(venv_python: Path) -> Optional[str]:
    """Use the installed snapshot_builder package to auto-detect WoW Forever AddOns."""
    probe_code = (
        "from snapshot_builder.config import detect_wow_addons_dir; "
        "p = detect_wow_addons_dir(); "
        "print(str(p) if p is not None else '')"
    )
    proc = subprocess.run(
        [str(venv_python), "-B", "-c", probe_code],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    detected = proc.stdout.strip()
    return detected or None


def probe_tkinter_available(venv_python: Path) -> bool:
    """Return True if tkinter can be imported by the virtual environment Python."""
    proc = subprocess.run(
        [str(venv_python), "-B", "-c", "import tkinter"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_linux.py",
        description="Install MerchantMaster Snapshots on Linux / Steam Deck (stdlib only).",
    )
    parser.add_argument(
        "--package-source",
        default=DEFAULT_PACKAGE_SOURCE,
        help="Zip URL or local directory to install via pip (default: GitHub main archive)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override data directory (default: $XDG_DATA_HOME/MerchantMaster or ~/.local/share/MerchantMaster)",
    )
    parser.add_argument(
        "--bin-dir",
        default=None,
        help="Override launcher directory (default: ~/.local/bin)",
    )
    parser.add_argument(
        "--sync-mode",
        choices=("github", "blizzard"),
        default="github",
        help="Initial setup mode: github (V2 zero-API auto-sync, default) or blizzard (direct API)",
    )
    parser.add_argument(
        "--addons-dir",
        default=None,
        help="Explicit WoW Forever Interface/AddOns folder (skips auto-detection)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Explicit MerchantMaster_Snapshots export folder",
    )
    parser.add_argument(
        "--every-minutes",
        type=int,
        default=15,
        help="Background sync interval in minutes (default: 15)",
    )
    parser.add_argument("--repo", default=None, help="Override GitHub data repo slug (owner/repo)")
    parser.add_argument("--tag", default=None, help="Override GitHub Release tag")
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Install package and launcher without scheduling or pulling snapshots yet",
    )
    parser.add_argument(
        "--no-gui",
        action="store_true",
        help="Do not open the graphical setup window when using --sync-mode blizzard",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Install only and exit without running post-install configuration",
    )
    return parser


def _resolve_target_out_dir(
    explicit_out_dir: Optional[str],
    explicit_addons_dir: Optional[str],
    detected_addons: Optional[str],
) -> Optional[Path]:
    if explicit_out_dir:
        return Path(explicit_out_dir).expanduser()
    if explicit_addons_dir:
        return Path(explicit_addons_dir).expanduser() / "MerchantMaster_Snapshots"
    if detected_addons:
        return Path(detected_addons) / "MerchantMaster_Snapshots"
    if sys.stdin is not None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        print(
            "Enter your WoW Forever Interface/AddOns path "
            "(or press Enter to auto-detect later):"
        )
        entered = input("WoW Forever AddOns path: ").strip().strip('"').strip("'")
        if entered:
            p = Path(entered).expanduser()
            low = p.name.lower()
            if low == "merchantmaster_snapshots":
                return p
            if low == "addons":
                return p / "MerchantMaster_Snapshots"
            if low == "interface":
                return p / "AddOns" / "MerchantMaster_Snapshots"
            if low == "_forever_":
                return p / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
            if (p / "_forever_").is_dir():
                return p / "_forever_" / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
            return p / "MerchantMaster_Snapshots"
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.version_info < MIN_PYTHON:
        print(
            f"ERROR: Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required "
            f"(found {sys.version_info.major}.{sys.version_info.minor}).",
            file=sys.stderr,
        )
        return 1

    args = build_parser().parse_args(argv)
    data_dir = (
        Path(args.data_dir).expanduser()
        if args.data_dir
        else default_data_dir()
    )
    bin_dir = (
        Path(args.bin_dir).expanduser()
        if args.bin_dir
        else default_bin_dir()
    )
    venv_dir = data_dir / "venv"

    print(f"Installing MerchantMaster Snapshots into {data_dir} ...")
    try:
        venv_python = create_or_update_venv(venv_dir)
        install_package(venv_python, args.package_source)
        launcher_path = write_launcher(bin_dir, venv_python)
        verify_cli_help(launcher_path, venv_python)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Installed launcher: {launcher_path}")
    detected_addons = (
        None
        if (args.out_dir or args.addons_dir)
        else detect_wow_addons_with_venv(venv_python)
    )
    if args.out_dir:
        print(f"Using snapshot export folder: {args.out_dir}")
    elif args.addons_dir:
        print(f"Using WoW Forever AddOns folder: {args.addons_dir}")
    elif detected_addons:
        print(f"Detected WoW Forever AddOns folder: {detected_addons}")
    else:
        print(
            "WoW Forever AddOns folder was not auto-detected. "
            "You can pass --addons-dir <path> or pick it in setup later."
        )

    path_entries = [
        os.path.normpath(p)
        for p in os.environ.get("PATH", "").split(os.pathsep)
        if p.strip()
    ]
    if os.path.normpath(str(bin_dir)) not in path_entries:
        print(f"Tip: run {launcher_path} directly (or add {bin_dir} to your PATH).")

    next_gh_cmd = f"{launcher_path} configure --sync-mode github --apply-task --sync-now"
    has_disp = has_gui_display()
    need_tk = args.sync_mode == "blizzard" and not args.no_gui and not args.non_interactive and not args.no_sync and has_disp
    has_tk = probe_tkinter_available(venv_python) if need_tk else False
    action = choose_post_install_action(
        no_gui=bool(args.no_gui),
        non_interactive=bool(args.non_interactive),
        has_display=has_disp,
        has_tk=has_tk,
        sync_mode=args.sync_mode,
        no_sync=bool(args.no_sync),
    )

    if action == "github":
        target_out = _resolve_target_out_dir(args.out_dir, args.addons_dir, detected_addons)
        cfg_cmd = [
            str(venv_python),
            "-B",
            "-m",
            "snapshot_builder",
            "configure",
            "--sync-mode",
            "github",
            "--every-minutes",
            str(max(1, min(1439, int(args.every_minutes)))),
            "--apply-task",
            "--sync-now",
        ]
        if target_out is not None:
            cfg_cmd.extend(["--out-dir", str(target_out)])
        if args.repo:
            cfg_cmd.extend(["--github-repo", str(args.repo)])
        if args.tag:
            cfg_cmd.extend(["--github-tag", str(args.tag)])
        print("Configuring GitHub Auto-Sync (Zero API Key) and pulling snapshots...")
        proc = subprocess.run(cfg_cmd, check=False)
        if proc.returncode == 0:
            print("")
            print("GitHub Snapshot Sync is active! Type /reload inside WoW to load SnapshotData.lua.")
            print(f"  Check status:   {launcher_path} status")
            print(f"  Rebuild DB:     {launcher_path} sync --source github --force")
            print(f"  Turn Off Sync:  {launcher_path} uninstall-task")
        return int(proc.returncode)

    if action == "gui":
        print("Launching MerchantMaster Setup GUI...")
        proc = subprocess.run(
            [str(venv_python), "-B", "-m", "snapshot_builder", "setup-gui"],
            check=False,
        )
        return int(proc.returncode)

    if action == "cli":
        if not args.no_gui:
            print(
                "Graphical setup window is not available (missing desktop display or tkinter). "
                "Switching to terminal setup..."
            )
        if sys.stdin is not None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            proc = subprocess.run(
                [
                    str(venv_python),
                    "-B",
                    "-m",
                    "snapshot_builder",
                    "configure",
                    "--prompt-creds",
                ],
                check=False,
            )
            return int(proc.returncode)
        print("Next step - run this command in your terminal to finish setup:")
        print(f"  {next_gh_cmd}")
        return 0

    print("Install complete! Next step:")
    print(f"  {next_gh_cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
