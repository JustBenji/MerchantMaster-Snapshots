"""Atomic Lua SnapshotData.lua exporter for MerchantMaster_Snapshots."""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .config import (
    DEFAULT_BLIZZARD_REGION,
    DEFAULT_CATALOG_PATH,
    DEFAULT_OUT_DIR,
    HEAT24_CHUNK_SIZE,
    HEAT7X24_CHUNK_SIZE,
    LATEST_CHUNK_SIZE,
    MAX_EXPORT_BYTES,
    RETENTION_DAYS,
    default_data_dir,
    encode_base32,
    has_blizzard_credentials,
    load_blizzard_house_map,
    load_catalog_ids,
    load_runner_config,
)
from .db import MAX_DEPTH_TIERS, SnapshotDB
from .macro_aggregator import build_macro_summary, format_macro_lua_payload, load_db2_class_map
from .scheduler import DEFAULT_INTERVAL_MINUTES, task_status

DEPTH_CHUNK_SIZE = 400
VELOCITY_CHUNK_SIZE = 400
HIST24_CHUNK_SIZE = 300
HIST7D_CHUNK_SIZE = 400
QTY24_CHUNK_SIZE = 300
QTY7D_CHUNK_SIZE = 400

COMPANION_TOC_CONTENT = """## Interface: 16001
## Title: MerchantMaster Snapshots
## Notes: Local hourly AH snapshots and 7x24 heatmap data for MerchantMaster
## Author: JustBenji
## Version: 1.0.0
## Dependencies: MerchantMaster
## LoadOnDemand: 1

MerchantMaster_Snapshots.lua
SnapshotData.lua
"""

EMPTY_SNAPSHOT_LUA_MARKER = 'LoadSnapshots("CLEARED"'
EMPTY_SNAPSHOT_LUA_CONTENT = (
    "-- MerchantMaster Snapshots database cleared by MerchantMasterSync.\n"
    'select(2, ...).LoadSnapshots("CLEARED", "_global", "1")\n'
)

