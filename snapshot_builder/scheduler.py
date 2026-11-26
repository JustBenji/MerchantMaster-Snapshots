"""Windows Task Scheduler helpers for MerchantMaster Snapshot Builder."""

from __future__ import annotations

from datetime import datetime
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

from .config import PACKAGE_DIR, TASK_NAME

DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 1439
TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
DEFAULT_EXECUTION_TIME_LIMIT = "PT10M"

_SCHTASKS_KV_RE = re.compile(
    r"^(Repeat:\s+Until:\s+[^:]+|Repeat:\s+[^:]+|[^:]+):\s*(.*)$"
)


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


def build_task_exec_parts(
    python_exe: Optional[Path | str] = None,
    source: str = "blizzard",
    db_path: Optional[Path | str] = None,
    out_dir: Optional[Path | str] = None,
    entry_script: Optional[Path | str] = None,
) -> Tuple[str, str]:
    """Return (command, arguments) for hidden pythonw.exe sync execution."""
    pyw = resolve_pythonw(python_exe)
    script = (
        Path(entry_script)
        if entry_script is not None
        else (PACKAGE_DIR / "__main__.py")
    )
    arg_parts = [f'"{script}"', "sync"]
    if source:
        arg_parts.extend(["--source", "blizzard"])
    if db_path is not None:
        arg_parts.extend(["--db", f'"{Path(db_path)}"'])
    if out_dir is not None:
        arg_parts.extend(["--out-dir", f'"{Path(out_dir)}"'])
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


def task_status(task_name: str = TASK_NAME) -> Dict[str, Any]:
    """Query Windows Task Scheduler for the snapshot sync task state."""
    cmd = build_query_command(task_name=task_name)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return {
            "ok": False,
            "installed": False,
            "enabled": False,
            "task_name": task_name,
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
) -> Dict[str, Any]:
    """Register the per-user 24/7 Windows Scheduled Task via UTF-16 XML."""
    xml_text = build_task_xml(
        python_exe=python_exe,
        source=source,
        db_path=db_path,
        out_dir=out_dir,
        entry_script=entry_script,
        interval_minutes=interval_minutes,
        user_id=user_id,
    )
    if dry_run:
        cmd = build_install_command(task_name=task_name, xml_path="<tmp-xml>")
        return {
            "ok": True,
            "dry_run": True,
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


def uninstall_task(
    task_name: str = TASK_NAME,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Remove the per-user Windows Scheduled Task."""
    cmd = build_uninstall_command(task_name=task_name)
    if dry_run:
        return {"ok": True, "dry_run": True, "command": cmd, "stdout": "", "stderr": ""}
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return {
        "ok": proc.returncode == 0,
        "dry_run": False,
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }
