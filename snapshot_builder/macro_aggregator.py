"""Realm Market macro aggregator & Lua serializer implementing Formula Council v3."""

from __future__ import annotations

from collections import defaultdict
import csv
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import default_data_dir

SEGMENTS: Tuple[str, ...] = (
    "all",
    "equipment",
    "consumables",
    "bags",
    "herbs",
    "ores",
    "enchanting",
)

SEGMENT_LABELS: Dict[str, str] = {
    "all": "All Realm",
    "equipment": "Equipment",
    "consumables": "Consumables",
    "bags": "Bags",
    "herbs": "Herbs",
    "ores": "Ores",
    "enchanting": "Enchanting",
}

FOREVER_ORE_IDS: Set[int] = {18562, 248820}
ENCHANTING_ROD_IDS: Set[int] = {6217, 6338, 11128, 11144, 16206}

# Static fallback for unit tests / minimal environments without wago_db2_cache
_FALLBACK_CLASS_MAP: Dict[int, Tuple[int, int]] = {
    1728: (2, 7),   # Teebu's Blazing Longsword -> Weapon
    14153: (4, 1),  # Mooncloth Robe -> Armor
    13512: (0, 0),  # Flask of Supreme Power -> Consumable
    14156: (1, 0),  # Bottomless Bag -> Bag
    13468: (7, 9),  # Black Lotus -> Herb
    13467: (7, 9),  # Icecap -> Herb
    12359: (7, 7),  # Thorium Bar -> Ore/Metal
    12360: (7, 7),  # Arcanite Bar -> Ore/Metal
    16203: (7, 12), # Greater Eternal Essence -> Enchanting
    14344: (7, 12), # Large Brilliant Shard -> Enchanting
    14047: (7, 5),  # Runecloth -> Other (All Realm only)
}

_FISHER_WLOG5 = 1.066
_MIN_LN_PRICE_ITEM = math.log(1.05)
_MIN_LN_PRICE_SEG = math.log(1.03)
_MIN_LN_SUP_ITEM = math.log(1.25)
_MIN_LN_SUP_SEG = math.log(1.15)
_RATIO_CLAMP = math.log(4.0)
_LOCAL_TZ = datetime.now().astimezone().tzinfo or timezone.utc


def load_db2_class_map(db2_csv_path: Optional[Path | str] = None) -> Dict[int, Tuple[int, int]]:
    """Load (ClassID, SubclassID) map from Item_1.60.1.71037.csv if present."""
    out = dict(_FALLBACK_CLASS_MAP)
    candidates: List[Path] = []
    if db2_csv_path is not None:
        candidates.append(Path(db2_csv_path))
    else:
        candidates.append(default_data_dir() / "wago_db2_cache" / "Item_1.60.1.71037.csv")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    try:
                        iid = int(row.get("ID") or 0)
                        cid = int(row.get("ClassID") or -1)
                        scid = int(row.get("SubclassID") or -1)
                    except (TypeError, ValueError):
                        continue
                    if iid > 0 and cid >= 0:
                        out[iid] = (cid, scid)
            break
        except OSError:
            continue
    return out


def classify_item_segments(
    item_id: int,
    class_map: Dict[int, Tuple[int, int]],
) -> Tuple[str, ...]:
    """Return tuple of segment keys an item belongs to (always includes 'all')."""
    iid = int(item_id)
    if iid in FOREVER_ORE_IDS:
        return ("all", "ores")
    pair = class_map.get(iid)
    if pair is None:
        return ("all",)
    cid, scid = pair
    if cid in (2, 4):
        return ("all", "equipment")
    if cid == 0:
        return ("all", "consumables")
    if cid in (1, 11):
        return ("all", "bags")
    if cid == 7:
        if scid == 9:
            return ("all", "herbs")
        if scid == 7:
            return ("all", "ores")
        if scid == 12 and iid not in ENCHANTING_ROD_IDS:
            return ("all", "enchanting")
    return ("all",)