COMPANION_LUA_CONTENT = r"""local _, ns = ...

local floor, max, min = math.floor, math.max, math.min
local format, tostring, tonumber, type, ipairs = string.format, tostring, tonumber, type, ipairs

function ns.LoadSnapshots(tag, economyKey, data)
	if type(_G.MERCHANTMASTER_LOAD_SNAPSHOTS) ~= "function" then
		return
	end
	_G.MERCHANTMASTER_LOAD_SNAPSHOTS(tag, economyKey, data)
end

local DEFAULT_DIR = ""
local DEFAULT_PYTHON = "python"

local SERVER_PRESETS = {
	{ key = "Normal-Horde", label = "Normal-Horde (2:114)", rid = 2, hid = 114 },
	{ key = "Normal-Alliance", label = "Normal-Alliance (2:111)", rid = 2, hid = 111 },
	{ key = "Normal-Blackwater", label = "Normal-Blackwater (2:117)", rid = 2, hid = 117 },
	{ key = "PvP-Horde", label = "PvP-Horde (1:113)", rid = 1, hid = 113 },
	{ key = "PvP-Alliance", label = "PvP-Alliance (1:110)", rid = 1, hid = 110 },
	{ key = "PvP-Blackwater", label = "PvP-Blackwater (1:116)", rid = 1, hid = 116 },
	{ key = "RP-Horde", label = "RP-Horde (3:120)", rid = 3, hid = 120 },
	{ key = "RP-Alliance", label = "RP-Alliance (3:119)", rid = 3, hid = 119 },
	{ key = "RP-Blackwater", label = "RP-Blackwater (3:121)", rid = 3, hid = 121 },
	{ key = "RPPvP-Horde", label = "RPPvP-Horde (15:124)", rid = 15, hid = 124 },
	{ key = "RPPvP-Alliance", label = "RPPvP-Alliance (15:123)", rid = 15, hid = 123 },
	{ key = "RPPvP-Blackwater", label = "RPPvP-Blackwater (15:125)", rid = 15, hid = 125 },
	{ key = "custom", label = "Custom (ruleset:house=Economy)" },
}

local function safeStr(v, fallback)
	if type(v) == "string" then
		return v
	end
	return fallback or ""
end

local function quotePS(s)
	return '"' .. tostring(s or ""):gsub('"', '\\"') .. '"'
end

local function buildSetupCommands(cfg)
	local opts = type(cfg) == "table" and cfg or {}
	local osMode = safeStr(opts.osMode, "windows"):lower()
	if osMode ~= "windows" and osMode ~= "linux" and osMode ~= "macos" then
		osMode = "windows"
	end

	local rawPy = safeStr(opts.pythonExe, "")
	local py = rawPy ~= "" and rawPy or DEFAULT_PYTHON
	local snapDir = safeStr(opts.snapDir, "")
	if snapDir == "" then snapDir = safeStr(opts.mmDir, "") end
	if snapDir == "" then snapDir = safeStr(opts.dir, "") end
	if snapDir == "" then snapDir = DEFAULT_DIR end

	local region = safeStr(opts.region, "eu"):lower()
	if region ~= "eu" and region ~= "us" and region ~= "kr" and region ~= "tw" then
		region = "eu"
	end

	local presetKey = safeStr(opts.presetKey, "Normal-Horde")
	local houseArg = "Normal-Horde"
	if presetKey == "custom" then
		local cust = safeStr(opts.customHouse, ""):match("^%s*(.-)%s*$")
		houseArg = cust ~= "" and cust or "2:114=Normal-Horde"
	else
		for _, p in ipairs(SERVER_PRESETS) do
			if p.key == presetKey and p.rid and p.hid then
				houseArg = format("%d:%d=%s", p.rid, p.hid, p.key)
				break
			end
		end
	end

	local intervalMin = max(1, min(1439, floor(tonumber(opts.intervalMin) or 15)))
	local retentionDays = max(7, min(365, floor(tonumber(opts.retentionDays) or 30)))
	local maxExportMB = max(2, min(64, floor(tonumber(opts.maxExportMB) or 32)))
	local dbPath = safeStr(opts.dbPath, ""):match("^%s*(.-)%s*$")
	local outDir = safeStr(opts.outDir, ""):match("^%s*(.-)%s*$")

	local cmdPrefix
	if osMode == "linux" then
		local linuxPy = (rawPy ~= "" and rawPy ~= DEFAULT_PYTHON) and rawPy or "python3"
		if snapDir ~= "" then
			cmdPrefix = format("cd %s && %s -m snapshot_builder ", quotePS(snapDir), quotePS(linuxPy))
		elseif rawPy ~= "" and rawPy ~= DEFAULT_PYTHON then
			cmdPrefix = format("%s -m snapshot_builder ", quotePS(rawPy))
		else
			cmdPrefix = "~/.local/bin/mm-snapshots "
		end
	elseif osMode == "macos" then
		local macPy = (rawPy ~= "" and rawPy ~= DEFAULT_PYTHON) and rawPy or "python3"
		if snapDir ~= "" then
			cmdPrefix = format("cd %s && %s -m snapshot_builder ", quotePS(snapDir), quotePS(macPy))
		elseif macPy ~= "python3" then
			cmdPrefix = format("%s -m snapshot_builder ", quotePS(macPy))
		else
			cmdPrefix = "python3 -m snapshot_builder "
		end
	else
		if snapDir ~= "" then
			cmdPrefix = format("cd %s; & %s -m snapshot_builder ", quotePS(snapDir), quotePS(py))
		elseif py ~= DEFAULT_PYTHON then
			cmdPrefix = format("& %s -m snapshot_builder ", quotePS(py))
		else
			cmdPrefix = "python -m snapshot_builder "
		end
	end
	local guiCmd = cmdPrefix .. "setup-gui"

	local cfgParts = { "configure" }
	if osMode ~= "windows" then
		cfgParts[#cfgParts + 1] = "--prompt-creds"
	end
	cfgParts[#cfgParts + 1] = "--region"
	cfgParts[#cfgParts + 1] = region
	cfgParts[#cfgParts + 1] = "--clear-houses"
	cfgParts[#cfgParts + 1] = "--house"
	cfgParts[#cfgParts + 1] = quotePS(houseArg)
	cfgParts[#cfgParts + 1] = "--every-minutes"
	cfgParts[#cfgParts + 1] = tostring(intervalMin)
	cfgParts[#cfgParts + 1] = "--retention-days"
	cfgParts[#cfgParts + 1] = tostring(retentionDays)
	cfgParts[#cfgParts + 1] = "--max-export-mb"
	cfgParts[#cfgParts + 1] = tostring(maxExportMB)
	if dbPath ~= "" then
		cfgParts[#cfgParts + 1] = "--db-path"
		cfgParts[#cfgParts + 1] = quotePS(dbPath)
	end
	if outDir ~= "" then
		cfgParts[#cfgParts + 1] = "--out-dir"
		cfgParts[#cfgParts + 1] = quotePS(outDir)
	end
	cfgParts[#cfgParts + 1] = "--apply-task"
	cfgParts[#cfgParts + 1] = "--sync-now"
	local configureCmd = cmdPrefix .. table.concat(cfgParts, " ")

	local apiKeyCmd
	if osMode == "windows" then
		apiKeyCmd = table.concat({
			'setx BLIZZARD_CLIENT_ID "<YOUR_CLIENT_ID>";',
			'setx BLIZZARD_CLIENT_SECRET "<YOUR_CLIENT_SECRET>";',
			format("setx BLIZZARD_REGION %s;", region),
			format("%sdiscover --region %s --save-house %s", cmdPrefix, region, quotePS(houseArg)),
		}, "\n")
	else
		apiKeyCmd = table.concat({
			format("%sconfigure --prompt-creds --region %s --house %s", cmdPrefix, region, quotePS(houseArg)),
			format("%sdiscover --region %s --save-house %s", cmdPrefix, region, quotePS(houseArg)),
		}, "\n")
	end

	local discoverCmd = format("%sdiscover --region %s", cmdPrefix, region)

	return {
		guiCmd = guiCmd,
		configureCmd = configureCmd,
		apiKeyCmd = apiKeyCmd,
		discoverCmd = discoverCmd,
		houseSpec = houseArg,
		region = region,
		osMode = osMode,
	}
end

if _G.MerchantMasterAPI and type(_G.MerchantMasterAPI.RegisterSnapshotExtension) == "function" then
	_G.MerchantMasterAPI.RegisterSnapshotExtension({
		apiVersion = 1,
		version = "1.1.0",
		supportsOsMode = true,
		setupEnabled = true,
		overviewEnabled = true,
		dbTablesEnabled = true,
		sniperEnabled = true,
		heatmapEnabled = true,
		tooltipEnabled = true,
		defaultDir = DEFAULT_DIR,
		defaultPython = DEFAULT_PYTHON,
		serverPresets = SERVER_PRESETS,
		buildSetupCommands = buildSetupCommands,
	})
end
"""


def _lua_escape_quoted(text: str) -> str:
    """Escape a string for a Lua double-quoted literal, ensuring pure ASCII."""
    safe = (
        str(text)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "")
        .replace("\n", "")
        .replace("]]", "] ]")
    )
    return safe.encode("ascii", errors="replace").decode("ascii")


def _wrap_call(tag: str, econ_key: str, payload: str) -> str:
    e_tag = _lua_escape_quoted(tag)
    e_econ = _lua_escape_quoted(econ_key)
    eq = 0
    while True:
        eqs = "=" * eq
        close_seq = f"]{eqs}]"
        if close_seq not in payload and not payload.endswith(close_seq[:-1]):
            open_seq = f"[{eqs}["
            break
        eq += 1
    return f'select(2, ...).LoadSnapshots("{e_tag}", "{e_econ}", {open_seq}{payload}{close_seq})\n'


