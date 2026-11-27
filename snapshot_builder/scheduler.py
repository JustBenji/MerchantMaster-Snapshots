"""Cross-platform background scheduler helpers (Windows Task Scheduler, systemd, cron, launchd)."""

from __future__ import annotations

from datetime import datetime
import getpass
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from .config import (
    PACKAGE_DIR,
    TASK_NAME,
    VALID_SYNC_MODES,
    validate_github_repo,
    validate_github_tag,
)

DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 1439
TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
DEFAULT_EXECUTION_TIME_LIMIT = "PT10M"

SYSTEMD_UNIT_NAME = "merchantmaster-snapshots"
LAUNCHD_LABEL = "com.merchantmaster.snapshots"
CRON_MARKER = f"# {TASK_NAME}"

_SCHTASKS_KV_RE = re.compile(
    r"^(Repeat:\s+Until:\s+[^:]+|Repeat:\s+[^:]+|[^:]+):\s*(.*)$"
)
_SYSTEMD_UNIT_ACTIVE_RE = re.compile(r"^\s*OnUnitActiveSec\s*=\s*(.+?)\s*$", re.MULTILINE)
_SYSTEMD_EXEC_START_RE = re.compile(r"^\s*ExecStart\s*=\s*(.+?)\s*$", re.MULTILINE)


def validate_interval_minutes(interval_minutes: int) -> int:
    """Validate schedule interval in minutes (1..1439)."""
    if isinstance(interval_minutes, bool) or not isinstance(interval_minutes, int):
        raise ValueError(
            f"interval_minutes must be an integer between {MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES}"
        )
    if interval_minutes < MIN_INTERVAL_MINUTES or interval_minutes > MAX_INTERVAL_MINUTES:
        raise ValueError(
            f"interval_minutes must be between {MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES}, got {interval_minutes}"
        )
    return interval_minutes


def format_iso_interval(interval_minutes: int) -> str:
    """Format validated schedule interval in ISO-8601 duration (e.g. PT15M, PT1H)."""
    mins = validate_interval_minutes(interval_minutes)
    if mins % 60 == 0:
        return f"PT{mins // 60}H"
    return f"PT{mins}M"


def resolve_pythonw(python_exe: Optional[Path | str] = None) -> Path:
    """Resolve pythonw.exe sibling of the active Python interpreter."""
    base = Path(python_exe) if python_exe is not None else Path(sys.executable)
    if base.name.lower() == "pythonw.exe":
        return base
    candidate = base.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return base


def _resolve_current_user_id(user_id: Optional[str] = None) -> str:
    if user_id and user_id.strip():
        return user_id.strip()
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if user and domain:
        return f"{domain}\\{user}"
    if user:
        return user
    try:
        return getpass.getuser()
    except Exception:
        return ""


def _normalize_task_source(source: str) -> str:
    clean = str(source or "").strip().lower()
    if not clean:
        return ""
    if clean not in VALID_SYNC_MODES:
        raise ValueError(f"Unsupported scheduler sync source: {source!r}")
    return clean


