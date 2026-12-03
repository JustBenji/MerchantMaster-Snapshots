"""Configuration, path defaults, and Base32 helpers for Snapshot Builder."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import tzinfo
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

BASE32_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUV"
_BASE32_MAP = {ch: idx for idx, ch in enumerate(BASE32_ALPHABET)}
_TWO_POW_30 = 1 << 30
# Precomputed 10-bit (0..1023, 2 Base32 digits) lookup tables for encode_base32.
# _B32_LUT2 pads to 2 chars for intermediate/trailing chunks; _B32_LUT1 trims leading '0'.
_B32_LUT2 = tuple(
    BASE32_ALPHABET[i >> 5] + BASE32_ALPHABET[i & 31] for i in range(1024)
)
_B32_LUT1 = tuple(
    BASE32_ALPHABET[i] if i < 32 else _B32_LUT2[i] for i in range(1024)
)

RETENTION_DAYS = 30
MAX_EXPORT_BYTES = 32 * 1024 * 1024
LATEST_CHUNK_SIZE = 400
HEAT24_CHUNK_SIZE = 300
HEAT7X24_CHUNK_SIZE = 300

DEFAULT_BLIZZARD_REGION = "eu"
SYNC_MODE_BLIZZARD = "blizzard"
SYNC_MODE_GITHUB = "github"
SYNC_MODE_PUBLISHER = "publisher"
VALID_SYNC_MODES = (SYNC_MODE_BLIZZARD, SYNC_MODE_GITHUB, SYNC_MODE_PUBLISHER)
DEFAULT_GITHUB_REPO = "JustBenji/MerchantMaster-SnapshotData"
DEFAULT_GITHUB_TAG = "snapshots-live"
TASK_NAME = "MerchantMaster-SnapshotSync"
ENV_CLIENT_ID = "BLIZZARD_CLIENT_ID"
ENV_CLIENT_SECRET = "BLIZZARD_CLIENT_SECRET"

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_GITHUB_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

PACKAGE_DIR = Path(__file__).resolve().parent
_WOW_UNINSTALL_REG_PATHS: Tuple[Tuple[str, str, str], ...] = (
    ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\World of Warcraft", "InstallLocation"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\World of Warcraft", "InstallLocation"),
    ("HKCU", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\World of Warcraft", "InstallLocation"),
    ("HKLM", r"SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft", "InstallPath"),
)
_WOW_COMMON_SUBDIRS: Tuple[Path, ...] = (
    Path("Program Files (x86)") / "World of Warcraft",
    Path("Program Files") / "World of Warcraft",
    Path("Games") / "World of Warcraft",
    Path("Games") / "Blizzard" / "World of Warcraft",
    Path("Blizzard") / "World of Warcraft",
    Path("World of Warcraft"),
)

_CATALOG_ITEM_RE = re.compile(r"^\s*I\((\d+),", re.MULTILINE)

HouseKey = Union[int, Tuple[int, int]]


def format_bytes_decimal(num_bytes: int) -> str:
    """Format a byte count using decimal base-1000 units (B, KB, MB, GB)."""
    n = int(num_bytes)
    sign = "-" if n < 0 else ""
    val = float(abs(n))
    if val < 1000.0:
        return f"{sign}{int(val)} B"
    units = ("KB", "MB", "GB")
    val /= 1000.0
    for idx, unit in enumerate(units):
        is_last = idx == len(units) - 1
        if not is_last and val >= 999.5:
            val /= 1000.0
            continue
        if val < 10.0:
            rounded = round(val, 2)
            if rounded >= 10.0:
                return f"{sign}{rounded:.1f} {unit}"
            return f"{sign}{val:.2f} {unit}"
        if val < 100.0:
            rounded = round(val, 1)
            if rounded >= 100.0:
                return f"{sign}{rounded:.0f} {unit}"
            return f"{sign}{val:.1f} {unit}"
        return f"{sign}{val:.0f} {unit}"
    return f"{sign}{val:.0f} GB"


def validate_github_repo(repo: str) -> str:
    """Validate a GitHub repository slug ('owner/repo') without path traversal."""
    clean = str(repo or "").strip()
    if not clean or not _GITHUB_REPO_RE.match(clean):
        raise ValueError(f"Invalid GitHub repo slug: {repo!r}")
    owner, name = clean.split("/", 1)
    if (
        owner in (".", "..")
        or name in (".", "..")
        or ".." in owner
        or ".." in name
    ):
        raise ValueError(f"Invalid GitHub repo slug: {repo!r}")
    return clean


def validate_github_tag(tag: str) -> str:
    """Validate a GitHub Release tag name without path separators or traversal."""
    clean = str(tag or "").strip()
    if (
        not clean
        or not _GITHUB_TAG_RE.match(clean)
        or clean in (".", "..")
        or ".." in clean
    ):
        raise ValueError(f"Invalid GitHub release tag: {tag!r}")
    return clean


def default_data_dir(platform: Optional[str] = None) -> Path:
    """Resolve the default per-user MerchantMaster data directory.

    Honors MERCHANTMASTER_DATA_DIR override if set.
    - win32: %LOCALAPPDATA%\\MerchantMaster (or ~/MerchantMaster)
    - darwin: ~/Library/Application Support/MerchantMaster
    - Linux/POSIX: $XDG_DATA_HOME/MerchantMaster (default ~/.local/share/MerchantMaster),
      falling back to legacy ~/MerchantMaster if XDG_DATA_HOME is unset, the XDG
      folder does not exist yet, and ~/MerchantMaster already contains
      snapshots.sqlite3 or runner_config.json.
    """
    env_override = os.environ.get("MERCHANTMASTER_DATA_DIR", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else Path.home()
        return base / "MerchantMaster"
    if plat == "darwin":
        return Path.home() / "Library" / "Application Support" / "MerchantMaster"
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data_home).expanduser() if xdg_data_home else (Path.home() / ".local" / "share")
    xdg_dir = base / "MerchantMaster"
    if not xdg_data_home and not xdg_dir.exists():
        legacy_dir = Path.home() / "MerchantMaster"
        if (
            (legacy_dir / "snapshots.sqlite3").is_file()
            or (legacy_dir / "runner_config.json").is_file()
        ):
            return legacy_dir
    return xdg_dir


def default_credentials_path(platform: Optional[str] = None) -> Path:
    """Resolve the default owner-only credentials.env path on Linux/macOS."""
    env_override = os.environ.get("MERCHANTMASTER_CREDENTIALS_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    plat = platform if platform is not None else sys.platform
    if plat == "darwin":
        return default_data_dir("darwin") / "credentials.env"
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config_home).expanduser() if xdg_config_home else (Path.home() / ".config")
    return base / "merchantmaster" / "credentials.env"


def default_db_path() -> Path:
    """Resolve the default SQLite database path (outside AddOns/git)."""
    env_override = os.environ.get("MERCHANTMASTER_SNAPSHOT_DB", "").strip()
    if env_override:
        return Path(env_override)
    return default_data_dir() / "snapshots.sqlite3"


def default_house_map_path() -> Path:
    """Resolve the default non-secret Blizzard house map JSON path."""
    return default_data_dir() / "house_map.json"


def default_compare_house_map_path() -> Path:
    """Resolve the default non-secret latest-only compare house map JSON path."""
    return default_data_dir() / "compare_houses.json"


def encode_base32(value: int) -> str:
    """Encode a non-negative integer in compact Base32 (0-9A-V).

    Uses a 10-bit (0..1023) precomputed lookup table shifting 10 bits per step.
    Values > 2^30 - 1 encode naturally into >6 Base32 digits so Lua's 6-char
    split decoder (lo + hi * 2^30) reconstructs the exact integer.
    """
    n = value if type(value) is int else int(value)
    if n <= 0:
        return "0"
    if n < 1024:
        return _B32_LUT1[n]
    if n < 1048576:
        return _B32_LUT1[n >> 10] + _B32_LUT2[n & 1023]
    if n < _TWO_POW_30:
        return (
            _B32_LUT1[n >> 20]
            + _B32_LUT2[(n >> 10) & 1023]
            + _B32_LUT2[n & 1023]
        )
    lut2 = _B32_LUT2
    chunks = []
    append = chunks.append
    while n >= 1024:
        append(lut2[n & 1023])
        n >>= 10
    append(_B32_LUT1[n])
    chunks.reverse()
    return "".join(chunks)


def decode_base32(text: str) -> int:
    """Decode a compact Base32 string (0-9A-V) using 6-char split math."""
    if not text:
        return 0
    s = text.strip().upper()
    if not s:
        return 0
    for ch in s:
        if ch not in _BASE32_MAP:
            raise ValueError(f"Invalid Base32 character {ch!r} in {text!r}")
    if len(s) > 6:
        lower = int(s[-6:], 32)
        upper = int(s[:-6], 32)
        return lower + upper * _TWO_POW_30
    return int(s, 32)


def load_catalog_ids(
    catalog_path: Optional[Path] = None,
    strict: bool = False,
) -> Set[int]:
    """Extract catalog item IDs from MerchantMaster Data_Recipes.lua."""
    if catalog_path is not None:
        path = Path(catalog_path)
    else:
        try:
            path = resolve_default_catalog_path()
        except RuntimeError:
            if strict:
                raise
            return set()
    if not path.is_file():
        logging.warning("Catalog file not found: %s", path)
        if strict:
            raise FileNotFoundError(f"Catalog file not found: {path}")
        return set()
    text = path.read_text(encoding="utf-8", errors="replace")
    return {int(m.group(1)) for m in _CATALOG_ITEM_RE.finditer(text)}


_ALLOWED_WINREG_ENV_KEYS = frozenset({ENV_CLIENT_ID, ENV_CLIENT_SECRET})


def _read_windows_user_env(name: str) -> str:
    """Read-only lookup of a single Blizzard env var from HKCU\\Environment."""
    if sys.platform != "win32" or name not in _ALLOWED_WINREG_ENV_KEYS:
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val).strip()
    except OSError:
        return ""


def _read_credentials_file(path: Optional[Path] = None) -> Dict[str, str]:
    """Read Blizzard OAuth credentials from an owner-only credentials.env file."""
    target = Path(path) if path is not None else default_credentials_path()
    if not target.is_file():
        return {}
    out: Dict[str, str] = {}
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
            if "=" not in line:
                continue
        key, val = line.split("=", 1)
        k = key.strip()
        if k not in _ALLOWED_WINREG_ENV_KEYS:
            continue
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1].strip()
        if v:
            out[k] = v
    return out


def _write_credentials_file(
    updates: Dict[str, str],
    path: Optional[Path] = None,
) -> Path:
    """Atomically merge and persist credentials to an owner-only (0600) credentials.env file."""
    target = Path(path) if path is not None else default_credentials_path()
    merged = _read_credentials_file(target)
    for k, v in updates.items():
        if k not in _ALLOWED_WINREG_ENV_KEYS:
            continue
        clean_v = str(v).replace("\r", "").replace("\n", "").strip()
        if clean_v:
            merged[k] = clean_v

    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass

    lines = ["# MerchantMaster Blizzard API credentials (owner-only 0600)"]
    for key in (ENV_CLIENT_ID, ENV_CLIENT_SECRET):
        if key in merged:
            lines.append(f"{key}={merged[key]}")
    payload = ("\n".join(lines) + "\n").encode("utf-8")

    tmp_path = target.with_name(
        f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    fd: Optional[int] = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(tmp_path), flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = None
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        if os.name != "nt":
            try:
                mode = stat.S_IMODE(target.stat().st_mode)
                if mode != 0o600:
                    os.chmod(target, 0o600)
            except OSError:
                pass
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def get_blizzard_credentials(
    platform: Optional[str] = None,
) -> Optional[Tuple[str, str]]:
    """Read Blizzard OAuth credentials from os.environ, HKCU (Windows), or credentials.env (POSIX).

    os.environ always takes precedence; credentials are never logged or printed.
    """
    plat = platform if platform is not None else sys.platform
    client_id = os.environ.get(ENV_CLIENT_ID, "").strip()
    client_secret = os.environ.get(ENV_CLIENT_SECRET, "").strip()
    if plat == "win32":
        if not client_id:
            client_id = _read_windows_user_env(ENV_CLIENT_ID)
        if not client_secret:
            client_secret = _read_windows_user_env(ENV_CLIENT_SECRET)
    else:
        if not client_id or not client_secret:
            file_creds = _read_credentials_file(default_credentials_path(platform=plat))
            if not client_id:
                client_id = file_creds.get(ENV_CLIENT_ID, "")
            if not client_secret:
                client_secret = file_creds.get(ENV_CLIENT_SECRET, "")
    if not client_id or not client_secret:
        return None
    return client_id, client_secret


def _parse_house_map_dict(parsed: object) -> Dict[HouseKey, str]:
    if not isinstance(parsed, dict):
        raise ValueError("BLIZZARD_HOUSE_MAP must be a JSON object")
    out: Dict[HouseKey, str] = {}
    for k, econ in parsed.items():
        if not isinstance(econ, str) or not econ.strip():
            continue
        k_str = str(k).strip()
        if ":" in k_str:
            rs_s, h_s = k_str.split(":", 1)
            out[(int(rs_s.strip()), int(h_s.strip()))] = econ.strip()
        else:
            out[int(k_str)] = econ.strip()
    return out


def load_blizzard_house_map(
    raw: Optional[str] = None, default_path: Optional[Path] = None
) -> Dict[HouseKey, str]:
    """Load house->economy map from explicit value, BLIZZARD_HOUSE_MAP, or house_map.json.

    Keys may be "<houseId>" (int) or "<rulesetId>:<houseId>" (tuple[int, int]).
    """
    if raw is not None:
        value = raw.strip()
        if not value:
            return {}
    else:
        value = os.environ.get("BLIZZARD_HOUSE_MAP", "").strip()
    if value:
        if value.startswith("{"):
            parsed = json.loads(value)
        else:
            p = Path(value)
            if not p.is_file():
                return {}
            parsed = json.loads(p.read_text(encoding="utf-8"))
        return _parse_house_map_dict(parsed)

    fallback = Path(default_path) if default_path is not None else default_house_map_path()
    if not fallback.is_file():
        return {}
    parsed = json.loads(fallback.read_text(encoding="utf-8"))
    return _parse_house_map_dict(parsed)


def load_blizzard_compare_house_map(
    raw: Optional[str] = None, default_path: Optional[Path] = None
) -> Dict[HouseKey, str]:
    """Load latest-only compare house map from explicit value, BLIZZARD_COMPARE_HOUSE_MAP, or compare_houses.json."""
    if raw is not None:
        value = raw.strip()
        if not value:
            return {}
    else:
        value = os.environ.get("BLIZZARD_COMPARE_HOUSE_MAP", "").strip()
    if value:
        if value.startswith("{"):
            parsed = json.loads(value)
        else:
            p = Path(value)
            if not p.is_file():
                return {}
            parsed = json.loads(p.read_text(encoding="utf-8"))
        return _parse_house_map_dict(parsed)

    fallback = (
        Path(default_path)
        if default_path is not None
        else default_compare_house_map_path()
    )
    if not fallback.is_file():
        return {}
    parsed = json.loads(fallback.read_text(encoding="utf-8"))
    return _parse_house_map_dict(parsed)


def save_blizzard_compare_house_map(
    house_map: Dict[HouseKey, str], path: Optional[Path] = None
) -> Path:
    """Persist non-secret latest-only compare house mapping JSON."""
    target = Path(path) if path is not None else default_compare_house_map_path()
    data: Dict[str, str] = {}
    for k, econ in house_map.items():
        if not isinstance(econ, str) or not econ.strip():
            continue
        if isinstance(k, tuple):
            data[f"{int(k[0])}:{int(k[1])}"] = econ.strip()
        else:
            data[str(int(k))] = econ.strip()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


def save_blizzard_house_map_entry(
    ruleset_id: int,
    house_id: int,
    economy_key: str,
    path: Optional[Path] = None,
) -> Path:
    """Persist a single non-secret '<rulesetId>:<houseId>': '<economy>' entry to JSON."""
    rid = int(ruleset_id)
    hid = int(house_id)
    econ = economy_key.strip()
    if rid <= 0 or hid <= 0:
        raise ValueError("ruleset_id and house_id must be positive integers")
    if not econ:
        raise ValueError("economy_key must be non-empty")

    target = Path(path) if path is not None else default_house_map_path()
    data: Dict[str, str] = {}
    if target.is_file():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            for k, v in existing.items():
                if isinstance(v, str) and v.strip():
                    data[str(k).strip()] = v.strip()

    data[f"{rid}:{hid}"] = econ
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


_SECRET_CFG_KEY_RE = re.compile(
    r"(secret|client_id|client_secret|token|password|auth)", re.IGNORECASE
)

FOREVER_HOUSE_PRESETS: Tuple[Tuple[str, int, int], ...] = (
    ("Normal-Horde", 2, 114),
    ("Normal-Alliance", 2, 111),
    ("Normal-Blackwater", 2, 117),
    ("PvP-Horde", 1, 113),
    ("PvP-Alliance", 1, 110),
    ("PvP-Blackwater", 1, 116),
    ("RP-Horde", 3, 120),
    ("RP-Alliance", 3, 119),
    ("RP-Blackwater", 3, 121),
    ("RPPvP-Horde", 15, 124),
    ("RPPvP-Alliance", 15, 123),
    ("RPPvP-Blackwater", 15, 125),
)
FOREVER_HOUSE_PRESET_MAP: Dict[str, Tuple[int, int]] = {
    name: (rid, hid) for name, rid, hid in FOREVER_HOUSE_PRESETS
}
FOREVER_HOUSE_PRESET_LOWER: Dict[str, Tuple[str, int, int]] = {
    name.lower(): (name, rid, hid) for name, rid, hid in FOREVER_HOUSE_PRESETS
}

_ALLOWED_RUNNER_CONFIG_KEYS = frozenset(
    {
        "region",
        "retention_days",
        "max_export_bytes",
        "db_path",
        "out_dir",
        "addons_dir",
        "catalog_path",
        "interval_minutes",
        "source",
        "sync_mode",
        "github_repo",
        "github_tag",
    }
)


def default_runner_config_path() -> Path:
    """Resolve the default non-secret runner configuration JSON path."""
    env_override = os.environ.get("MERCHANTMASTER_RUNNER_CONFIG", "").strip()
    if env_override:
        return Path(env_override)
    return default_data_dir() / "runner_config.json"


def _sanitize_runner_config(raw: object) -> Dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, object] = {}
    for k, v in raw.items():
        ks = str(k).strip()
        if _SECRET_CFG_KEY_RE.search(ks) or ks not in _ALLOWED_RUNNER_CONFIG_KEYS:
            continue
        if v is None:
            continue
        if ks == "region":
            s = str(v).strip().lower()
            if s in ("eu", "us", "kr", "tw"):
                out[ks] = s
        elif ks == "source":
            s = str(v).strip().lower()
            if s:
                out[ks] = "blizzard"
        elif ks == "sync_mode":
            s = str(v).strip().lower()
            if s in VALID_SYNC_MODES:
                out[ks] = s
        elif ks == "github_repo":
            try:
                out[ks] = validate_github_repo(str(v))
            except ValueError:
                pass
        elif ks == "github_tag":
            try:
                out[ks] = validate_github_tag(str(v))
            except ValueError:
                pass
        elif ks == "retention_days":
            n = int(v)
            if 1 <= n <= 3650:
                out[ks] = n
        elif ks == "max_export_bytes":
            n = int(v)
            if 262144 <= n <= 64 * 1024 * 1024:
                out[ks] = n
        elif ks == "interval_minutes":
            n = int(v)
            if 1 <= n <= 1439:
                out[ks] = n
        elif ks in ("db_path", "out_dir", "addons_dir", "catalog_path"):
            s = str(v).strip()
            if s:
                out[ks] = s
    return out


def load_runner_config(path: Optional[Path] = None) -> Dict[str, object]:
    """Load non-secret runner settings from runner_config.json (if present)."""
    target = Path(path) if path is not None else default_runner_config_path()
    if not target.is_file():
        return {}
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    clean = _sanitize_runner_config(parsed)
    clean.setdefault("sync_mode", SYNC_MODE_BLIZZARD)
    return clean


def save_runner_config(
    cfg_dict: Dict[str, object], path: Optional[Path] = None
) -> Path:
    """Atomically persist non-secret runner settings to runner_config.json."""
    target = Path(path) if path is not None else default_runner_config_path()
    clean = _sanitize_runner_config(cfg_dict)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    payload = json.dumps(clean, indent=2, sort_keys=True) + "\n"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(payload.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def has_blizzard_credentials(platform: Optional[str] = None) -> Dict[str, bool]:
    """Return boolean existence flags for Blizzard OAuth credentials without values."""
    plat = platform if platform is not None else sys.platform
    cid = bool(os.environ.get(ENV_CLIENT_ID, "").strip())
    csec = bool(os.environ.get(ENV_CLIENT_SECRET, "").strip())
    if plat == "win32":
        if not cid:
            cid = bool(_read_windows_user_env(ENV_CLIENT_ID))
        if not csec:
            csec = bool(_read_windows_user_env(ENV_CLIENT_SECRET))
    else:
        if not cid or not csec:
            file_creds = _read_credentials_file(default_credentials_path(platform=plat))
            if not cid:
                cid = bool(file_creds.get(ENV_CLIENT_ID, ""))
            if not csec:
                csec = bool(file_creds.get(ENV_CLIENT_SECRET, ""))
    return {"client_id": cid, "client_secret": csec, "configured": bool(cid and csec)}


def set_blizzard_credentials(
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    platform: Optional[str] = None,
) -> bool:
    """Persist Blizzard OAuth credentials to HKCU\\Environment (Windows) or 0600 credentials.env (POSIX)."""
    updates: Dict[str, str] = {}
    if client_id is not None and client_id.strip():
        updates[ENV_CLIENT_ID] = client_id.strip()
    if client_secret is not None and client_secret.strip():
        updates[ENV_CLIENT_SECRET] = client_secret.strip()
    if not updates:
        return False
    for k, v in updates.items():
        os.environ[k] = v
    plat = platform if platform is not None else sys.platform
    if plat != "win32":
        _write_credentials_file(updates, path=default_credentials_path(platform=plat))
        return True
    try:
        import ctypes
        import winreg
    except ImportError:
        return False
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE
    ) as key:
        for k, v in updates.items():
            winreg.SetValueEx(key, k, 0, winreg.REG_SZ, v)
    try:
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            "Environment",
            SMTO_ABORTIFHUNG,
            1000,
            None,
        )
    except Exception:
        pass
    return True


def clear_blizzard_house_map(path: Optional[Path] = None) -> Path:
    """Clear all saved entries in house_map.json."""
    target = Path(path) if path is not None else default_house_map_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}\n", encoding="utf-8")
    return target


def _default_cfg_value(key: str, fallback: object) -> object:
    cfg = load_runner_config()
    return cfg.get(key, fallback)


def resolve_default_db_path(explicit: Optional[str] = None) -> Path:
    if explicit:
        return Path(explicit)
    env_override = os.environ.get("MERCHANTMASTER_SNAPSHOT_DB", "").strip()
    if env_override:
        return Path(env_override)
    cfg = load_runner_config()
    saved = cfg.get("db_path")
    if isinstance(saved, str) and saved.strip():
        return Path(saved.strip())
    return default_db_path()


def _read_wow_install_paths_from_registry() -> List[Path]:
    """Read-only lookup of World of Warcraft install folders from Windows Registry."""
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []
    hives = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKCU": winreg.HKEY_CURRENT_USER,
    }
    paths: List[Path] = []
    seen: Set[str] = set()
    wow64 = getattr(winreg, "KEY_WOW64_64KEY", 0)
    access_flags = (winreg.KEY_READ, winreg.KEY_READ | wow64) if wow64 else (winreg.KEY_READ,)
    for hive_name, subkey, value_name in _WOW_UNINSTALL_REG_PATHS:
        hive = hives.get(hive_name)
        if hive is None:
            continue
        for sam in access_flags:
            try:
                with winreg.OpenKey(hive, subkey, 0, sam) as key:
                    raw_val, _ = winreg.QueryValueEx(key, value_name)
                    txt = str(raw_val or "").strip().strip('"')
                    if not txt:
                        continue
                    root = Path(txt)
                    if root.name.lower() == "_forever_":
                        cand_list = [root / "Interface" / "AddOns"]
                    else:
                        cand_list = [
                            root / "_forever_" / "Interface" / "AddOns",
                            root / "Interface" / "AddOns",
                        ]
                    for cand in cand_list:
                        norm = str(cand).lower()
                        if norm not in seen:
                            seen.add(norm)
                            paths.append(cand)
            except OSError:
                continue
    return paths


def _add_wine_prefix_wow_candidates(
    prefix_dir: Path,
    add_fn: object,
) -> None:
    """Append standard WoW Forever AddOns candidates inside a Wine/Proton prefix."""
    drive_c = prefix_dir / "drive_c"
    for rel in (
        Path("Program Files (x86)") / "World of Warcraft",
        Path("Program Files") / "World of Warcraft",
        Path("World of Warcraft"),
    ):
        add_fn(drive_c / rel / "_forever_" / "Interface" / "AddOns")


def _safe_sorted_subdirs(parent: Path) -> List[Path]:
    try:
        if not parent.is_dir():
            return []
        return sorted(
            (p for p in parent.iterdir() if p.is_dir()),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return []


def _collect_wow_addons_candidates(
    home: Optional[Path] = None,
    platform: Optional[str] = None,
) -> List[Path]:
    candidates: List[Path] = []
    seen: Set[str] = set()
    plat = platform if platform is not None else sys.platform
    home_dir = Path(home) if home is not None else Path.home()

    def add(p: Path) -> None:
        norm = str(p).lower()
        if norm not in seen:
            seen.add(norm)
            candidates.append(p)

    if plat == "win32":
        for reg_cand in _read_wow_install_paths_from_registry():
            add(reg_cand)

        for env_key in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
            base_txt = os.environ.get(env_key, "").strip()
            if base_txt:
                add(
                    Path(base_txt)
                    / "World of Warcraft"
                    / "_forever_"
                    / "Interface"
                    / "AddOns"
                )

        for drive in ("C", "D", "E", "F", "G"):
            root = Path(f"{drive}:\\")
            for sub in _WOW_COMMON_SUBDIRS:
                add(root / sub / "_forever_" / "Interface" / "AddOns")
        return candidates

    if plat == "darwin":
        add(Path("/Applications/World of Warcraft/_forever_/Interface/AddOns"))
        add(home_dir / "Applications" / "World of Warcraft" / "_forever_" / "Interface" / "AddOns")
        add(home_dir / "Games" / "World of Warcraft" / "_forever_" / "Interface" / "AddOns")
        return candidates

    # Linux / POSIX: Wine, Lutris, Heroic, Bottles, Steam Proton (native & Flatpak).
    wineprefix = os.environ.get("WINEPREFIX", "").strip()
    if wineprefix:
        _add_wine_prefix_wow_candidates(Path(wineprefix).expanduser(), add)

    # Common Lutris & default Wine prefixes
    for fixed_prefix in (
        home_dir / "Games" / "battlenet",
        home_dir / "Games" / "world-of-warcraft",
        home_dir / "Games" / "blizzard",
        home_dir / ".wine",
    ):
        _add_wine_prefix_wow_candidates(fixed_prefix, add)

    # Any custom Lutris / Wine prefix directory under ~/Games or Flatpak Lutris
    for games_root in (
        home_dir / "Games",
        home_dir / ".var" / "app" / "net.lutris.Lutris" / "data" / "Games",
    ):
        for sub in _safe_sorted_subdirs(games_root):
            if (sub / "drive_c").is_dir():
                _add_wine_prefix_wow_candidates(sub, add)
            elif (sub / "pfx" / "drive_c").is_dir():
                _add_wine_prefix_wow_candidates(sub / "pfx", add)
            elif (sub / "_forever_" / "Interface" / "AddOns").is_dir():
                add(sub / "_forever_" / "Interface" / "AddOns")

    # Heroic Games Launcher prefixes (native + Flatpak)
    for heroic_root in (
        home_dir / "Games" / "Heroic" / "Prefixes",
        home_dir
        / ".var"
        / "app"
        / "com.heroicgameslauncher.hgl"
        / "config"
        / "heroic"
        / "Prefixes",
    ):
        for sub in _safe_sorted_subdirs(heroic_root):
            if (sub / "drive_c").is_dir():
                _add_wine_prefix_wow_candidates(sub, add)
            if (sub / "pfx" / "drive_c").is_dir():
                _add_wine_prefix_wow_candidates(sub / "pfx", add)
            for nested in _safe_sorted_subdirs(sub):
                if (nested / "drive_c").is_dir():
                    _add_wine_prefix_wow_candidates(nested, add)
                elif (nested / "pfx" / "drive_c").is_dir():
                    _add_wine_prefix_wow_candidates(nested / "pfx", add)

    # Bottles prefixes (native + Flatpak)
    for bottles_root in (
        home_dir / ".local" / "share" / "bottles" / "bottles",
        home_dir
        / ".var"
        / "app"
        / "com.usebottles.bottles"
        / "data"
        / "bottles"
        / "bottles",
    ):
        for bottle in _safe_sorted_subdirs(bottles_root):
            _add_wine_prefix_wow_candidates(bottle, add)

    # Steam Proton compatdata (native, ~/.steam, Steam Deck, Flatpak Steam)
    for compat_root in (
        home_dir / ".local" / "share" / "Steam" / "steamapps" / "compatdata",
        home_dir / ".steam" / "steam" / "steamapps" / "compatdata",
        home_dir / ".steam" / "root" / "steamapps" / "compatdata",
        home_dir
        / ".var"
        / "app"
        / "com.valvesoftware.Steam"
        / ".local"
        / "share"
        / "Steam"
        / "steamapps"
        / "compatdata",
        home_dir
        / ".var"
        / "app"
        / "com.valvesoftware.Steam"
        / "data"
        / "Steam"
        / "steamapps"
        / "compatdata",
    ):
        for app_dir in _safe_sorted_subdirs(compat_root):
            pfx = app_dir / "pfx"
            if (pfx / "drive_c").is_dir():
                _add_wine_prefix_wow_candidates(pfx, add)

    add(home_dir / "Games" / "World of Warcraft" / "_forever_" / "Interface" / "AddOns")
    add(home_dir / "World of Warcraft" / "_forever_" / "Interface" / "AddOns")
    return candidates


def detect_wow_addons_dir(
    extra_candidates: Optional[Sequence[Path | str]] = None,
    home: Optional[Path] = None,
    platform: Optional[str] = None,
) -> Optional[Path]:
    """Auto-detect WoW Forever Interface\\AddOns, preferring installs with MerchantMaster."""
    candidates: List[Path] = (
        [Path(c) for c in extra_candidates]
        if extra_candidates is not None
        else _collect_wow_addons_candidates(home=home, platform=platform)
    )
    existing = [p for p in candidates if p.is_dir()]
    if not existing:
        return None
    for p in existing:
        if (p / "MerchantMaster" / "Data_Recipes.lua").is_file():
            return p
    for p in existing:
        if (p / "MerchantMaster").is_dir():
            return p
    return existing[0]


def normalize_snapshots_out_dir(raw_path: Path | str) -> Path:
    """Normalize a selected WoW or AddOns folder to .../Interface/AddOns/MerchantMaster_Snapshots."""
    p = Path(str(raw_path).strip())
    low = p.name.lower()
    if low == "addons":
        return p / "MerchantMaster_Snapshots"
    if low == "interface":
        return p / "AddOns" / "MerchantMaster_Snapshots"
    if low == "_forever_":
        return p / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
    if (p / "_forever_").is_dir():
        return p / "_forever_" / "Interface" / "AddOns" / "MerchantMaster_Snapshots"
    return p


def _default_platform_addons_dir(platform: Optional[str] = None) -> Path:
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return Path(r"C:\Program Files (x86)\World of Warcraft\_forever_\Interface\AddOns")
    if plat == "darwin":
        return Path("/Applications/World of Warcraft/_forever_/Interface/AddOns")
    return Path.home() / "World of Warcraft" / "_forever_" / "Interface" / "AddOns"


def resolve_default_addons_dir(explicit: Optional[Path | str] = None) -> Path:
    """Resolve WoW AddOns directory via explicit arg -> env -> runner_config -> auto-detect -> platform default."""
    if explicit:
        return Path(explicit)
    env_override = os.environ.get("MERCHANTMASTER_ADDONS_DIR", "").strip()
    if env_override:
        return Path(env_override)
    cfg = load_runner_config()
    saved = cfg.get("addons_dir")
    if isinstance(saved, str) and saved.strip():
        return Path(saved.strip())
    saved_out = cfg.get("out_dir")
    if isinstance(saved_out, str) and saved_out.strip():
        out_p = Path(saved_out.strip())
        if out_p.name.lower() == "merchantmaster_snapshots":
            return out_p.parent
    detected = detect_wow_addons_dir()
    if detected is not None:
        return detected
    return _default_platform_addons_dir()


DEFAULT_ADDONS_DIR = resolve_default_addons_dir()
ADDONS_DIR = DEFAULT_ADDONS_DIR
MM_DIR = DEFAULT_ADDONS_DIR / "MerchantMaster"
DEFAULT_OUT_DIR = DEFAULT_ADDONS_DIR / "MerchantMaster_Snapshots"
DEFAULT_CATALOG_PATH = DEFAULT_ADDONS_DIR / "MerchantMaster" / "Data_Recipes.lua"
_INITIAL_DEFAULT_OUT_DIR = DEFAULT_OUT_DIR
_INITIAL_DEFAULT_CATALOG_PATH = DEFAULT_CATALOG_PATH


def resolve_default_out_dir(explicit: Optional[str] = None) -> Path:
    if explicit:
        return Path(explicit)
    if DEFAULT_OUT_DIR != _INITIAL_DEFAULT_OUT_DIR:
        return Path(DEFAULT_OUT_DIR)
    cfg = load_runner_config()
    saved = cfg.get("out_dir")
    if isinstance(saved, str) and saved.strip():
        return Path(saved.strip())
    return resolve_default_addons_dir() / "MerchantMaster_Snapshots"


def resolve_default_catalog_path(explicit: Optional[Path | str] = None) -> Path:
    if explicit:
        return Path(explicit)
    if DEFAULT_CATALOG_PATH != _INITIAL_DEFAULT_CATALOG_PATH:
        return Path(DEFAULT_CATALOG_PATH)
    cfg = load_runner_config()
    saved = cfg.get("catalog_path")
    if isinstance(saved, str) and saved.strip():
        return Path(saved.strip())
    return resolve_default_addons_dir() / "MerchantMaster" / "Data_Recipes.lua"


@dataclass
class SnapshotConfig:
    """Runtime configuration for Snapshot Builder operations."""

    db_path: Path = field(default_factory=resolve_default_db_path)
    out_dir: Path = field(default_factory=resolve_default_out_dir)
    catalog_path: Path = field(default_factory=resolve_default_catalog_path)
    retention_days: int = field(
        default_factory=lambda: int(_default_cfg_value("retention_days", RETENTION_DAYS))
    )
    max_export_bytes: int = field(
        default_factory=lambda: int(
            _default_cfg_value("max_export_bytes", MAX_EXPORT_BYTES)
        )
    )
    blizzard_region: str = field(
        default_factory=lambda: os.environ.get("BLIZZARD_REGION", "").strip().lower()
        or str(_default_cfg_value("region", DEFAULT_BLIZZARD_REGION)).strip().lower()
        or DEFAULT_BLIZZARD_REGION
    )
    blizzard_house_map: Dict[HouseKey, str] = field(
        default_factory=load_blizzard_house_map
    )
    blizzard_compare_house_map: Dict[HouseKey, str] = field(
        default_factory=load_blizzard_compare_house_map
    )
    sync_mode: str = field(
        default_factory=lambda: str(
            _default_cfg_value("sync_mode", SYNC_MODE_BLIZZARD)
        ).strip().lower()
        or SYNC_MODE_BLIZZARD
    )
    github_repo: str = field(
        default_factory=lambda: str(
            _default_cfg_value("github_repo", DEFAULT_GITHUB_REPO)
        ).strip()
        or DEFAULT_GITHUB_REPO
    )
    github_tag: str = field(
        default_factory=lambda: str(
            _default_cfg_value("github_tag", DEFAULT_GITHUB_TAG)
        ).strip()
        or DEFAULT_GITHUB_TAG
    )
    tz: Optional[tzinfo] = None