def _chunk_list(items: Sequence[str], size: int) -> List[List[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def ensure_companion_addon_files(out_dir: Path) -> None:
    """Ensure MerchantMaster_Snapshots.toc and .lua exist and match current templates."""
    out_dir.mkdir(parents=True, exist_ok=True)
    toc_path = out_dir / "MerchantMaster_Snapshots.toc"
    lua_path = out_dir / "MerchantMaster_Snapshots.lua"
    toc_bytes = COMPANION_TOC_CONTENT.encode("ascii")
    lua_bytes = COMPANION_LUA_CONTENT.encode("ascii")
    if not toc_path.is_file() or toc_path.read_bytes() != toc_bytes:
        atomic_write_ascii(toc_path, COMPANION_TOC_CONTENT)
    if not lua_path.is_file() or lua_path.read_bytes() != lua_bytes:
        atomic_write_ascii(lua_path, COMPANION_LUA_CONTENT)


def is_snapshot_lua_populated(lua_path: Path) -> bool:
    """Return True when SnapshotData.lua exists on disk and contains real snapshot data."""
    try:
        if not lua_path.is_file():
            return False
        size = int(lua_path.stat().st_size)
        with open(lua_path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if EMPTY_SNAPSHOT_LUA_MARKER.encode("ascii") in head:
        return False
    return size > 256


def clear_snapshot_lua_data(out_dir: Path) -> Path:
    """Clear price data inside SnapshotData.lua while keeping the WoW companion add-on intact."""
    ensure_companion_addon_files(out_dir)
    lua_path = out_dir / "SnapshotData.lua"
    atomic_write_ascii(lua_path, EMPTY_SNAPSHOT_LUA_CONTENT)
    return lua_path


def atomic_write_ascii(
    target_path: Path,
    content: str,
    max_retries: int = 5,
    retry_delay_s: float = 0.1,
) -> int:
    """Atomically write pure-ASCII UTF-8 (no BOM) content via unique tmp + fsync + replace."""
    encoded = content.encode("ascii")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )

    try:
        with open(tmp_path, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())

        last_err: Optional[PermissionError] = None
        for attempt in range(max_retries):
            try:
                os.replace(tmp_path, target_path)
                return len(encoded)
            except PermissionError as exc:
                last_err = exc
                if attempt + 1 < max_retries:
                    time.sleep(retry_delay_s)
        if last_err is not None:
            raise last_err
        return len(encoded)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _format_latest_entry(item: Dict[str, Any], updated_at: int) -> str:
    b32 = encode_base32
    min_b = int(item.get("min_buyout", 0) or 0)
    mkt_v = int(item.get("market_value", 0) or 0) or int(
        item.get("recent_value", 0) or 0
    )
    hist_v = int(item.get("historical", 0) or 0)
    qty = int(item.get("qty", 0) or 0)
    num_a = int(item.get("num_auctions", 0) or 0)
    ts_delta = max(0, int(updated_at) - int(item.get("ts", updated_at) or updated_at))
    return (
        f"{int(item['item_id'])}:"
        f"{b32(min_b)},"
        f"{b32(mkt_v)},"
        f"{b32(hist_v)},"
        f"{b32(qty)},"
        f"{b32(num_a)},"
        f"{b32(ts_delta)}"
    )


def _format_heat24_entry(summary: Dict[str, Any]) -> str:
    b32 = encode_base32
    best_buy = summary.get("best_buy")
    best_sell = summary.get("best_sell")
    buy_slot = int(best_buy["slot"]) if best_buy else -1
    buy_p32 = b32(best_buy["price"]) if best_buy else "0"
    sell_slot = int(best_sell["slot"]) if best_sell else -1
    sell_p32 = b32(best_sell["price"]) if best_sell else "0"
    hourly_24 = summary.get("hourly_24") or [None] * 24
    hourly_csv = ",".join(
        [b32(p) if (p is not None and p >= 1) else "" for p in hourly_24[:24]]
    )
    avg_q = int(summary["avg_qty"])
    avg_a = int(summary.get("avg_auctions", avg_q) or 0)
    auc_suffix = f",{b32(avg_a)}" if avg_a != avg_q else ""
    return (
        f"{int(summary['item_id'])}:"
        f"{b32(summary['median_price'])},"
        f"{b32(summary['avg_price'])},"
        f"{b32(avg_q)},"
        f"{b32(summary['cv_pct'])},"
        f"{b32(summary['total_samples'])},"
        f"{buy_slot},{buy_p32},{sell_slot},{sell_p32}{auc_suffix}"
        f"|{hourly_csv}"
    )


def _format_heat7x24_entry(
    item_id: int, cells: List[tuple]
) -> str:
    b32 = encode_base32
    cell_tokens: List[str] = []
    for cell in cells:
        slot, avg_p, min_p, avg_q, n = cell[0], cell[1], cell[2], cell[3], cell[4]
        avg_a = int(cell[5]) if len(cell) >= 6 else int(avg_q)
        tok = f"{slot}={b32(avg_p)},{b32(min_p)},{b32(avg_q)},{b32(n)}"
        if avg_a != int(avg_q):
            tok += f",{b32(avg_a)}"
        cell_tokens.append(tok)
    return f"{int(item_id)}:" + "|".join(cell_tokens)


def _format_depth_entry(
    item_id: int, tiers: Sequence[Tuple[int, int]]
) -> str:
    b32 = encode_base32
    tier_tokens = [
        f"{b32(int(p))},{b32(int(q))}"
        for p, q in tiers[:MAX_DEPTH_TIERS]
        if int(p) > 0 and int(q) > 0
    ]
    if not tier_tokens:
        return ""
    return f"{int(item_id)}:" + "|".join(tier_tokens)


def _format_velocity_entry(vel: Dict[str, Any]) -> str:
    b32 = encode_base32
    return (
        f"{int(vel['item_id'])}:"
        f"{b32(int(vel['est_daily_x1000']))},"
        f"{b32(int(vel['obs_hours']))},"
        f"{b32(int(vel['confidence']))},"
        f"{b32(int(vel['raw_7d']))},"
        f"{b32(int(vel.get('est_24h_x1000', 0) or 0))},"
        f"{b32(int(vel.get('denom_hours_x10', 0) or 0))},"
        f"{b32(int(vel.get('flags', 0) or 0))}"
    )


def _format_hist24_entry(
    item_id: int, start_hour: int, prices: Sequence[Optional[int]]
) -> str:
    b32 = encode_base32
    tokens = [b32(p) if (p is not None and p > 0) else "" for p in prices[:24]]
    if len(tokens) < 24:
        tokens.extend([""] * (24 - len(tokens)))
    if not any(tokens):
        return ""
    return f"{int(item_id)}:{b32(int(start_hour))}," + ",".join(tokens)


HIST7D_DAYS = 8


def _format_hist7d_entry(
    item_id: int, start_day: int, prices: Sequence[Optional[int]]
) -> str:
    b32 = encode_base32
    tokens = [b32(p) if (p is not None and p > 0) else "" for p in prices[:HIST7D_DAYS]]
    if len(tokens) < HIST7D_DAYS:
        tokens.extend([""] * (HIST7D_DAYS - len(tokens)))
    if not any(tokens):
        return ""
    return f"{int(item_id)}:{b32(int(start_day))}," + ",".join(tokens)


def _format_qty24_entry(
    item_id: int, start_hour: int, qtys: Sequence[Optional[int]]
) -> str:
    b32 = encode_base32
    tokens = [b32(q) if (q is not None and q >= 0) else "" for q in qtys[:24]]
    if len(tokens) < 24:
        tokens.extend([""] * (24 - len(tokens)))
    if not any(tokens):
        return ""
    return f"{int(item_id)}:{b32(int(start_hour))}," + ",".join(tokens)


def _format_qty7d_entry(
    item_id: int, start_day: int, qtys: Sequence[Optional[int]]
) -> str:
    b32 = encode_base32
    tokens = [b32(q) if (q is not None and q >= 0) else "" for q in qtys[:HIST7D_DAYS]]
    if len(tokens) < HIST7D_DAYS:
        tokens.extend([""] * (HIST7D_DAYS - len(tokens)))
    if not any(tokens):
        return ""
    return f"{int(item_id)}:{b32(int(start_day))}," + ",".join(tokens)


def _prioritize_catalog_first(
    items: Sequence[Any],
    catalog_ids: Set[int],
    id_fn: Any,
    non_cat_key: Any,
) -> List[Any]:
    """Order catalog items first, then non-catalog, both ranked by activity/priority key.

    Ranking catalog items by ``non_cat_key`` (volume/samples descending, then item_id)
    instead of raw ascending ``item_id`` ensures high-ID WoW Forever custom items
    (>= 200000) are not starved behind low-volume low-ID items if the byte cap tightens.
    """
    cat = sorted((x for x in items if id_fn(x) in catalog_ids), key=non_cat_key)
    non_cat = sorted((x for x in items if id_fn(x) not in catalog_ids), key=non_cat_key)
    return cat + non_cat


def _pack_chunked_entries(
    tag: str,
    econ: str,
    entries: Sequence[str],
    chunk_size: int,
    remaining_bytes: int,
) -> Tuple[List[str], int, int, bool]:
    if not entries:
        return [], 0, 0, False
    if remaining_bytes <= 0:
        return [], 0, 0, True
    wrapper_overhead = len(_wrap_call(tag, econ, ""))
    selected: List[str] = []
    append = selected.append
    used = 0
    truncated = False
    cur_chunk: List[str] = []
    cur_chunk_bytes = 0
    for entry in entries:
        if not entry:
            continue
        if not entry.isascii():
            entry.encode("ascii")
        if "]" in entry:
            cand_payload = ";".join(cur_chunk + [entry])
            next_chunk_bytes = len(_wrap_call(tag, econ, cand_payload))
            extra = next_chunk_bytes - cur_chunk_bytes
        else:
            extra = len(entry) + (wrapper_overhead if not cur_chunk else 1)
            next_chunk_bytes = cur_chunk_bytes + extra
        if used + extra > remaining_bytes:
            truncated = True
            break
        append(entry)
        cur_chunk.append(entry)
        used += extra
        cur_chunk_bytes = next_chunk_bytes
        if len(cur_chunk) == chunk_size:
            cur_chunk = []
            cur_chunk_bytes = 0
    lines = [
        _wrap_call(tag, econ, ";".join(chunk))
        for chunk in _chunk_list(selected, chunk_size)
    ]
    actual_used = sum(len(ln) for ln in lines)
    return lines, len(selected), actual_used, truncated


def _pack_tier_fair(
    plans: Sequence[Dict[str, Any]],
    tag: str,
    entries_key: str,
    lines_key: str,
    count_key: str,
    chunk_size: int,
    remaining_bytes: int,
    reserve_meta: bool = False,
) -> Tuple[int, bool]:
    """Allocate remaining_bytes across economies via max-min fair water-filling."""
    active = [
        p
        for p in plans
        if p[entries_key] and (reserve_meta or p["emit_economy"])
    ]
    if not active:
        return remaining_bytes, False

    truncated = False
    budget = max(0, int(remaining_bytes))
    pending = list(active)

    # Water-filling: repeatedly satisfy any economy whose full section fits within
    # its equal share (budget // len(pending)), freeing unused share for larger economies.
    while pending:
        share = budget // len(pending)
        if share <= 0:
            break
        progressed = False
        still_pending: List[Dict[str, Any]] = []
        for plan in pending:
            meta_len = len(plan["meta_placeholder"]) if reserve_meta else 0
            entry_budget = share - meta_len
            if entry_budget <= 0:
                still_pending.append(plan)
                continue
            lines, cnt, used, trunc = _pack_chunked_entries(
                tag, plan["econ"], plan[entries_key], chunk_size, entry_budget
            )
            if not trunc:
                plan[lines_key] = lines
                plan[count_key] = cnt
                if reserve_meta:
                    plan["emit_economy"] = cnt > 0
                if cnt > 0:
                    budget -= meta_len + used
                progressed = True
            else:
                still_pending.append(plan)
        pending = still_pending
        if not progressed:
            break

    # Remaining economies each need more than their equal share; split remaining budget fairly.
    if pending:
        n = len(pending)
        base_share = budget // n
        extra = budget % n
        for idx, plan in enumerate(pending):
            meta_len = len(plan["meta_placeholder"]) if reserve_meta else 0
            alloc = base_share + (1 if idx < extra else 0)
            entry_budget = alloc - meta_len
            if entry_budget <= 0:
                plan[lines_key] = []
                plan[count_key] = 0
                if reserve_meta:
                    plan["emit_economy"] = False
                truncated = True
                continue
            lines, cnt, used, trunc = _pack_chunked_entries(
                tag, plan["econ"], plan[entries_key], chunk_size, entry_budget
            )
            if cnt > 0:
                plan[lines_key] = lines
                plan[count_key] = cnt
                if reserve_meta:
                    plan["emit_economy"] = True
                budget -= meta_len + used
            else:
                plan[lines_key] = []
                plan[count_key] = 0
                if reserve_meta:
                    plan["emit_economy"] = False
            if trunc or cnt == 0:
                truncated = True

    return max(0, budget), truncated


def _read_sync_log_stats(db_path: Path) -> Dict[str, int]:
    """Read non-secret poll/304/export/error counters from sync.log if available."""
    stats = {"bytes": 0, "polls": 0, "not_modified": 0, "exports": 0, "errors": 0}
    candidates: List[Path] = []
    env_log = os.environ.get("MERCHANTMASTER_SYNC_LOG", "").strip()
    if env_log:
        candidates.append(Path(env_log))
    if str(db_path) != ":memory:":
        candidates.append(db_path.parent / "sync.log")
    candidates.append(default_data_dir() / "sync.log")

    log_file: Optional[Path] = None
    for cand in candidates:
        try:
            if cand.is_file():
                log_file = cand
                break
        except OSError:
            continue
    if log_file is None:
        return stats

    try:
        stats["bytes"] = int(log_file.stat().st_size)
        with open(log_file, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "sync start" in line:
                    stats["polls"] += 1
                if "304 Not Modified" in line:
                    stats["not_modified"] += 1
                if "[export] " in line and "skipped" not in line:
                    stats["exports"] += 1
                if "[ERROR]" in line:
                    stats["errors"] += 1
    except OSError:
        pass
    return stats


def _dir_total_bytes(folder: Path) -> int:
    total = 0
    try:
        if not folder.is_dir():
            return 0
        for root, _, files in os.walk(folder):
            for fname in files:
                try:
                    total += int((Path(root) / fname).stat().st_size)
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def _collect_system_snapshot(
    db: SnapshotDB,
    out_dir: Path,
    retention_days: int,
    max_export_bytes: int,
    ref_ts: int,
    system_overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Collect non-secret database, disk, schedule, and config telemetry."""
    telem = db.get_system_telemetry()
    runner_cfg = load_runner_config()
    creds_info = has_blizzard_credentials()
    house_map = load_blizzard_house_map()
    house_parts: List[str] = []
    for k, econ in sorted(
        house_map.items(),
        key=lambda kv: (0, kv[0][0], kv[0][1])
        if isinstance(kv[0], tuple)
        else (1, int(kv[0]), 0),
    ):
        k_txt = f"{k[0]}:{k[1]}" if isinstance(k, tuple) else str(k)
        house_parts.append(f"{k_txt}={econ}")

    local_dir_bytes = 0
    if str(db.db_path) != ":memory:":
        local_dir_bytes = _dir_total_bytes(db.db_path.parent)
    log_stats = _read_sync_log_stats(db.db_path)

    ts_info: Dict[str, Any] = {}
    if not (system_overrides and system_overrides.get("skip_task_status")):
        try:
            ts_info = task_status()
        except Exception:
            ts_info = {}

    region = (
        os.environ.get("BLIZZARD_REGION", "").strip().lower()
        or str(runner_cfg.get("region", DEFAULT_BLIZZARD_REGION)).strip().lower()
        or DEFAULT_BLIZZARD_REGION
    )
    source_mode = "blizzard"
    interval_min = int(runner_cfg.get("interval_minutes", DEFAULT_INTERVAL_MINUTES))

    snap = {
        "exportedAt": int(ref_ts),
        "exportCapBytes": int(max_export_bytes),
        "retentionDays": int(retention_days),
        "dbPath": str(telem["db_path"]),
        "outDir": str(out_dir),
        "dbBytes": int(telem["db_bytes"]),
        "walBytes": int(telem["wal_bytes"]),
        "shmBytes": int(telem["shm_bytes"]),
        "pageSize": int(telem["page_size"]),
        "pageCount": int(telem["page_count"]),
        "freelist": int(telem["freelist"]),
        "journalMode": str(telem["journal_mode"]),
        "localDataDirBytes": int(local_dir_bytes),
        "logBytes": int(log_stats["bytes"]),
        "logPolls": int(log_stats["polls"]),
        "log304": int(log_stats["not_modified"]),
        "logExports": int(log_stats["exports"]),
        "logErrors": int(log_stats["errors"]),
        "taskInstalled": bool(ts_info.get("installed", False)),
        "taskEnabled": bool(ts_info.get("enabled", False)),
        "taskStatus": str(ts_info.get("status", "unknown") or "unknown"),
        "taskRepeat": str(ts_info.get("repeat_every", "") or ""),
        "taskNextRun": str(ts_info.get("next_run_time", "") or ""),
        "region": region,
        "credsSet": bool(creds_info.get("configured", False)),
        "houseMap": ", ".join(house_parts),
        "sourceMode": source_mode,
        "intervalMin": interval_min,
        "totalRuns": int(telem["total_runs"]),
        "blizzRuns": int(telem["blizzard_runs"]),
        "errRuns": int(telem["error_runs"]),
        "lastError": str(telem["last_error"] or ""),
        "lastErrorAt": int(telem["last_error_at"] or 0),
        "tables": list(telem["tables"]),
    }
    if system_overrides:
        for k, v in system_overrides.items():
            if k in snap:
                snap[k] = v
    return snap


def _build_system_lua_payload(
    sys_snap: Dict[str, Any],
    export_bytes: int,
    truncated: bool,
) -> str:
    """Serialize non-secret system telemetry into a pure-ASCII Lua table return."""
    esc = _lua_escape_quoted
    tbl_items = []
    for t in sys_snap.get("tables") or []:
        tbl_items.append(
            "{"
            f'n="{esc(t["name"])}",'
            f'r={int(t["rows"])},'
            f'c={int(t["cols"])},'
            f'f="{esc(t["fields"])}"'
            "}"
        )
    b_val = lambda flag: "true" if flag else "false"
    payload = (
        "return {"
        f"v=1,"
        f'exportedAt={int(sys_snap["exportedAt"])},'
        f"exportBytes={int(export_bytes)},"
        f'exportCapBytes={int(sys_snap["exportCapBytes"])},'
        f"truncated={b_val(truncated)},"
        f'retentionDays={int(sys_snap["retentionDays"])},'
        f'dbPath="{esc(sys_snap["dbPath"])}",'
        f'outDir="{esc(sys_snap["outDir"])}",'
        f'dbBytes={int(sys_snap["dbBytes"])},'
        f'walBytes={int(sys_snap["walBytes"])},'
        f'shmBytes={int(sys_snap["shmBytes"])},'
        f'pageSize={int(sys_snap["pageSize"])},'
        f'pageCount={int(sys_snap["pageCount"])},'
        f'freelist={int(sys_snap["freelist"])},'
        f'journalMode="{esc(sys_snap["journalMode"])}",'
        f'localDataDirBytes={int(sys_snap["localDataDirBytes"])},'
        f'logBytes={int(sys_snap["logBytes"])},'
        f'logPolls={int(sys_snap["logPolls"])},'
        f'log304={int(sys_snap["log304"])},'
        f'logExports={int(sys_snap["logExports"])},'
        f'logErrors={int(sys_snap["logErrors"])},'
        f'taskInstalled={b_val(sys_snap["taskInstalled"])},'
        f'taskEnabled={b_val(sys_snap["taskEnabled"])},'
        f'taskStatus="{esc(sys_snap["taskStatus"])}",'
        f'taskRepeat="{esc(sys_snap["taskRepeat"])}",'
        f'taskNextRun="{esc(sys_snap["taskNextRun"])}",'
        f'region="{esc(sys_snap["region"])}",'
        f'credsSet={b_val(sys_snap["credsSet"])},'
        f'houseMap="{esc(sys_snap["houseMap"])}",'
        f'sourceMode="{esc(sys_snap["sourceMode"])}",'
        f'intervalMin={int(sys_snap["intervalMin"])},'
        f'totalRuns={int(sys_snap["totalRuns"])},'
        f'blizzRuns={int(sys_snap["blizzRuns"])},'
        f'errRuns={int(sys_snap["errRuns"])},'
        f'lastError="{esc(sys_snap["lastError"])}",'
        f'lastErrorAt={int(sys_snap["lastErrorAt"])},'
        f'tables={{{",".join(tbl_items)}}}'
        "}"
    )
    return payload


def export_snapshot_lua(
    db: SnapshotDB,
    out_dir: Path | str = DEFAULT_OUT_DIR,
    catalog_path: Optional[Path | str] = None,
    retention_days: int = RETENTION_DAYS,
    max_export_bytes: int = MAX_EXPORT_BYTES,
    now_ts: Optional[int] = None,
    system_overrides: Optional[Dict[str, Any]] = None,
    strict_catalog: bool = True,
) -> Dict[str, Any]:
    """Generate and atomically write MerchantMaster_Snapshots/SnapshotData.lua."""
    out_path = Path(out_dir)
    ensure_companion_addon_files(out_path)
    target_lua = out_path / "SnapshotData.lua"

    catalog_ids: Set[int] = load_catalog_ids(
        Path(catalog_path) if catalog_path is not None else None,
        strict=strict_catalog,
    )
    ref_ts = int(now_ts) if now_ts is not None else int(time.time())
    target_mode = "blizzard"
    hist_stamp = f"{ref_ts}:{int(retention_days)}"

    # Ensure derived tables (historical + heatmap_cells) are synced for Blizzard economies.
    # Only run on economies that actually store historical snapshots (skip latest-only compare houses).
    sync_econs = sorted(
        set(
            db.get_blizzard_snapshot_economies(
                now_ts=ref_ts, retention_days=retention_days
            )
        )
    )
    for econ in sync_econs:
        if db.get_meta(f"historical_synced:{econ}") != hist_stamp:
            db.recompute_blizzard_historical(
                economy_key=econ,
                now_ts=ref_ts,
                retention_days=retention_days,
            )
        if db.get_meta(f"heatmap_mode:{econ}") != "blizzard":
            db.rebuild_heatmaps(
                economy_key=econ,
                now_ts=ref_ts,
                retention_days=retention_days,
            )

    economies = db.get_economies()
    sys_snap = _collect_system_snapshot(
        db=db,
        out_dir=out_path,
        retention_days=retention_days,
        max_export_bytes=max_export_bytes,
        ref_ts=ref_ts,
        system_overrides=system_overrides,
    )

    header = "-- Auto-generated by MerchantMaster Snapshot Builder. Do not edit.\n"
    if not economies:
        stub_tail = "-- MerchantMaster Snapshots: awaiting first sync\n"
        est_bytes = len(header) + len(stub_tail)
        for _ in range(3):
            sys_line = _wrap_call(
                "SYSTEM",
                "_global",
                _build_system_lua_payload(sys_snap, est_bytes, False),
            )
            est_bytes = len(header) + len(sys_line) + len(stub_tail)
        stub = header + sys_line + stub_tail
        written = atomic_write_ascii(target_lua, stub)
        db.set_meta("last_export_mode", target_mode)
        return {
            "path": str(target_lua),
            "bytes": written,
            "economies": {},
            "truncated": False,
        }

    # Pre-collect per-economy sections; prioritize full-history economies ahead of compare-only realms.
    sync_econs_set = set(sync_econs)
    max_sys_line = _wrap_call(
        "SYSTEM",
        "_global",
        _build_system_lua_payload(
            sys_snap, max(int(max_export_bytes), 99_999_999), False
        ),
    )
    econ_plans: List[Dict[str, Any]] = []
    committed_bytes = len(header) + len(max_sys_line)
    class_map = load_db2_class_map()

    for econ in economies:
        latest_items = db.get_latest_items(econ)
        if not latest_items:
            continue
        updated_at = max(int(r["ts"]) for r in latest_items)
        source_label = db.get_economy_source_label(econ)
        latest_qty_by_id = {int(r["item_id"]): int(r.get("qty", 0) or 0) for r in latest_items}
        is_full_history = (econ in sync_econs_set) or (
            db.get_meta(f"heatmap_mode:{econ}") == "blizzard"
        )

        ordered_latest = _prioritize_catalog_first(
            latest_items,
            catalog_ids,
            id_fn=lambda r: int(r["item_id"]),
            non_cat_key=lambda r: (-int(r.get("qty", 0) or 0), int(r["item_id"])),
        )
        latest_entries = [_format_latest_entry(r, updated_at) for r in ordered_latest]

        if is_full_history:
            chron = db.get_chronological_history(econ, now_ts=ref_ts)
            h24_map = chron["hist24"]
            h24_start = int(chron["start_hour"])
            ordered_h24_ids = _prioritize_catalog_first(
                list(h24_map.keys()),
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -latest_qty_by_id.get(iid, 0),
                    -sum(1 for p in h24_map[iid] if p),
                    iid,
                ),
            )
            hist24_entries = [
                entry
                for iid in ordered_h24_ids
                if (entry := _format_hist24_entry(iid, h24_start, h24_map[iid]))
            ]

            h7d_map = chron["hist7d"]
            h7d_start = int(chron["start_day"])
            ordered_h7d_ids = _prioritize_catalog_first(
                list(h7d_map.keys()),
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -latest_qty_by_id.get(iid, 0),
                    -sum(1 for p in h7d_map[iid] if p),
                    iid,
                ),
            )
            hist7d_entries = [
                entry
                for iid in ordered_h7d_ids
                if (entry := _format_hist7d_entry(iid, h7d_start, h7d_map[iid]))
            ]

            q24_map = chron.get("qty24") or {}
            ordered_q24_ids = _prioritize_catalog_first(
                list(q24_map.keys()),
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -latest_qty_by_id.get(iid, 0),
                    -sum(1 for q in q24_map[iid] if q is not None),
                    iid,
                ),
            )
            qty24_entries = [
                entry
                for iid in ordered_q24_ids
                if (entry := _format_qty24_entry(iid, h24_start, q24_map[iid]))
            ]

            q7d_map = chron.get("qty7d") or {}
            ordered_q7d_ids = _prioritize_catalog_first(
                list(q7d_map.keys()),
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -latest_qty_by_id.get(iid, 0),
                    -sum(1 for q in q7d_map[iid] if q is not None),
                    iid,
                ),
            )
            qty7d_entries = [
                entry
                for iid in ordered_q7d_ids
                if (entry := _format_qty7d_entry(iid, h7d_start, q7d_map[iid]))
            ]

            summaries, heat_cells = db.get_heatmap_summaries_and_cells(econ)
            avail_ids = sorted(set(summaries.keys()) & set(heat_cells.keys()))
            ordered_heat_ids = _prioritize_catalog_first(
                avail_ids,
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -int(summaries[iid]["avg_qty"]),
                    -int(summaries[iid]["total_samples"]),
                    iid,
                ),
            )
            heat24_entries = [_format_heat24_entry(summaries[iid]) for iid in ordered_heat_ids]

            depth_map = db.get_all_item_depths(econ)
            ordered_depth_ids = _prioritize_catalog_first(
                list(depth_map.keys()),
                catalog_ids,
                id_fn=int,
                non_cat_key=lambda iid: (
                    -latest_qty_by_id.get(iid, sum(q for _, q in depth_map[iid])),
                    iid,
                ),
            )
            depth_entries = [
                entry
                for iid in ordered_depth_ids
                if (entry := _format_depth_entry(iid, depth_map[iid]))
            ]

            vel_rows = [
                v for v in db.get_all_item_velocities(econ) if int(v.get("obs_hours", 0)) > 0
            ]
            ordered_vel = _prioritize_catalog_first(
                vel_rows,
                catalog_ids,
                id_fn=lambda v: int(v["item_id"]),
                non_cat_key=lambda v: (
                    -int(v["est_daily_x1000"]),
                    -int(v["raw_7d"]),
                    int(v["item_id"]),
                ),
            )
            velocity_entries = [_format_velocity_entry(v) for v in ordered_vel]
            velocity_obs_hours = db.get_velocity_obs_hours(econ, now_ts=ref_ts)
            velocity_total_hours_x10 = max(
                0, int(round(db.get_velocity_total_hours(econ, now_ts=ref_ts) * 10.0))
            )
        else:
            hist24_entries = []
            hist7d_entries = []
            qty24_entries = []
            qty7d_entries = []
            ordered_heat_ids = []
            heat_cells = {}
            heat24_entries = []
            depth_entries = []
            velocity_entries = []
            velocity_obs_hours = 0
            velocity_total_hours_x10 = 0

        macro_line = ""
        if is_full_history:
            macro_sum = build_macro_summary(
                db.conn,
                economy_key=econ,
                now_ts=ref_ts,
                retention_days=retention_days,
                class_map=class_map,
            )
            if macro_sum is not None:
                macro_line = _wrap_call("MACRO", econ, format_macro_lua_payload(macro_sum))

        # Estimate META line size conservatively (we finalize exact counts after cap).
        meta_placeholder = _wrap_call(
            "META",
            econ,
            (
                f'return {{v=1,updatedAt={updated_at},source="{_lua_escape_quoted(source_label)}",'
                f"windowDays={int(retention_days)},itemCount={len(latest_entries)},"
                f"heatmapCount={len(ordered_heat_ids)},"
                f"hist24Count={len(hist24_entries)},"
                f"hist7dCount={len(hist7d_entries)},"
                f"qty24Count={len(qty24_entries)},"
                f"qty7dCount={len(qty7d_entries)},"
                f"depthCount={len(depth_entries)},"
                f"velocityCount={len(velocity_entries)},"
                f"velocityObsHours={velocity_obs_hours},"
                f"velocityTotalHoursX10={max(velocity_total_hours_x10, 9999)},"
                f"velocityTruncated=false}}"
            ),
        )

        econ_plans.append(
            {
                "econ": econ,
                "is_full_history": is_full_history,
                "emit_economy": False,
                "meta_placeholder": meta_placeholder,
                "updated_at": updated_at,
                "source": source_label,
                "item_count": 0,
                "latest_entries": latest_entries,
                "latest_lines": [],
                "macro_line": macro_line,
                "macro_emitted": False,
                "hist24_entries": hist24_entries,
                "hist24_lines": [],
                "hist24_count": 0,
                "hist7d_entries": hist7d_entries,
                "hist7d_lines": [],
                "hist7d_count": 0,
                "qty24_entries": qty24_entries,
                "qty24_lines": [],
                "qty24_count": 0,
                "qty7d_entries": qty7d_entries,
                "qty7d_lines": [],
                "qty7d_count": 0,
                "heat24_entries": heat24_entries,
                "heat24_lines": [],
                "heat24_count": 0,
                "ordered_heat_ids": ordered_heat_ids,
                "heat_cells": heat_cells,
                "heat7x24_entries": [],
                "depth_entries": depth_entries,
                "velocity_entries": velocity_entries,
                "velocity_obs_hours": velocity_obs_hours,
                "velocity_total_hours_x10": velocity_total_hours_x10,
                "velocity_total_entries": len(velocity_entries),
                "depth_lines": [],
                "depth_count": 0,
                "velocity_lines": [],
                "velocity_count": 0,
                "heat7x24_lines": [],
                "heatmap_count": 0,
            }
        )

    # Allocate byte budget strictly by tier priority with max-min fair sharing across economies:
    # Full-history: META+LATEST -> HIST24 -> HIST7D -> HEAT24 -> DEPTH -> VELOCITY
    # Compare-only: META+LATEST (trimmed before full-history core sections if approaching cap)
    # Full-history: HEAT7X24 (trimmed first if approaching cap)
    truncated = committed_bytes > int(max_export_bytes) and bool(econ_plans)
    remaining_bytes = max(0, int(max_export_bytes) - committed_bytes)
    full_plans = [p for p in econ_plans if p["is_full_history"]]
    compare_plans = [p for p in econ_plans if not p["is_full_history"]]

    tier_specs = (
        (full_plans, "LATEST", "latest_entries", "latest_lines", "item_count", LATEST_CHUNK_SIZE, True),
        (full_plans, "HIST24", "hist24_entries", "hist24_lines", "hist24_count", HIST24_CHUNK_SIZE, False),
        (full_plans, "HIST7D", "hist7d_entries", "hist7d_lines", "hist7d_count", HIST7D_CHUNK_SIZE, False),
        (full_plans, "HEAT24", "heat24_entries", "heat24_lines", "heat24_count", HEAT24_CHUNK_SIZE, False),
        (full_plans, "DEPTH", "depth_entries", "depth_lines", "depth_count", DEPTH_CHUNK_SIZE, False),
        (full_plans, "VELOCITY", "velocity_entries", "velocity_lines", "velocity_count", VELOCITY_CHUNK_SIZE, False),
        (full_plans, "QTY24", "qty24_entries", "qty24_lines", "qty24_count", QTY24_CHUNK_SIZE, False),
        (full_plans, "QTY7D", "qty7d_entries", "qty7d_lines", "qty7d_count", QTY7D_CHUNK_SIZE, False),
        (compare_plans, "LATEST", "latest_entries", "latest_lines", "item_count", LATEST_CHUNK_SIZE, True),
    )
    for tier_plans, tag, e_key, l_key, c_key, chunk_sz, res_meta in tier_specs:
        remaining_bytes, tier_trunc = _pack_tier_fair(
            tier_plans, tag, e_key, l_key, c_key, chunk_sz, remaining_bytes, reserve_meta=res_meta
        )
        if tier_trunc:
            truncated = True
        if res_meta and tag == "LATEST" and tier_plans is full_plans:
            for plan in full_plans:
                m_line = plan.get("macro_line") or ""
                if plan["emit_economy"] and m_line and not plan["macro_emitted"]:
                    if len(m_line) <= remaining_bytes:
                        plan["macro_emitted"] = True
                        remaining_bytes -= len(m_line)
                    else:
                        truncated = True

    if remaining_bytes > 0:
        for plan in full_plans:
            if plan["emit_economy"] and plan["ordered_heat_ids"]:
                heat_cells = plan["heat_cells"]
                plan["heat7x24_entries"] = [
                    _format_heat7x24_entry(iid, cells)
                    for iid in plan["ordered_heat_ids"]
                    if (cells := heat_cells.get(iid))
                ]
        remaining_bytes, h7_trunc = _pack_tier_fair(
            full_plans,
            "HEAT7X24",
            "heat7x24_entries",
            "heat7x24_lines",
            "heatmap_count",
            HEAT7X24_CHUNK_SIZE,
            remaining_bytes,
            reserve_meta=False,
        )
        if h7_trunc:
            truncated = True
    else:
        for plan in full_plans:
            if any(plan["heat_cells"].get(iid) for iid in plan["ordered_heat_ids"]):
                truncated = True
                break

    # Assemble final Lua file: SYSTEM first, then META, LATEST, HIST24, HIST7D, DEPTH, VELOCITY, HEAT24, HEAT7X24 per economy.
    body_parts: List[str] = []
    econ_stats: Dict[str, Dict[str, Any]] = {}
    for plan in econ_plans:
        econ = plan["econ"]
        if plan["emit_economy"]:
            vel_trunc = (
                "true"
                if (plan["velocity_count"] < plan["velocity_total_entries"])
                else "false"
            )
            meta_payload = (
                f'return {{v=1,updatedAt={plan["updated_at"]},'
                f'source="{_lua_escape_quoted(plan["source"])}",'
                f'windowDays={int(retention_days)},'
                f'itemCount={plan["item_count"]},'
                f'heatmapCount={plan["heatmap_count"]},'
                f'hist24Count={plan["hist24_count"]},'
                f'hist7dCount={plan["hist7d_count"]},'
                f'qty24Count={plan["qty24_count"]},'
                f'qty7dCount={plan["qty7d_count"]},'
                f'depthCount={plan["depth_count"]},'
                f'velocityCount={plan["velocity_count"]},'
                f'velocityObsHours={plan["velocity_obs_hours"]},'
                f'velocityTotalHoursX10={plan["velocity_total_hours_x10"]},'
                f'velocityTruncated={vel_trunc}}}'
            )
            body_parts.append(_wrap_call("META", econ, meta_payload))
            body_parts.extend(plan["latest_lines"])
            if plan.get("macro_emitted") and plan.get("macro_line"):
                body_parts.append(plan["macro_line"])
            body_parts.extend(plan["hist24_lines"])
            body_parts.extend(plan["hist7d_lines"])
            body_parts.extend(plan["depth_lines"])
            body_parts.extend(plan["velocity_lines"])
            body_parts.extend(plan["qty24_lines"])
            body_parts.extend(plan["qty7d_lines"])
            body_parts.extend(plan["heat24_lines"])
            body_parts.extend(plan["heat7x24_lines"])
        econ_stats[econ] = {
            "updated_at": plan["updated_at"],
            "source": plan["source"],
            "item_count": plan["item_count"],
            "hist24_count": plan["hist24_count"],
            "hist7d_count": plan["hist7d_count"],
            "qty24_count": plan["qty24_count"],
            "qty7d_count": plan["qty7d_count"],
            "depth_count": plan["depth_count"],
            "velocity_count": plan["velocity_count"],
            "velocity_obs_hours": plan["velocity_obs_hours"],
            "velocity_total_hours_x10": plan["velocity_total_hours_x10"],
            "velocity_truncated": plan["velocity_count"] < plan["velocity_total_entries"],
            "heat24_count": plan["heat24_count"],
            "heatmap_count": plan["heatmap_count"],
        }

    body_text = "".join(body_parts)
    est_bytes = len(header) + len(max_sys_line) + len(body_text)
    sys_line = max_sys_line
    for _ in range(3):
        sys_line = _wrap_call(
            "SYSTEM",
            "_global",
            _build_system_lua_payload(sys_snap, est_bytes, truncated),
        )
        new_est = len(header) + len(sys_line) + len(body_text)
        if new_est == est_bytes:
            break
        est_bytes = new_est
    full_text = header + sys_line + body_text
    written_bytes = atomic_write_ascii(target_lua, full_text)
    db.set_meta("last_export_mode", target_mode)
    return {
        "path": str(target_lua),
        "bytes": written_bytes,
        "economies": econ_stats,
        "truncated": truncated,
    }