def build_task_exec_parts(
    python_exe: Optional[Path | str] = None,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    entry_script: Optional[Path | str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Tuple[str, str]:
    """Return (command, arguments) for hidden pythonw.exe sync execution."""
    pyw = resolve_pythonw(python_exe)
    script = (
        Path(entry_script)
        if entry_script is not None
        else (PACKAGE_DIR / "__main__.py")
    )
    arg_parts = [f'"{script}"', "sync"]
    clean_src = _normalize_task_source(source)
    if clean_src:
        arg_parts.extend(["--source", clean_src])
    if repo:
        arg_parts.extend(["--repo", validate_github_repo(repo)])
    if tag:
        arg_parts.extend(["--tag", validate_github_tag(tag)])
    if db_path is not None:
        arg_parts.extend(["--db", f'"{Path(db_path)}"'])
    if out_dir is not None:
        arg_parts.extend(["--out-dir", f'"{Path(out_dir)}"'])
    if log_file is not None:
        arg_parts.extend(["--log-file", f'"{Path(log_file)}"'])
    return f'"{pyw}"', " ".join(arg_parts)


def build_task_xml(
    python_exe: Optional[Path | str] = None,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    entry_script: Optional[Path | str] = None,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    start_boundary: Optional[str] = None,
    user_id: Optional[str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> str:
    """Build a 24/7 resilient Windows Task Scheduler XML definition (UTF-16 target).

    Includes:
      - LogonTrigger (catches up immediately after reboot/login)
      - TimeTrigger repeating indefinitely every PT<N>M / PT1H
      - StartWhenAvailable=true (catches up after PC sleep/hibernate)
      - DisallowStartIfOnBatteries=false & StopIfGoingOnBatteries=false
      - ExecutionTimeLimit=PT10M & MultipleInstancesPolicy=IgnoreNew
      - Hidden pythonw.exe action running __main__.py sync
    """
    interval_iso = format_iso_interval(interval_minutes)
    boundary = (
        start_boundary.strip()
        if start_boundary and start_boundary.strip()
        else datetime.now().replace(microsecond=0).isoformat()
    )
    resolved_user = _resolve_current_user_id(user_id)
    cmd, args = build_task_exec_parts(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        entry_script=entry_script,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )

    user_xml = (
        f"\n      <UserId>{xml_escape(resolved_user)}</UserId>"
        if resolved_user
        else ""
    )

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{TASK_XML_NS}">\n'
        "  <RegistrationInfo>\n"
        "    <Description>MerchantMaster 24/7 Local AH Snapshot Builder</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>"
        f"{user_xml}\n"
        "    </LogonTrigger>\n"
        "    <TimeTrigger>\n"
        "      <Repetition>\n"
        f"        <Interval>{xml_escape(interval_iso)}</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
        "      </Repetition>\n"
        f"      <StartBoundary>{xml_escape(boundary)}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "    </TimeTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">'
        f"{user_xml}\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        f"    <ExecutionTimeLimit>{DEFAULT_EXECUTION_TIME_LIMIT}</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{xml_escape(cmd)}</Command>\n"
        f"      <Arguments>{xml_escape(args)}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def build_install_command(
    task_name: str = TASK_NAME,
    xml_path: Optional[Path | str] = None,
) -> List[str]:
    """Construct the per-user schtasks /Create /XML command (no UAC needed)."""
    xml_arg = str(xml_path) if xml_path is not None else "<tmp-xml>"
    return [
        "schtasks",
        "/Create",
        "/TN",
        task_name,
        "/XML",
        xml_arg,
        "/F",
    ]


def build_uninstall_command(task_name: str = TASK_NAME) -> List[str]:
    """Construct the schtasks /Delete command."""
    return ["schtasks", "/Delete", "/TN", task_name, "/F"]


def build_query_command(task_name: str = TASK_NAME) -> List[str]:
    """Construct the schtasks /Query command."""
    return ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST", "/V"]


def _parse_schtasks_list(stdout: str) -> Dict[str, str]:
    """Parse `schtasks /Query /FO LIST /V` key-value output."""
    fields: Dict[str, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        match = _SCHTASKS_KV_RE.match(line)
        if not match:
            continue
        key = match.group(1).strip()
        val = match.group(2).strip()
        if key and (
            key not in fields
            or (fields[key] in ("", "N/A") and val not in ("", "N/A"))
        ):
            fields[key] = val
    return fields


def _build_posix_sync_argv(
    python_exe: Optional[Path | str] = None,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> List[str]:
    py = os.fspath(python_exe) if python_exe is not None else sys.executable
    argv = [str(py), "-m", "snapshot_builder", "sync"]
    clean_src = _normalize_task_source(source)
    if clean_src:
        argv.extend(["--source", clean_src])
    if repo:
        argv.extend(["--repo", validate_github_repo(repo)])
    if tag:
        argv.extend(["--tag", validate_github_tag(tag)])
    if db_path is not None:
        argv.extend(["--db", str(os.fspath(db_path))])
    if out_dir is not None:
        argv.extend(["--out-dir", str(os.fspath(out_dir))])
    if log_file is not None:
        argv.extend(["--log-file", str(os.fspath(log_file))])
    return argv


def _systemd_quote(arg: str) -> str:
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if any(ch.isspace() for ch in escaped) or '"' in arg or "'" in arg or "%" in arg:
        return f'"{escaped}"'
    return escaped


def build_systemd_units(
    python_exe: Optional[Path | str] = None,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Tuple[str, str]:
    """Build systemd --user .service and .timer unit file contents for Linux."""
    mins = validate_interval_minutes(interval_minutes)
    argv = _build_posix_sync_argv(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    exec_start = " ".join(_systemd_quote(tok) for tok in argv)
    interval_span = f"{mins // 60}h" if mins % 60 == 0 else f"{mins}m"

    service_text = (
        "[Unit]\n"
        "Description=MerchantMaster 24/7 Local AH Snapshot Builder\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start}\n"
        "TimeoutStartSec=600\n"
    )
    timer_text = (
        "[Unit]\n"
        "Description=Run MerchantMaster Snapshot Builder periodically\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=2m\n"
        f"OnUnitActiveSec={interval_span}\n"
        "Persistent=true\n"
        f"Unit={SYSTEMD_UNIT_NAME}.service\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service_text, timer_text


def build_cron_expression(interval_minutes: int) -> str:
    """Convert validated interval_minutes (1..1439) to a standard 5-field cron expression."""
    mins = validate_interval_minutes(interval_minutes)
    if mins == 1:
        return "* * * * *"
    if mins < 60:
        return f"*/{mins} * * * *"
    hours = max(1, mins // 60)
    if hours == 1:
        return "0 * * * *"
    if hours < 24:
        return f"0 */{hours} * * *"
    return "0 0 * * *"


def build_cron_line(
    python_exe: Optional[Path | str] = None,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    marker: str = CRON_MARKER,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> str:
    """Build a single tagged crontab line for Linux snapshot syncing."""
    expr = build_cron_expression(interval_minutes)
    argv = _build_posix_sync_argv(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    cmd_str = " ".join(shlex.quote(tok) for tok in argv)
    return f"{expr} {cmd_str} >/dev/null 2>&1 {marker}"


def upsert_crontab_text(
    existing_text: str,
    cron_line: str,
    marker: str = CRON_MARKER,
) -> str:
    """Insert or replace the MerchantMaster crontab entry while preserving other lines."""
    kept = [
        line for line in existing_text.splitlines() if marker not in line
    ]
    while kept and not kept[-1].strip():
        kept.pop()
    kept.append(cron_line.strip())
    return "\n".join(kept) + "\n"


def remove_crontab_text(
    existing_text: str,
    marker: str = CRON_MARKER,
) -> Tuple[str, bool]:
    """Remove any crontab line carrying the MerchantMaster marker."""
    lines = existing_text.splitlines()
    kept = [line for line in lines if marker not in line]
    removed = len(kept) != len(lines)
    if not kept or all(not line.strip() for line in kept):
        return "", removed
    return "\n".join(kept) + "\n", removed


def build_launchd_plist(
    python_exe: Optional[Path | str] = None,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    label: str = LAUNCHD_LABEL,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> str:
    """Build a macOS LaunchAgent XML property list using plistlib."""
    mins = validate_interval_minutes(interval_minutes)
    argv = _build_posix_sync_argv(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    payload: Dict[str, Any] = {
        "Label": label,
        "ProgramArguments": argv,
        "StartInterval": mins * 60,
        "RunAtLoad": True,
        "ProcessType": "Background",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def _systemd_user_dir() -> Path:
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    return base / "systemd" / "user"


def _launchd_plist_path(label: str = LAUNCHD_LABEL) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _detect_linux_backend() -> str:
    """Detect available Linux per-user scheduler: systemd -> cron -> none."""
    if shutil.which("systemctl"):
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "show-environment"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                return "systemd"
        except OSError:
            pass
    if shutil.which("crontab"):
        return "cron"
    return "none"


def _task_status_win32(task_name: str) -> Dict[str, Any]:
    cmd = build_query_command(task_name=task_name)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
            "backend": "schtasks",
            "status": "unavailable",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": -1,
            "command": cmd,
            "stdout": "",
            "stderr": str(exc),
            "fields": {},
        }

    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
            "backend": "schtasks",
            "status": "not installed",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": proc.returncode,
            "command": cmd,
            "stdout": stdout,
            "stderr": stderr,
            "fields": {},
        }

    fields = _parse_schtasks_list(proc.stdout)
    status = fields.get("Status", "")
    state = fields.get("Scheduled Task State", "")
    if state:
        enabled = state.lower() == "enabled"
    else:
        enabled = status.lower() not in ("disabled", "")
    return {
        "ok": True,
        "installed": True,
        "enabled": enabled,
        "task_name": task_name,
        "backend": "schtasks",
        "status": status,
        "scheduled_task_state": state,
        "next_run_time": fields.get("Next Run Time", ""),
        "repeat_every": fields.get("Repeat: Every", ""),
        "task_to_run": fields.get("Task To Run", ""),
        "returncode": 0,
        "command": cmd,
        "stdout": stdout,
        "stderr": stderr,
        "fields": fields,
    }


def _task_status_systemd(task_name: str = SYSTEMD_UNIT_NAME) -> Dict[str, Any]:
    unit_dir = _systemd_user_dir()
    timer_unit = f"{SYSTEMD_UNIT_NAME}.timer"
    service_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.service"
    timer_path = unit_dir / timer_unit
    cmd = [
        "systemctl",
        "--user",
        "show",
        timer_unit,
        "--property=LoadState,ActiveState,SubState,UnitFileState,NextElapseUSecRealtime",
    ]

    repeat_every = ""
    task_to_run = ""
    if timer_path.is_file():
        try:
            m = _SYSTEMD_UNIT_ACTIVE_RE.search(timer_path.read_text(encoding="utf-8"))
            if m:
                repeat_every = m.group(1).strip()
        except OSError:
            pass
    if service_path.is_file():
        try:
            m = _SYSTEMD_EXEC_START_RE.search(service_path.read_text(encoding="utf-8"))
            if m:
                task_to_run = m.group(1).strip()
        except OSError:
            pass

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": SYSTEMD_UNIT_NAME,
            "backend": "systemd",
            "status": "unavailable",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": repeat_every,
            "task_to_run": task_to_run,
            "returncode": -1,
            "command": cmd,
            "stdout": "",
            "stderr": str(exc),
            "fields": {},
        }

    fields: Dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip()

    load_state = fields.get("LoadState", "")
    active_state = fields.get("ActiveState", "")
    unit_file_state = fields.get("UnitFileState", "")
    installed = timer_path.is_file() or (
        proc.returncode == 0 and load_state not in ("", "not-found")
    )
    if not installed:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": SYSTEMD_UNIT_NAME,
            "backend": "systemd",
            "status": "not installed",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": proc.returncode,
            "command": cmd,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "fields": fields,
        }

    enabled = unit_file_state.lower() == "enabled" or active_state.lower() == "active"
    status_label = active_state or ("Ready" if enabled else "Disabled")
    return {
        "ok": True,
        "installed": True,
        "enabled": enabled,
        "task_name": SYSTEMD_UNIT_NAME,
        "backend": "systemd",
        "status": status_label,
        "scheduled_task_state": unit_file_state or ("Enabled" if enabled else "Disabled"),
        "next_run_time": fields.get("NextElapseUSecRealtime", ""),
        "repeat_every": repeat_every,
        "task_to_run": task_to_run,
        "returncode": 0,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
        "fields": fields,
    }


def _task_status_cron(task_name: str = TASK_NAME) -> Dict[str, Any]:
    cmd = ["crontab", "-l"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
            "backend": "cron",
            "status": "unavailable",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": -1,
            "command": cmd,
            "stdout": "",
            "stderr": str(exc),
            "fields": {},
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
            "backend": "cron",
            "status": "not installed",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": proc.returncode,
            "command": cmd,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "fields": {},
        }

    matched_line = ""
    for line in proc.stdout.splitlines():
        if CRON_MARKER in line and not line.lstrip().startswith("#"):
            matched_line = line.strip()
            break

    if not matched_line:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
            "backend": "cron",
            "status": "not installed",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": 1,
            "command": cmd,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "fields": {},
        }

    parts = matched_line.split(None, 5)
    expr = " ".join(parts[:5]) if len(parts) >= 5 else ""
    run_cmd = parts[5] if len(parts) >= 6 else matched_line
    return {
        "ok": True,
        "installed": True,
        "enabled": True,
        "task_name": task_name,
        "backend": "cron",
        "status": "Ready",
        "scheduled_task_state": "Enabled",
        "next_run_time": "",
        "repeat_every": expr,
        "task_to_run": run_cmd,
        "returncode": 0,
        "command": cmd,
        "stdout": matched_line,
        "stderr": proc.stderr.strip(),
        "fields": {"cron_line": matched_line},
    }


def _task_status_launchd(label: str = LAUNCHD_LABEL) -> Dict[str, Any]:
    plist_path = _launchd_plist_path(label)
    cmd = ["launchctl", "list", label]

    repeat_every = ""
    task_to_run = ""
    if plist_path.is_file():
        try:
            data = plistlib.loads(plist_path.read_bytes())
            sec = int(data.get("StartInterval", 0) or 0)
            if sec > 0:
                repeat_every = f"{sec // 60}m" if sec % 60 == 0 else f"{sec}s"
            prog_args = data.get("ProgramArguments") or []
            if isinstance(prog_args, list):
                task_to_run = " ".join(str(x) for x in prog_args)
        except Exception:
            pass

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "installed": plist_path.is_file(),
            "enabled": False,
            "task_name": label,
            "backend": "launchd",
            "status": "unavailable",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": repeat_every,
            "task_to_run": task_to_run,
            "returncode": -1,
            "command": cmd,
            "stdout": "",
            "stderr": str(exc),
            "fields": {},
        }

    loaded = proc.returncode == 0
    installed = loaded or plist_path.is_file()
    if not installed:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": label,
            "backend": "launchd",
            "status": "not installed",
            "scheduled_task_state": "",
            "next_run_time": "",
            "repeat_every": "",
            "task_to_run": "",
            "returncode": proc.returncode,
            "command": cmd,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "fields": {},
        }

    return {
        "ok": True,
        "installed": True,
        "enabled": loaded,
        "task_name": label,
        "backend": "launchd",
        "status": "Ready" if loaded else "Disabled",
        "scheduled_task_state": "Enabled" if loaded else "Disabled",
        "next_run_time": "",
        "repeat_every": repeat_every,
        "task_to_run": task_to_run,
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
        "fields": {"plist_path": str(plist_path)},
    }


def task_status(
    task_name: str = TASK_NAME,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Query the platform scheduler for the snapshot sync task state."""
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return _task_status_win32(task_name=task_name)
    if plat == "darwin":
        return _task_status_launchd(label=LAUNCHD_LABEL)
    backend = _detect_linux_backend()
    if backend == "systemd":
        return _task_status_systemd(task_name=SYSTEMD_UNIT_NAME)
    if backend == "cron":
        return _task_status_cron(task_name=task_name)
    return {
        "ok": False,
        "installed": False,
        "enabled": False,
        "task_name": task_name,
        "backend": "none",
        "status": "unavailable",
        "scheduled_task_state": "",
        "next_run_time": "",
        "repeat_every": "",
        "task_to_run": "",
        "returncode": -1,
        "command": [],
        "stdout": "",
        "stderr": "No supported Linux scheduler found (neither systemd --user nor crontab is available).",
        "fields": {},
    }


def _install_task_win32(
    task_name: str,
    python_exe: Optional[Path | str],
    source: str,
    db_path: Optional[Path | str],
    out_dir: Optional[Path | str],
    dry_run: bool,
    interval_minutes: int,
    entry_script: Optional[Path | str],
    user_id: Optional[str],
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Dict[str, Any]:
    xml_text = build_task_xml(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        entry_script=entry_script,
        interval_minutes=interval_minutes,
        user_id=user_id,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    if dry_run:
        cmd = build_install_command(task_name=task_name, xml_path="<tmp-xml>")
        return {
            "ok": True,
            "dry_run": True,
            "backend": "schtasks",
            "task_name": task_name,
            "command": cmd,
            "xml": xml_text,
            "stdout": "",
            "stderr": "",
        }

    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix="mm_task_",
            suffix=".xml",
            delete=False,
        ) as tmp_file:
            tmp_file.write(xml_text.encode("utf-16"))
            tmp_path = Path(tmp_file.name)

        cmd = build_install_command(task_name=task_name, xml_path=tmp_path)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return {
            "ok": proc.returncode == 0,
            "dry_run": False,
            "backend": "schtasks",
            "task_name": task_name,
            "returncode": proc.returncode,
            "command": cmd,
            "xml": xml_text,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _install_task_systemd(
    python_exe: Optional[Path | str],
    source: str,
    db_path: Optional[Path | str],
    out_dir: Optional[Path | str],
    dry_run: bool,
    interval_minutes: int,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Dict[str, Any]:
    service_text, timer_text = build_systemd_units(
        python_exe=python_exe,
        interval_minutes=interval_minutes,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    unit_dir = _systemd_user_dir()
    service_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.service"
    timer_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.timer"
    cmd = ["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT_NAME}.timer"]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "systemd",
            "task_name": SYSTEMD_UNIT_NAME,
            "command": cmd,
            "service": service_text,
            "timer": timer_text,
            "service_path": str(service_path),
            "timer_path": str(timer_path),
            "stdout": "",
            "stderr": "",
        }
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_path.write_text(service_text, encoding="utf-8", newline="\n")
    timer_path.write_text(timer_text, encoding="utf-8", newline="\n")
    reload_proc = subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    if reload_proc.returncode != 0:
        return {
            "ok": False,
            "dry_run": False,
            "backend": "systemd",
            "task_name": SYSTEMD_UNIT_NAME,
            "returncode": reload_proc.returncode,
            "command": ["systemctl", "--user", "daemon-reload"],
            "service": service_text,
            "timer": timer_text,
            "stdout": reload_proc.stdout.strip(),
            "stderr": reload_proc.stderr.strip(),
        }
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "backend": "systemd",
        "task_name": SYSTEMD_UNIT_NAME,
        "returncode": proc.returncode,
        "command": cmd,
        "service": service_text,
        "timer": timer_text,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _install_task_cron(
    task_name: str,
    python_exe: Optional[Path | str],
    source: str,
    db_path: Optional[Path | str],
    out_dir: Optional[Path | str],
    dry_run: bool,
    interval_minutes: int,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Dict[str, Any]:
    cron_line = build_cron_line(
        python_exe=python_exe,
        interval_minutes=interval_minutes,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    cmd = ["crontab", "-"]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "cron",
            "task_name": task_name,
            "command": cmd,
            "cron_line": cron_line,
            "stdout": "",
            "stderr": "",
        }
    list_proc = subprocess.run(
        ["crontab", "-l"], capture_output=True, text=True, check=False
    )
    existing = list_proc.stdout if list_proc.returncode == 0 else ""
    new_crontab = upsert_crontab_text(existing, cron_line)
    proc = subprocess.run(
        cmd, input=new_crontab, capture_output=True, text=True, check=False
    )
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "backend": "cron",
        "task_name": task_name,
        "returncode": proc.returncode,
        "command": cmd,
        "cron_line": cron_line,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _install_task_launchd(
    python_exe: Optional[Path | str],
    source: str,
    db_path: Optional[Path | str],
    out_dir: Optional[Path | str],
    dry_run: bool,
    interval_minutes: int,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Dict[str, Any]:
    plist_text = build_launchd_plist(
        python_exe=python_exe,
        interval_minutes=interval_minutes,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        label=LAUNCHD_LABEL,
        repo=repo,
        tag=tag,
        log_file=log_file,
    )
    plist_path = _launchd_plist_path(LAUNCHD_LABEL)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    domain = f"gui/{uid}"
    cmd = ["launchctl", "bootstrap", domain, str(plist_path)]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "launchd",
            "task_name": LAUNCHD_LABEL,
            "command": cmd,
            "plist": plist_text,
            "plist_path": str(plist_path),
            "stdout": "",
            "stderr": "",
        }
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(plist_text, encoding="utf-8", newline="\n")
    # Unload any prior version first (ignore error if not yet loaded).
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        fallback_cmd = ["launchctl", "load", "-w", str(plist_path)]
        fallback_proc = subprocess.run(
            fallback_cmd, capture_output=True, text=True, check=False
        )
        if fallback_proc.returncode == 0:
            proc = fallback_proc
            cmd = fallback_cmd
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "backend": "launchd",
        "task_name": LAUNCHD_LABEL,
        "returncode": proc.returncode,
        "command": cmd,
        "plist": plist_text,
        "plist_path": str(plist_path),
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def install_task(
    task_name: str = TASK_NAME,
    python_exe: Optional[Path | str] = None,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    dry_run: bool = False,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    entry_script: Optional[Path | str] = None,
    user_id: Optional[str] = None,
    platform: Optional[str] = None,
    repo: Optional[str] = None,
    tag: Optional[str] = None,
    log_file: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Register the per-user 24/7 background sync task for the current platform."""
    validate_interval_minutes(interval_minutes)
    clean_src = _normalize_task_source(source)
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return _install_task_win32(
            task_name=task_name,
            python_exe=python_exe,
            source=clean_src,
            db_path=db_path,
            out_dir=out_dir,
            dry_run=dry_run,
            interval_minutes=interval_minutes,
            entry_script=entry_script,
            user_id=user_id,
            repo=repo,
            tag=tag,
            log_file=log_file,
        )
    if plat == "darwin":
        return _install_task_launchd(
            python_exe=python_exe,
            source=clean_src,
            db_path=db_path,
            out_dir=out_dir,
            dry_run=dry_run,
            interval_minutes=interval_minutes,
            repo=repo,
            tag=tag,
            log_file=log_file,
        )
    backend = _detect_linux_backend()
    if backend == "systemd":
        return _install_task_systemd(
            python_exe=python_exe,
            source=clean_src,
            db_path=db_path,
            out_dir=out_dir,
            dry_run=dry_run,
            interval_minutes=interval_minutes,
            repo=repo,
            tag=tag,
            log_file=log_file,
        )
    if backend == "cron":
        return _install_task_cron(
            task_name=task_name,
            python_exe=python_exe,
            source=clean_src,
            db_path=db_path,
            out_dir=out_dir,
            dry_run=dry_run,
            interval_minutes=interval_minutes,
            repo=repo,
            tag=tag,
            log_file=log_file,
        )
    return {
        "ok": False,
        "dry_run": dry_run,
        "backend": "none",
        "task_name": task_name,
        "returncode": -1,
        "command": [],
        "stdout": "",
        "stderr": "No supported Linux scheduler found (neither systemd --user nor crontab is available).",
    }


def _uninstall_task_win32(task_name: str, dry_run: bool) -> Dict[str, Any]:
    cmd = build_uninstall_command(task_name=task_name)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "schtasks",
            "task_name": task_name,
            "command": cmd,
            "stdout": "",
            "stderr": "",
        }
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "backend": "schtasks",
        "task_name": task_name,
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _uninstall_task_systemd(dry_run: bool) -> Dict[str, Any]:
    unit_dir = _systemd_user_dir()
    timer_unit = f"{SYSTEMD_UNIT_NAME}.timer"
    service_path = unit_dir / f"{SYSTEMD_UNIT_NAME}.service"
    timer_path = unit_dir / timer_unit
    cmd = ["systemctl", "--user", "disable", "--now", timer_unit]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "systemd",
            "task_name": SYSTEMD_UNIT_NAME,
            "command": cmd,
            "stdout": "",
            "stderr": "",
        }
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    removed_any = False
    for path in (timer_path, service_path):
        try:
            if path.exists():
                path.unlink()
                removed_any = True
        except OSError:
            pass
    subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    ok = proc.returncode == 0 or removed_any
    return {
        "ok": ok,
        "dry_run": False,
        "backend": "systemd",
        "task_name": SYSTEMD_UNIT_NAME,
        "returncode": 0 if ok else proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _uninstall_task_cron(task_name: str, dry_run: bool) -> Dict[str, Any]:
    cmd = ["crontab", "-"]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "cron",
            "task_name": task_name,
            "command": cmd,
            "stdout": "",
            "stderr": "",
        }
    list_proc = subprocess.run(
        ["crontab", "-l"], capture_output=True, text=True, check=False
    )
    if list_proc.returncode != 0:
        return {
            "ok": True,
            "dry_run": False,
            "backend": "cron",
            "task_name": task_name,
            "returncode": 0,
            "command": ["crontab", "-l"],
            "stdout": "Not installed",
            "stderr": "",
        }
    new_text, removed = remove_crontab_text(list_proc.stdout)
    if not removed:
        return {
            "ok": True,
            "dry_run": False,
            "backend": "cron",
            "task_name": task_name,
            "returncode": 0,
            "command": cmd,
            "stdout": "Not installed",
            "stderr": "",
        }
    proc = subprocess.run(
        cmd, input=new_text, capture_output=True, text=True, check=False
    )
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "backend": "cron",
        "task_name": task_name,
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _uninstall_task_launchd(dry_run: bool) -> Dict[str, Any]:
    plist_path = _launchd_plist_path(LAUNCHD_LABEL)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    cmd = ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backend": "launchd",
            "task_name": LAUNCHD_LABEL,
            "command": cmd,
            "stdout": "",
            "stderr": "",
        }
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    removed = False
    try:
        if plist_path.exists():
            plist_path.unlink()
            removed = True
    except OSError:
        pass
    ok = proc.returncode == 0 or removed
    return {
        "ok": ok,
        "dry_run": False,
        "backend": "launchd",
        "task_name": LAUNCHD_LABEL,
        "returncode": 0 if ok else proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def uninstall_task(
    task_name: str = TASK_NAME,
    dry_run: bool = False,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Remove the per-user background sync task for the current platform."""
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return _uninstall_task_win32(task_name=task_name, dry_run=dry_run)
    if plat == "darwin":
        return _uninstall_task_launchd(dry_run=dry_run)
    backend = _detect_linux_backend()
    if backend == "systemd":
        return _uninstall_task_systemd(dry_run=dry_run)
    if backend == "cron":
        return _uninstall_task_cron(task_name=task_name, dry_run=dry_run)
    return {
        "ok": False,
        "dry_run": dry_run,
        "backend": "none",
        "task_name": task_name,
        "returncode": -1,
        "command": [],
        "stdout": "",
        "stderr": "No supported Linux scheduler found (neither systemd --user nor crontab is available).",
    }