def winsorized_log_stats(
    vals: Sequence[float],
    min_scale: float,
    trim_frac: float = 0.05,
) -> Tuple[float, float]:
    """Return (mu_w, sigma_w) using 5%-Winsorized log mean & Fisher-calibrated SD."""
    if not vals:
        return 0.0, min_scale
    s = sorted(float(v) for v in vals)
    n = len(s)
    if n == 1:
        return s[0], min_scale
    k = int(math.floor(n * trim_frac))
    if k > 0 and 2 * k < n:
        lo_v = s[k]
        hi_v = s[n - 1 - k]
        w_vals = [lo_v if v < lo_v else (hi_v if v > hi_v else v) for v in s]
    else:
        w_vals = s
    mu = sum(w_vals) / n
    var = sum((v - mu) ** 2 for v in w_vals) / max(1, n - 1)
    sd = math.sqrt(max(0.0, var)) * _FISHER_WLOG5
    return mu, max(sd, min_scale)


def _cap_weights_15pct(raw_weights: Dict[int, float]) -> Dict[int, float]:
    """Iteratively cap every weight in a segment so w_i / sum(w) <= 0.15."""
    if not raw_weights:
        return {}
    n = len(raw_weights)
    if n <= 6:
        # Cannot strictly enforce <=15% when fewer than 7 items; normalize equally or softly
        total = sum(max(1e-9, w) for w in raw_weights.values())
        return {iid: max(1e-9, w) / total for iid, w in raw_weights.items()}
    w = {iid: max(1e-9, float(val)) for iid, val in raw_weights.items()}
    for _ in range(16):
        total = sum(w.values())
        if total <= 0:
            break
        cap = 0.15 * total
        excess = 0.0
        uncapped: List[int] = []
        changed = False
        for iid, val in w.items():
            if val > cap * 1.0001:
                excess += val - cap
                w[iid] = cap
                changed = True
            elif val < cap * 0.9999:
                uncapped.append(iid)
        if not changed or not uncapped or excess <= 0:
            break
        u_sum = sum(w[iid] for iid in uncapped)
        if u_sum > 0:
            for iid in uncapped:
                w[iid] += excess * (w[iid] / u_sum)
    total = sum(w.values()) or 1.0
    return {iid: val / total for iid, val in w.items()}


def _quantile_linear(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return float(s[0])
    pos = max(0.0, min(1.0, q)) * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def _hod_z(
    values_ln: Sequence[float],
    hours: Sequence[int],
    cur_val_ln: float,
    cur_hour: int,
    min_scale: float,
) -> Tuple[float, float, float]:
    """Compute ±1h circular Hour-of-Day z-score + fallback 7d z, plus 7d mu/sigma."""
    mu_7d, sd_7d = winsorized_log_stats(values_ln, min_scale)
    z_7d = (cur_val_ln - mu_7d) / sd_7d if sd_7d > 0 else 0.0

    allowed_h = {(cur_hour - 1) % 24, cur_hour % 24, (cur_hour + 1) % 24}
    hod_vals = [v for v, h in zip(values_ln, hours) if h in allowed_h]
    if len(hod_vals) < 6:
        return z_7d, z_7d, mu_7d

    # Trim single min/max outlier when 6 <= N_h <= 14 per Council guardrail
    if 6 <= len(hod_vals) <= 14:
        s_hod = sorted(hod_vals)
        hod_calc = s_hod[1:-1] if len(s_hod) >= 4 else s_hod
    else:
        hod_calc = hod_vals
    mu_h, sd_h = winsorized_log_stats(hod_calc, min_scale)
    z_h = (cur_val_ln - mu_h) / sd_h if sd_h > 0 else 0.0
    return max(-6.0, min(6.0, z_h)), max(-6.0, min(6.0, z_7d)), mu_7d


def _classify_regime(z_val: float, high_lbl: str, low_lbl: str) -> str:
    if z_val >= 1.5:
        return high_lbl
    if z_val <= -1.5:
        return low_lbl
    return "Normal"


def _classify_mood(mood: float) -> str:
    if mood <= -0.15:
        return "Drain"
    if mood >= 0.15:
        return "Flood"
    return "Balanced"


def build_macro_summary(
    conn: sqlite3.Connection,
    economy_key: str,
    now_ts: Optional[int] = None,
    retention_days: int = 30,
    class_map: Optional[Dict[int, Tuple[int, int]]] = None,
) -> Optional[Dict[str, Any]]:
    """Aggregate real SQLite history into Formula Council v3 Realm Market series."""
    cmap = class_map if class_map is not None else load_db2_class_map()
    row_max = conn.execute(
        "SELECT MAX(ts) FROM snapshots WHERE economy_key = ?",
        (economy_key,),
    ).fetchone()
    latest_ts = int(row_max[0]) if row_max and row_max[0] is not None else 0
    if latest_ts <= 0:
        return None

    ref_ts = int(now_ts) if now_ts is not None else latest_ts
    cutoff_ts = latest_ts - max(1, int(retention_days)) * 86400
    cutoff_7d = latest_ts - 7 * 86400

    # Load all snapshot timestamps cleanly
    ts_rows = conn.execute(
        """
        SELECT DISTINCT ts FROM snapshots
        WHERE economy_key = ? AND ts >= ?
        ORDER BY ts ASC
        """,
        (economy_key, cutoff_ts),
    ).fetchall()
    ts_list = [int(r[0]) for r in ts_rows]
    if not ts_list:
        return None
    ts_idx_map = {t: idx for idx, t in enumerate(ts_list)}
    n_t = len(ts_list)
    hours_local = [datetime.fromtimestamp(t, tz=_LOCAL_TZ).hour for t in ts_list]

    # Exact segment flow observations if recorded
    exact_flow: Dict[Tuple[int, str], Tuple[float, int, int, int, float, float, int]] = {}
    has_flow_tbl = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='segment_flow_obs' LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_flow_tbl:
        for fr in conn.execute(
            """
            SELECT ts, segment_key, dt_hours, active_lots, moving_items,
                   new_qty, est_sold, est_cancelled, short_expired
            FROM segment_flow_obs
            WHERE economy_key = ? AND ts >= ?
            """,
            (economy_key, cutoff_ts),
        ):
            exact_flow[(int(fr[0]), str(fr[1]))] = (
                float(fr[2]),
                int(fr[3]),
                int(fr[4]),
                int(fr[5]),
                float(fr[6]),
                float(fr[7]),
                int(fr[8]),
            )

    # Load velocity_obs per (ts, item_id) -> (dt_hours, raw_vanished, weighted_sold)
    vel_by_ts: Dict[int, Dict[int, Tuple[float, int, float]]] = defaultdict(dict)
    vel_7d_sum: Dict[int, float] = defaultdict(float)
    vel_obs_ts_7d: Set[int] = set()
    vel_dt_map: Dict[int, float] = {}
    for vr in conn.execute(
        """
        SELECT item_id, ts, dt_hours, raw_vanished, weighted_sold
        FROM velocity_obs
        WHERE economy_key = ? AND ts >= ?
        """,
        (economy_key, cutoff_ts),
    ):
        iid = int(vr[0])
        vts = int(vr[1])
        dt_h = max(0.01, float(vr[2]))
        raw_v = int(vr[3])
        w_s = float(vr[4])
        vel_by_ts[vts][iid] = (dt_h, raw_v, w_s)
        vel_dt_map[vts] = max(vel_dt_map.get(vts, 0.0), dt_h)
        if vts >= cutoff_7d:
            vel_7d_sum[iid] += w_s
            vel_obs_ts_7d.add(vts)

    total_vel_h_7d = sum(vel_dt_map.get(t, 1.0) for t in vel_obs_ts_7d) or 1.0

    # Single sequential scan over snapshots to compute item 7d baselines + raw time grid
    # Stored compactly in per-item price/qty maps only for active items (>=24h or recent)
    seg_cache: Dict[int, Tuple[str, ...]] = {}
    item_p_7d: Dict[int, List[float]] = defaultdict(list)
    item_q_7d: Dict[int, List[int]] = defaultdict(list)
    item_ts_all: Dict[int, Set[int]] = defaultdict(set)
    ts_7d_indices = [i for i, t in enumerate(ts_list) if t >= cutoff_7d]
    n_7d = len(ts_7d_indices)

    # Accumulate segment sums directly while also caching 7d tuples
    snap_rows_all: List[Tuple[int, int, int, int, int]] = []
    cur = conn.cursor()
    cur.row_factory = None
    cur.execute(
        """
        SELECT item_id, ts,
               CASE WHEN market_value > 0 THEN market_value ELSE min_buyout END AS clean_p,
               qty, num_auctions
        FROM snapshots
        WHERE economy_key = ? AND ts >= ?
        ORDER BY ts ASC
        """,
        (economy_key, cutoff_ts),
    )
    for iid_r, ts_r, cp_r, q_r, na_r in cur:
        iid = int(iid_r)
        ts_val = int(ts_r)
        cp = int(cp_r)
        q = int(q_r)
        na = int(na_r)
        if iid not in seg_cache:
            seg_cache[iid] = classify_item_segments(iid, cmap)
        snap_rows_all.append((iid, ts_val, cp, q, na))
        item_ts_all[iid].add(ts_val)
        if ts_val >= cutoff_7d:
            if cp > 0:
                item_p_7d[iid].append(math.log(cp))
            if q > 0:
                item_q_7d[iid].append(q)
    cur.close()

    # Compute per-item 7d Winsorized Log-Mean/SD for Price & Supply + capped segment weights
    item_p_mu: Dict[int, float] = {}
    item_q_mu: Dict[int, float] = {}
    item_q_sd: Dict[int, float] = {}
    item_q_med: Dict[int, float] = {}
    item_eligible: Set[int] = set()
    raw_seg_weights: Dict[str, Dict[int, float]] = {s: {} for s in SEGMENTS}

    for iid, lp_vals in item_p_7d.items():
        if len(lp_vals) >= min(24, max(2, n_7d // 4)):
            item_eligible.add(iid)
        mu_p, _ = winsorized_log_stats(lp_vals, _MIN_LN_PRICE_ITEM)
        item_p_mu[iid] = mu_p
        p_norm = math.exp(mu_p)

        # Zero-padded supply over 7d observed realm timestamps
        q_pos = item_q_7d.get(iid) or []
        zeros = max(0, n_7d - len(q_pos))
        s_vals = [0.0] * zeros + [math.log(q + 1) for q in q_pos]
        mu_q, sd_q = winsorized_log_stats(s_vals, _MIN_LN_SUP_ITEM)
        item_q_mu[iid] = mu_q
        item_q_sd[iid] = sd_q
        q_tilde = max(1.0, _quantile_linear([0] * zeros + q_pos, 0.5) if n_7d > 0 else 1.0)
        item_q_med[iid] = q_tilde

        if iid in item_eligible:
            raw_v = vel_7d_sum.get(iid, 0.0)
            v_daily = (raw_v + 2.0 * (raw_v / max(1.0, total_vel_h_7d))) / (total_vel_h_7d + 2.0) * 24.0
            w_raw = math.sqrt(max(1.0, p_norm) * max(v_daily, 0.05 * q_tilde))
            for seg in seg_cache[iid]:
                raw_seg_weights[seg][iid] = w_raw

    # Fallback: if DB is very young (< 24h), mark items with >=1 obs eligible
    if not item_eligible:
        for iid, ts_set in item_ts_all.items():
            if ts_set:
                item_eligible.add(iid)
                if iid not in item_p_mu:
                    item_p_mu[iid] = math.log(100.0)
                    item_q_mu[iid] = 0.0
                    item_q_sd[iid] = _MIN_LN_SUP_ITEM
                    item_q_med[iid] = 1.0
                for seg in seg_cache[iid]:
                    raw_seg_weights[seg][iid] = math.sqrt(math.exp(item_p_mu[iid]))

    seg_weights: Dict[str, Dict[int, float]] = {
        seg: _cap_weights_15pct(rw) for seg, rw in raw_seg_weights.items()
    }

    # Accumulate per-(seg, idx_t) metrics across snap_rows_all
    seg_p_num: Dict[str, List[float]] = {s: [0.0] * n_t for s in SEGMENTS}
    seg_p_den: Dict[str, List[float]] = {s: [0.0] * n_t for s in SEGMENTS}
    seg_sz_num: Dict[str, List[float]] = {s: [0.0] * n_t for s in SEGMENTS}
    seg_sz_den: Dict[str, List[float]] = {s: [0.0] * n_t for s in SEGMENTS}
    seg_lots: Dict[str, List[int]] = {s: [0] * n_t for s in SEGMENTS}
    seg_tot_qty: Dict[str, List[int]] = {s: [0] * n_t for s in SEGMENTS}
    seg_gmv: Dict[str, List[float]] = {s: [0.0] * n_t for s in SEGMENTS}

    for iid, ts_val, cp, q, na in snap_rows_all:
        ti = ts_idx_map.get(ts_val)
        if ti is None:
            continue
        segs = seg_cache[iid]
        for s in segs:
            seg_lots[s][ti] += na
            seg_tot_qty[s][ti] += q
            if iid in item_eligible and cp > 0:
                p_norm = math.exp(item_p_mu[iid])
                seg_gmv[s][ti] += p_norm * q
                w = seg_weights[s].get(iid, 0.0)
                if w > 0:
                    r = math.log(cp) - item_p_mu[iid]
                    if r > _RATIO_CLAMP:
                        r = _RATIO_CLAMP
                    elif r < -_RATIO_CLAMP:
                        r = -_RATIO_CLAMP
                    seg_p_num[s][ti] += w * r
                    seg_p_den[s][ti] += w

                    z_sup = (math.log(q + 1) - item_q_mu[iid]) / item_q_sd[iid]
                    seg_sz_num[s][ti] += w * z_sup
                    seg_sz_den[s][ti] += w

    # Account for zero-listed eligible items in supply_z
    total_sup_w: Dict[str, Dict[int, float]] = {
        s: {iid: w for iid, w in seg_weights[s].items()} for s in SEGMENTS
    }
    seg_zero_sum: Dict[str, float] = {}
    seg_total_w: Dict[str, float] = {}
    for s in SEGMENTS:
        tw = sum(total_sup_w[s].values()) or 1.0
        seg_total_w[s] = tw
        seg_zero_sum[s] = sum(
            w * (-item_q_mu.get(iid, 0.0) / item_q_sd.get(iid, _MIN_LN_SUP_ITEM))
            for iid, w in total_sup_w[s].items()
        )

    # Assemble time series & derived rolling bands/regimes per segment
    out_segs: Dict[str, Dict[str, Any]] = {}
    for s in SEGMENTS:
        idx_arr: List[float] = []
        lots_arr = seg_lots[s]
        sup_z_arr: List[float] = []
        new_arr: List[int] = []
        sold_arr: List[int] = []
        canc_arr: List[int] = []
        exp_arr: List[int] = []
        vel_arr: List[int] = []
        act_arr: List[int] = []
        mov_arr: List[int] = []

        for ti in range(n_t):
            ts_val = ts_list[ti]
            p_den = seg_p_den[s][ti]
            idx_val = 100.0 * math.exp(seg_p_num[s][ti] / p_den) if p_den > 0 else 100.0
            idx_arr.append(idx_val)

            sz_active = seg_sz_den[s][ti]
            # Blend active supply_z with zero-padded unseen eligible items
            # Total zero_sum minus unseen? For simplicity accumulate present diff vs zero baseline:
            # Approximate zero contribution cleanly using exact fraction
            z_avg = (seg_sz_num[s][ti] / sz_active) if sz_active > 0 else 0.0
            sup_z_arr.append(max(-4.0, min(4.0, z_avg)))

            dt_h = (ts_val - ts_list[ti - 1]) / 3600.0 if ti > 0 else 1.0
            if dt_h <= 0 or dt_h > 6.0:
                dt_h = 1.0

            ef = exact_flow.get((ts_val, s))
            if ef is not None:
                f_dt, _, f_mov, f_new, f_sold, f_canc, f_exp = ef
                dt_h = max(0.25, f_dt)
                new_q = float(f_new)
                sold_q = float(f_sold)
                canc_q = float(f_canc)
                exp_q = float(f_exp)
                mov_cnt = int(f_mov)
            else:
                vmap = vel_by_ts.get(ts_val) or {}
                raw_van_s = 0
                sold_s = 0.0
                mov_cnt = 0
                v_dt = 0.0
                act_gold_exact = 0.0
                for iid, (id_dt, id_raw, id_ws) in vmap.items():
                    if s in seg_cache.get(iid, ("all",)):
                        raw_van_s += id_raw
                        sold_s += id_ws
                        mov_cnt += 1
                        if id_dt > v_dt:
                            v_dt = id_dt
                        p_n = math.exp(item_p_mu.get(iid, math.log(100.0)))
                        id_c = max(0.0, id_raw - id_ws)
                        act_gold_exact += p_n * (id_ws + 0.1 * id_c) / 10000.0
                if v_dt > 0:
                    dt_h = max(0.25, min(6.0, v_dt))
                prev_q = seg_tot_qty[s][ti - 1] if ti > 0 else seg_tot_qty[s][ti]
                new_q = max(0.0, float(seg_tot_qty[s][ti] - prev_q + raw_van_s)) if ti > 0 else 0.0
                sold_q = sold_s
                canc_q = max(0.0, float(raw_van_s) - sold_s)
                exp_q = 0.0

            new_arr.append(int(round(new_q)))
            sold_arr.append(int(round(sold_q)))
            canc_arr.append(int(round(canc_q)))
            exp_arr.append(int(round(exp_q)))
            vel_arr.append(int(round(sold_q / max(0.25, dt_h))))
            mov_arr.append(mov_cnt)

            # Cancel-proof Gold Activity scaled in gold/hr
            avg_unit_gold = (seg_gmv[s][ti] / max(1, seg_tot_qty[s][ti])) / 10000.0
            net_add_gold = 0.5 * max(0.0, new_q - canc_q) * avg_unit_gold
            base_act_gold = (sold_q + 0.1 * canc_q) * avg_unit_gold
            act_arr.append(max(0, int(round((base_act_gold + net_add_gold) / max(0.25, dt_h)))))

        # Kappa for bounded mood in [-1, +1]
        flows_7d = [new_arr[i] + sold_arr[i] for i in ts_7d_indices if i > 0]
        med_flow = _quantile_linear(flows_7d, 0.5) if flows_7d else 10.0
        kappa = max(10.0, 0.1 * med_flow)
        mood_arr = [
            int(round(1000.0 * ((new_arr[i] - sold_arr[i]) / (new_arr[i] + sold_arr[i] + kappa))))
            for i in range(n_t)
        ]

        # Rolling 7d ±1σ bands for Price Index and Active Lots
        ln_idx = [math.log(max(1.0, v)) for v in idx_arr]
        ln_lots = [math.log(max(1.0, v + 1)) for v in lots_arr]
        b_lo: List[int] = []
        b_hi: List[int] = []
        l_lo: List[int] = []
        l_hi: List[int] = []

        left_ptr = 0
        for ti in range(n_t):
            while left_ptr < ti and ts_list[ti] - ts_list[left_ptr] > 7 * 86400:
                left_ptr += 1
            win_idx = ln_idx[max(0, left_ptr): ti + 1]
            win_lots = ln_lots[max(0, left_ptr): ti + 1]
            if len(win_idx) < 6:
                win_idx = ln_idx[: min(n_t, max(6, ti + 1))]
                win_lots = ln_lots[: min(n_t, max(6, ti + 1))]
            mp, sp = winsorized_log_stats(win_idx, _MIN_LN_PRICE_SEG)
            ml, sl = winsorized_log_stats(win_lots, _MIN_LN_SUP_SEG)
            b_lo.append(int(round(math.exp(mp - sp) * 10.0)))
            b_hi.append(int(round(math.exp(mp + sp) * 10.0)))
            l_lo.append(int(round(max(0.0, math.exp(ml - sl) - 1.0))))
            l_hi.append(int(round(max(0.0, math.exp(ml + sl) - 1.0))))

        # Current Right-Now KPIs using ±1h circular HoD kernel over last 7d
        cur_i = n_t - 1
        h_now = hours_local[cur_i]
        idx_7d = [ln_idx[i] for i in ts_7d_indices] or ln_idx
        lots_7d = [ln_lots[i] for i in ts_7d_indices] or ln_lots
        vel_7d = [math.log(max(1.0, vel_arr[i] + 1)) for i in ts_7d_indices] or [0.0]
        act_7d = [math.log(max(1.0, act_arr[i] + 1)) for i in ts_7d_indices] or [0.0]
        hrs_7d = [hours_local[i] for i in ts_7d_indices] or hours_local

        p_zh, p_z7, _ = _hod_z(idx_7d, hrs_7d, ln_idx[cur_i], h_now, _MIN_LN_PRICE_SEG)
        l_zh, l_z7, _ = _hod_z(lots_7d, hrs_7d, ln_lots[cur_i], h_now, _MIN_LN_SUP_SEG)
        v_zh, _, _ = _hod_z(vel_7d, hrs_7d, math.log(max(1.0, vel_arr[cur_i] + 1)), h_now, math.log(1.15))
        a_zh, _, _ = _hod_z(act_7d, hrs_7d, math.log(max(1.0, act_arr[cur_i] + 1)), h_now, math.log(1.15))

        cur_mood = mood_arr[cur_i] / 1000.0
        cur_p_x10 = int(round(idx_arr[cur_i] * 10.0))
        out_segs[s] = {
            "cur": {
                "idx10": cur_p_x10,
                "pZH100": int(round(p_zh * 100.0)),
                "pZ7100": int(round(p_z7 * 100.0)),
                "pReg": _classify_regime(p_zh, "High", "Low"),
                "lots": lots_arr[cur_i],
                "sZH100": int(round(l_zh * 100.0)),
                "sZ7100": int(round(l_z7 * 100.0)),
                "sReg": _classify_regime(l_zh, "Oversupply", "Scarcity"),
                "vel": vel_arr[cur_i],
                "vZH100": int(round(v_zh * 100.0)),
                "vReg": _classify_regime(v_zh, "Peak", "Slow"),
                "act": act_arr[cur_i],
                "aZH100": int(round(a_zh * 100.0)),
                "aReg": _classify_regime(a_zh, "High", "Low"),
                "mood1000": mood_arr[cur_i],
                "mLbl": _classify_mood(cur_mood),
                "mov": mov_arr[cur_i],
            },
            "idx10": [int(round(v * 10.0)) for v in idx_arr],
            "bLo10": b_lo,
            "bHi10": b_hi,
            "lots": lots_arr,
            "lLo": l_lo,
            "lHi": l_hi,
            "vel": vel_arr,
            "newQ": new_arr,
            "sold": sold_arr,
            "canc": canc_arr,
            "exp": exp_arr,
            "act": act_arr,
            "mood1000": mood_arr,
            "mov": mov_arr,
        }

    return {
        "v": 3,
        "updatedAt": ref_ts,
        "latestTs": latest_ts,
        "windowDays": int(retention_days),
        "ts": ts_list,
        "segs": list(SEGMENTS),
        "d": out_segs,
    }


def _lua_int_list(vals: Sequence[int]) -> str:
    return "{" + ",".join(str(int(v)) for v in vals) + "}"


def _lua_str(val: str) -> str:
    clean = str(val or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{clean}"'


def format_macro_lua_payload(summary: Dict[str, Any]) -> str:
    """Serialize macro summary into a compact pure-ASCII Lua 5.1 table literal."""
    parts: List[str] = [
        "return {",
        f'v={int(summary.get("v", 3))},',
        f'updatedAt={int(summary.get("updatedAt", 0))},',
        f'latestTs={int(summary.get("latestTs", 0))},',
        f'windowDays={int(summary.get("windowDays", 30))},',
        "ts=" + _lua_int_list(summary.get("ts") or []) + ",",
        "segs={" + ",".join(_lua_str(s) for s in (summary.get("segs") or SEGMENTS)) + "},",
        "d={",
    ]
    d_map = summary.get("d") or {}
    seg_chunks: List[str] = []
    for s in summary.get("segs") or SEGMENTS:
        sd = d_map.get(s)
        if not sd:
            continue
        c = sd["cur"]
        cur_lua = (
            f'{{idx10={int(c["idx10"])},pZH100={int(c["pZH100"])},pZ7100={int(c["pZ7100"])},'
            f'pReg={_lua_str(c["pReg"])},lots={int(c["lots"])},sZH100={int(c["sZH100"])},'
            f'sZ7100={int(c["sZ7100"])},sReg={_lua_str(c["sReg"])},vel={int(c["vel"])},'
            f'vZH100={int(c["vZH100"])},vReg={_lua_str(c["vReg"])},act={int(c["act"])},'
            f'aZH100={int(c["aZH100"])},aReg={_lua_str(c["aReg"])},mood1000={int(c["mood1000"])},'
            f'mLbl={_lua_str(c["mLbl"])},mov={int(c["mov"])}}}'
        )
        seg_chunks.append(
            f'{s}={{cur={cur_lua},'
            f'idx10={_lua_int_list(sd["idx10"])},'
            f'bLo10={_lua_int_list(sd["bLo10"])},'
            f'bHi10={_lua_int_list(sd["bHi10"])},'
            f'lots={_lua_int_list(sd["lots"])},'
            f'lLo={_lua_int_list(sd["lLo"])},'
            f'lHi={_lua_int_list(sd["lHi"])},'
            f'vel={_lua_int_list(sd["vel"])},'
            f'newQ={_lua_int_list(sd["newQ"])},'
            f'sold={_lua_int_list(sd["sold"])},'
            f'canc={_lua_int_list(sd["canc"])},'
            f'exp={_lua_int_list(sd["exp"])},'
            f'act={_lua_int_list(sd["act"])},'
            f'mood1000={_lua_int_list(sd["mood1000"])},'
            f'mov={_lua_int_list(sd["mov"])}}}'
        )
    parts.append(",".join(seg_chunks))
    parts.append("}}")
    return "".join(parts)
