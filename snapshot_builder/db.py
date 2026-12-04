"""SQLite storage, 30-day retention pruning, and 7x24 heatmap aggregation."""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, tzinfo
from itertools import chain
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .config import RETENTION_DAYS

MAX_DEPTH_TIERS = 6
VELOCITY_MIN_DT_HOURS = 0.25
VELOCITY_MAX_DT_HOURS = 6.0
VELOCITY_MEDIUM_MAX_DT_HOURS = 0.5
VELOCITY_WINDOW_DAYS = 7
VELOCITY_CANCEL_REPOST_WEIGHT = 0.05
VELOCITY_SINGLE_TIER_CLEAR_WEIGHT = 0.85
_CANONICAL_TIME_LEFT = frozenset(("SHORT", "MEDIUM", "LONG", "VERY_LONG"))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    economy_key   TEXT NOT NULL,
    item_id       INTEGER NOT NULL,
    ts            INTEGER NOT NULL,
    dow           INTEGER NOT NULL,
    hour          INTEGER NOT NULL,
    source        TEXT NOT NULL,
    min_buyout    INTEGER NOT NULL DEFAULT 0,
    market_value  INTEGER NOT NULL DEFAULT 0,
    historical    INTEGER NOT NULL DEFAULT 0,
    recent_value  INTEGER NOT NULL DEFAULT 0,
    qty           INTEGER NOT NULL DEFAULT 0,
    num_auctions  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (economy_key, item_id, ts, source)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_econ_ts
    ON snapshots(economy_key, ts);

CREATE INDEX IF NOT EXISTS idx_snapshots_ts
    ON snapshots(ts);

CREATE INDEX IF NOT EXISTS idx_snapshots_econ_item_slot
    ON snapshots(economy_key, item_id, dow, hour);

CREATE TABLE IF NOT EXISTS heatmap_cells (
    economy_key   TEXT NOT NULL,
    item_id       INTEGER NOT NULL,
    dow           INTEGER NOT NULL,
    hour          INTEGER NOT NULL,
    avg_price     INTEGER NOT NULL,
    min_price     INTEGER NOT NULL,
    avg_qty       INTEGER NOT NULL,
    sample_count  INTEGER NOT NULL,
    PRIMARY KEY (economy_key, item_id, dow, hour)
);

CREATE TABLE IF NOT EXISTS item_latest (
    economy_key   TEXT NOT NULL,
    item_id       INTEGER NOT NULL,
    ts            INTEGER NOT NULL,
    source        TEXT NOT NULL,
    min_buyout    INTEGER NOT NULL DEFAULT 0,
    market_value  INTEGER NOT NULL DEFAULT 0,
    historical    INTEGER NOT NULL DEFAULT 0,
    recent_value  INTEGER NOT NULL DEFAULT 0,
    qty           INTEGER NOT NULL DEFAULT 0,
    num_auctions  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (economy_key, item_id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at     INTEGER NOT NULL,
    finished_at    INTEGER NOT NULL,
    source         TEXT NOT NULL,
    economy_key    TEXT NOT NULL,
    snapshot_ts    INTEGER NOT NULL,
    items_ingested INTEGER NOT NULL,
    status         TEXT NOT NULL,
    message        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sync_runs_lookup
    ON sync_runs(economy_key, source, snapshot_ts, status);

CREATE TABLE IF NOT EXISTS http_cache (
    url           TEXT PRIMARY KEY,
    last_modified TEXT,
    etag          TEXT,
    updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS item_depth (
    economy_key   TEXT NOT NULL,
    item_id       INTEGER NOT NULL,
    ts            INTEGER NOT NULL,
    tiers_json    TEXT NOT NULL,
    PRIMARY KEY (economy_key, item_id)
);

CREATE TABLE IF NOT EXISTS prev_blizzard_lots (
    economy_key   TEXT NOT NULL,
    auction_id    INTEGER NOT NULL,
    item_id       INTEGER NOT NULL,
    unit_price    INTEGER NOT NULL,
    qty           INTEGER NOT NULL,
    time_left     TEXT NOT NULL,
    ts            INTEGER NOT NULL,
    PRIMARY KEY (economy_key, auction_id)
);

CREATE TABLE IF NOT EXISTS velocity_obs (
    economy_key   TEXT NOT NULL,
    item_id       INTEGER NOT NULL,
    ts            INTEGER NOT NULL,
    dt_hours      REAL NOT NULL,
    raw_vanished  INTEGER NOT NULL,
    weighted_sold REAL NOT NULL,
    floor_dir     INTEGER NOT NULL,
    PRIMARY KEY (economy_key, item_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_velocity_obs_econ_ts
    ON velocity_obs(economy_key, ts);

CREATE INDEX IF NOT EXISTS idx_velocity_obs_ts
    ON velocity_obs(ts);

CREATE TABLE IF NOT EXISTS item_velocity (
    economy_key     TEXT NOT NULL,
    item_id         INTEGER NOT NULL,
    est_daily_x1000 INTEGER NOT NULL,
    obs_hours       INTEGER NOT NULL,
    confidence      INTEGER NOT NULL,
    raw_7d          INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    PRIMARY KEY (economy_key, item_id)
);

CREATE TABLE IF NOT EXISTS velocity_windows (
    economy_key   TEXT NOT NULL,
    ts            INTEGER NOT NULL,
    dt_hours      REAL NOT NULL,
    PRIMARY KEY (economy_key, ts)
);

CREATE TABLE IF NOT EXISTS segment_flow_obs (
    economy_key   TEXT NOT NULL,
    ts            INTEGER NOT NULL,
    segment_key   TEXT NOT NULL,
    dt_hours      REAL NOT NULL,
    active_lots   INTEGER NOT NULL DEFAULT 0,
    moving_items  INTEGER NOT NULL DEFAULT 0,
    new_qty       INTEGER NOT NULL DEFAULT 0,
    est_sold      REAL NOT NULL DEFAULT 0.0,
    est_cancelled REAL NOT NULL DEFAULT 0.0,
    short_expired INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (economy_key, ts, segment_key)
);

CREATE INDEX IF NOT EXISTS idx_segment_flow_obs_econ_ts
    ON segment_flow_obs(economy_key, ts);

CREATE TABLE IF NOT EXISTS builder_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS github_sync_packages (
    package_key TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    day_utc     TEXT NOT NULL,
    hour_utc    TEXT NOT NULL DEFAULT '',
    sha256      TEXT NOT NULL,
    rows_count  INTEGER NOT NULL DEFAULT 0,
    bytes       INTEGER NOT NULL DEFAULT 0,
    synced_at   INTEGER NOT NULL
);
"""


def ts_to_dow_hour(ts: int, tz: Optional[tzinfo] = None) -> Tuple[int, int]:
    """Convert Unix timestamp to (dow0, hour) where dow0 is 0=Mon..6=Sun."""
    dt = datetime.fromtimestamp(int(ts), tz=tz)
    return dt.weekday(), dt.hour


def _weighted_median(pairs: List[Tuple[int, int]]) -> int:
    """Compute weighted median of (value, weight) pairs, rounded to int."""
    valid = [(int(v), int(w)) for v, w in pairs if v > 0 and w > 0]
    if not valid:
        return 0
    valid.sort(key=lambda x: x[0])
    total_w = sum(w for _, w in valid)
    pos_lo = (total_w + 1) // 2
    pos_hi = (total_w + 2) // 2
    cum = 0
    v_lo: Optional[int] = None
    v_hi: Optional[int] = None
    for v, w in valid:
        cum += w
        if v_lo is None and cum >= pos_lo:
            v_lo = v
        if v_hi is None and cum >= pos_hi:
            v_hi = v
            break
    if v_lo is None:
        return valid[-1][0]
    if v_hi is None or v_hi == v_lo:
        return v_lo
    return int(round((v_lo + v_hi) / 2.0))


def _prefix_from_price_map(
    by_price: Dict[int, int],
) -> Tuple[List[int], List[int]]:
    """Build sorted unique unit prices and cumulative quantities from {price: qty}."""
    if not by_price:
        return [], []
    prices = sorted(by_price.keys())
    cum: List[int] = []
    running = 0
    for p in prices:
        running += by_price[p]
        cum.append(running)
    return prices, cum


def _qty_at_or_below(prefix: Tuple[List[int], List[int]], price: int) -> int:
    """Return total quantity listed at unit_price <= price."""
    prices, cum = prefix
    if not prices:
        return 0
    idx = bisect_right(prices, price) - 1
    return cum[idx] if idx >= 0 else 0


class SnapshotDB:
    """SQLite WAL-backed store for AH snapshots and 7x24 heatmaps."""

    CONNECT_TIMEOUT_S = 30.0
    BUSY_TIMEOUT_MS = 30000

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path), timeout=self.CONNECT_TIMEOUT_S
        )
        try:
            self.conn.row_factory = sqlite3.Row
            self._init_db()
        except BaseException:
            self.conn.close()
            raise

    def _init_db(self) -> None:
        self.conn.execute(f"PRAGMA busy_timeout={self.BUSY_TIMEOUT_MS};")
        mode_row = self.conn.execute("PRAGMA journal_mode;").fetchone()
        cur_mode = str(mode_row[0]).lower() if mode_row is not None else ""
        if cur_mode != "wal":
            self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA temp_store=MEMORY;")
        self.conn.execute("PRAGMA cache_size=-32000;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.execute("DROP INDEX IF EXISTS idx_prev_blizzard_lots_econ_item;")
        self.conn.commit()
        has_regsales = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='region_sales' LIMIT 1"
            ).fetchone()
            is not None
        )
        if has_regsales or self.get_meta("legacy_tsm_purged") != "1":
            self.purge_legacy_tsm_data()

    def purge_legacy_tsm_data(self) -> Dict[str, Any]:
        """Idempotently drop legacy region_sales table and delete TSM rows without touching Blizzard data."""
        with self.conn:
            has_regsales = (
                self.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='region_sales' LIMIT 1"
                ).fetchone()
                is not None
            )
            if has_regsales:
                self.conn.execute("DROP TABLE IF EXISTS region_sales;")

            cur_snap = self.conn.execute(
                "DELETE FROM snapshots WHERE source IN ('tsm', 'tsm_region_sale')"
            )
            cur_latest = self.conn.execute(
                "DELETE FROM item_latest WHERE source IN ('tsm', 'tsm_region_sale')"
            )
            cur_runs = self.conn.execute(
                "DELETE FROM sync_runs WHERE source IN ('tsm', 'tsm_region_sale')"
            )
            cur_http = self.conn.execute(
                "DELETE FROM http_cache WHERE url = 'file://tsm_appdata'"
            )
            snap_del = int(cur_snap.rowcount) if cur_snap.rowcount > 0 else 0
            latest_del = int(cur_latest.rowcount) if cur_latest.rowcount > 0 else 0
            runs_del = int(cur_runs.rowcount) if cur_runs.rowcount > 0 else 0
            http_del = int(cur_http.rowcount) if cur_http.rowcount > 0 else 0

            if snap_del > 0 or latest_del > 0:
                self.conn.execute(
                    "DELETE FROM builder_meta WHERE key LIKE 'heatmap_mode:%' AND value != 'blizzard'"
                )
            self._set_meta_locked("legacy_tsm_purged", "1")
        return {
            "dropped_region_sales": has_regsales,
            "snapshots_deleted": snap_del,
            "item_latest_deleted": latest_del,
            "sync_runs_deleted": runs_del,
            "http_cache_deleted": http_del,
        }

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "SnapshotDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def has_completed_run(self, economy_key: str, source: str, snapshot_ts: int) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM sync_runs
            WHERE economy_key = ? AND source = ? AND snapshot_ts = ? AND status = 'ok'
            LIMIT 1
            """,
            (economy_key, source, int(snapshot_ts)),
        ).fetchone()
        return row is not None

    def record_sync_run(
        self,
        started_at: int,
        finished_at: int,
        source: str,
        economy_key: str,
        snapshot_ts: int,
        items_ingested: int,
        status: str,
        message: str = "",
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO sync_runs (
                started_at, finished_at, source, economy_key,
                snapshot_ts, items_ingested, status, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(started_at),
                int(finished_at),
                source,
                economy_key,
                int(snapshot_ts),
                int(items_ingested),
                status,
                message,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def ingest_snapshot(
        self,
        economy_key: str,
        source: str,
        snapshot_ts: int,
        rows: Iterable[Dict[str, Any]],
        force: bool = False,
        tz: Optional[tzinfo] = None,
        include_depth: bool = True,
    ) -> Dict[str, Any]:
        """Idempotently ingest a snapshot batch and update item_latest."""
        started_at = int(time.time())
        snap_ts = int(snapshot_ts)
        if not force and self.has_completed_run(economy_key, source, snap_ts):
            return {
                "economy_key": economy_key,
                "source": source,
                "snapshot_ts": snap_ts,
                "items_ingested": 0,
                "status": "skipped",
                "message": "already ingested",
            }

        dow, hour = ts_to_dow_hour(snap_ts, tz=tz)
        snap_tuples: List[Tuple[Any, ...]] = []
        latest_tuples: List[Tuple[Any, ...]] = []
        depth_tuples: List[Tuple[Any, ...]] = []

        for r in rows:
            item_id = int(r["item_id"])
            if item_id <= 0:
                continue
            min_b = max(0, int(r.get("min_buyout", 0) or 0))
            mkt_v = max(0, int(r.get("market_value", 0) or 0))
            hist_v = max(0, int(r.get("historical", 0) or 0))
            rec_v = max(0, int(r.get("recent_value", 0) or 0))
            qty = max(0, int(r.get("qty", 0) or 0))
            num_a = max(0, int(r.get("num_auctions", 0) or 0))
            if qty == 0 and num_a > 0:
                qty = num_a
            if include_depth:
                raw_tiers = r.get("depth_tiers")
                if raw_tiers:
                    clean_tiers = [
                        [int(p), int(q)]
                        for p, q in raw_tiers[:MAX_DEPTH_TIERS]
                        if int(p) > 0 and int(q) > 0
                    ]
                    if clean_tiers:
                        depth_tuples.append(
                            (
                                economy_key,
                                item_id,
                                snap_ts,
                                json.dumps(clean_tiers, separators=(",", ":")),
                            )
                        )
            snap_tuples.append(
                (
                    economy_key,
                    item_id,
                    snap_ts,
                    dow,
                    hour,
                    source,
                    min_b,
                    mkt_v,
                    hist_v,
                    rec_v,
                    qty,
                    num_a,
                )
            )
            latest_tuples.append(
                (
                    economy_key,
                    item_id,
                    snap_ts,
                    source,
                    min_b,
                    mkt_v,
                    hist_v,
                    rec_v,
                    qty,
                    num_a,
                )
            )

        with self.conn:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO snapshots (
                    economy_key, item_id, ts, dow, hour, source,
                    min_buyout, market_value, historical, recent_value,
                    qty, num_auctions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                snap_tuples,
            )
            self.conn.executemany(
                """
                INSERT INTO item_latest (
                    economy_key, item_id, ts, source,
                    min_buyout, market_value, historical, recent_value,
                    qty, num_auctions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(economy_key, item_id) DO UPDATE SET
                    ts = CASE
                        WHEN excluded.ts >= item_latest.ts THEN excluded.ts
                        ELSE item_latest.ts
                    END,
                    source = CASE
                        WHEN excluded.ts > item_latest.ts THEN excluded.source
                        WHEN excluded.ts = item_latest.ts AND excluded.source = 'blizzard' THEN excluded.source
                        ELSE item_latest.source
                    END,
                    min_buyout = CASE
                        WHEN excluded.ts > item_latest.ts THEN
                            CASE WHEN excluded.min_buyout > 0 THEN excluded.min_buyout ELSE item_latest.min_buyout END
                        WHEN excluded.ts = item_latest.ts AND excluded.source = 'blizzard' AND excluded.min_buyout > 0 THEN excluded.min_buyout
                        WHEN excluded.ts = item_latest.ts AND item_latest.min_buyout = 0 THEN excluded.min_buyout
                        ELSE item_latest.min_buyout
                    END,
                    market_value = CASE
                        WHEN excluded.ts > item_latest.ts THEN
                            CASE WHEN excluded.market_value > 0 THEN excluded.market_value ELSE item_latest.market_value END
                        WHEN excluded.ts = item_latest.ts AND excluded.source = 'blizzard' AND excluded.market_value > 0 THEN excluded.market_value
                        WHEN excluded.ts = item_latest.ts AND item_latest.market_value = 0 THEN excluded.market_value
                        ELSE item_latest.market_value
                    END,
                    historical = CASE
                        WHEN excluded.ts >= item_latest.ts AND excluded.historical > 0 THEN excluded.historical
                        ELSE item_latest.historical
                    END,
                    recent_value = CASE
                        WHEN excluded.ts >= item_latest.ts AND excluded.recent_value > 0 THEN excluded.recent_value
                        ELSE item_latest.recent_value
                    END,
                    qty = CASE
                        WHEN excluded.ts > item_latest.ts THEN excluded.qty
                        WHEN excluded.ts = item_latest.ts AND excluded.source = 'blizzard' THEN excluded.qty
                        WHEN excluded.ts = item_latest.ts AND item_latest.qty = 0 THEN excluded.qty
                        ELSE item_latest.qty
                    END,
                    num_auctions = CASE
                        WHEN excluded.ts > item_latest.ts THEN excluded.num_auctions
                        WHEN excluded.ts = item_latest.ts AND excluded.source = 'blizzard' THEN excluded.num_auctions
                        WHEN excluded.ts = item_latest.ts AND item_latest.num_auctions = 0 THEN excluded.num_auctions
                        ELSE item_latest.num_auctions
                    END
                """,
                latest_tuples,
            )
            if depth_tuples:
                self.conn.executemany(
                    """
                    INSERT INTO item_depth (economy_key, item_id, ts, tiers_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(economy_key, item_id) DO UPDATE SET
                        ts = CASE
                            WHEN excluded.ts >= item_depth.ts THEN excluded.ts
                            ELSE item_depth.ts
                        END,
                        tiers_json = CASE
                            WHEN excluded.ts >= item_depth.ts THEN excluded.tiers_json
                            ELSE item_depth.tiers_json
                        END
                    """,
                    depth_tuples,
                )
            finished_at = int(time.time())
            self.conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, finished_at, source, economy_key,
                    snapshot_ts, items_ingested, status, message
                ) VALUES (?, ?, ?, ?, ?, ?, 'ok', '')
                """,
                (
                    started_at,
                    finished_at,
                    source,
                    economy_key,
                    snap_ts,
                    len(snap_tuples),
                ),
            )
            self._set_meta_locked(f"heatmap_mode:{economy_key}", "dirty")
            self._set_meta_locked(f"historical_synced:{economy_key}", "")

        return {
            "economy_key": economy_key,
            "source": source,
            "snapshot_ts": snap_ts,
            "items_ingested": len(snap_tuples),
            "status": "ok",
            "message": "",
        }

    def ingest_latest_only(
        self,
        economy_key: str,
        source: str,
        snapshot_ts: int,
        rows: Iterable[Dict[str, Any]],
        force: bool = False,
    ) -> Dict[str, Any]:
        """Replace item_latest for a compare-only economy without writing history, heatmaps, depth, or velocity."""
        started_at = int(time.time())
        snap_ts = int(snapshot_ts)
        if not force and self.has_completed_run(economy_key, source, snap_ts):
            return {
                "economy_key": economy_key,
                "source": source,
                "snapshot_ts": snap_ts,
                "items_ingested": 0,
                "status": "skipped",
                "message": "already ingested",
            }

        latest_tuples: List[Tuple[Any, ...]] = []
        for r in rows:
            item_id = int(r["item_id"])
            if item_id <= 0:
                continue
            min_b = max(0, int(r.get("min_buyout", 0) or 0))
            mkt_v = max(0, int(r.get("market_value", 0) or 0))
            hist_v = max(0, int(r.get("historical", 0) or 0))
            rec_v = max(0, int(r.get("recent_value", 0) or 0))
            qty = max(0, int(r.get("qty", 0) or 0))
            num_a = max(0, int(r.get("num_auctions", 0) or 0))
            if qty == 0 and num_a > 0:
                qty = num_a
            latest_tuples.append(
                (
                    economy_key,
                    item_id,
                    snap_ts,
                    source,
                    min_b,
                    mkt_v,
                    hist_v,
                    rec_v,
                    qty,
                    num_a,
                )
            )

        with self.conn:
            self.conn.execute(
                "DELETE FROM item_latest WHERE economy_key = ? AND source = ?",
                (economy_key, source),
            )
            if latest_tuples:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO item_latest (
                        economy_key, item_id, ts, source,
                        min_buyout, market_value, historical, recent_value,
                        qty, num_auctions
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    latest_tuples,
                )
            finished_at = int(time.time())
            self.conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, finished_at, source, economy_key,
                    snapshot_ts, items_ingested, status, message
                ) VALUES (?, ?, ?, ?, ?, ?, 'ok', 'latest_only')
                """,
                (
                    started_at,
                    finished_at,
                    source,
                    economy_key,
                    snap_ts,
                    len(latest_tuples),
                ),
            )

        return {
            "economy_key": economy_key,
            "source": source,
            "snapshot_ts": snap_ts,
            "items_ingested": len(latest_tuples),
            "status": "ok",
            "message": "latest_only",
        }

    def prune(self, cutoff_ts: int) -> int:
        """Delete snapshot, velocity_obs, and velocity_windows rows older than cutoff_ts."""
        cutoff = int(cutoff_ts)
        def _run() -> int:
            cur_snap = self.conn.execute(
                "DELETE FROM snapshots WHERE ts < ?", (cutoff,)
            )
            cur_vel = self.conn.execute(
                "DELETE FROM velocity_obs WHERE ts < ?", (cutoff,)
            )
            self.conn.execute(
                "DELETE FROM velocity_windows WHERE ts < ?", (cutoff,)
            )
            self.conn.execute(
                "DELETE FROM segment_flow_obs WHERE ts < ?", (cutoff,)
            )
            deleted = int(cur_snap.rowcount) + int(cur_vel.rowcount)
            if deleted > 0:
                self._delete_meta_prefix_locked("heatmap_mode:")
                self._delete_meta_prefix_locked("historical_synced:")
            return deleted

        if self.conn.in_transaction:
            return _run()
        with self.conn:
            return _run()

    def prune_old(
        self, now_ts: Optional[int] = None, retention_days: int = RETENTION_DAYS
    ) -> int:
        """Delete snapshot and velocity_obs rows older than retention_days."""
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        cutoff = ref_ts - int(retention_days) * 86400
        return self.prune(cutoff)

    def upsert_item_depth(
        self,
        economy_key: str,
        snapshot_ts: int,
        rows: Iterable[Dict[str, Any]],
        replace_economy: bool = False,
    ) -> int:
        """Persist latest top-6 price-depth tiers per item for an economy."""
        snap_ts = int(snapshot_ts)
        depth_tuples: List[Tuple[str, int, int, str]] = []
        for r in rows:
            item_id = int(r.get("item_id", 0) or 0)
            if item_id <= 0:
                continue
            raw_tiers = r.get("depth_tiers") or []
            clean_tiers = [
                [int(p), int(q)]
                for p, q in raw_tiers[:MAX_DEPTH_TIERS]
                if int(p) > 0 and int(q) > 0
            ]
            if not clean_tiers:
                continue
            depth_tuples.append(
                (
                    economy_key,
                    item_id,
                    snap_ts,
                    json.dumps(clean_tiers, separators=(",", ":")),
                )
            )

        with self.conn:
            if replace_economy:
                max_row = self.conn.execute(
                    "SELECT MAX(ts) AS max_ts FROM item_depth WHERE economy_key = ?",
                    (economy_key,),
                ).fetchone()
                existing_max = (
                    int(max_row["max_ts"])
                    if max_row is not None and max_row["max_ts"] is not None
                    else None
                )
                if existing_max is not None and snap_ts < existing_max:
                    cnt = self.conn.execute(
                        "SELECT COUNT(*) AS c FROM item_depth WHERE economy_key = ?",
                        (economy_key,),
                    ).fetchone()
                    return int(cnt["c"])
                self.conn.execute(
                    "DELETE FROM item_depth WHERE economy_key = ?",
                    (economy_key,),
                )
                if depth_tuples:
                    self.conn.executemany(
                        """
                        INSERT OR REPLACE INTO item_depth (
                            economy_key, item_id, ts, tiers_json
                        ) VALUES (?, ?, ?, ?)
                        """,
                        depth_tuples,
                    )
                return len(depth_tuples)

            if depth_tuples:
                self.conn.executemany(
                    """
                    INSERT INTO item_depth (economy_key, item_id, ts, tiers_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(economy_key, item_id) DO UPDATE SET
                        ts = CASE
                            WHEN excluded.ts >= item_depth.ts THEN excluded.ts
                            ELSE item_depth.ts
                        END,
                        tiers_json = CASE
                            WHEN excluded.ts >= item_depth.ts THEN excluded.tiers_json
                            ELSE item_depth.tiers_json
                        END
                    """,
                    depth_tuples,
                )
        return len(depth_tuples)

    @staticmethod
    def _parse_tiers_json(tiers_json: str) -> List[Tuple[int, int]]:
        try:
            raw = json.loads(tiers_json)
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        out: List[Tuple[int, int]] = []
        for entry in raw[:MAX_DEPTH_TIERS]:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                p = int(entry[0])
                q = int(entry[1])
                if p > 0 and q > 0:
                    out.append((p, q))
        return out

    def get_item_depth(
        self, economy_key: str, item_id: int
    ) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT economy_key, item_id, ts, tiers_json
            FROM item_depth
            WHERE economy_key = ? AND item_id = ?
            """,
            (economy_key, int(item_id)),
        ).fetchone()
        if row is None:
            return None
        tiers = self._parse_tiers_json(str(row["tiers_json"]))
        if not tiers:
            return None
        return {
            "economy_key": str(row["economy_key"]),
            "item_id": int(row["item_id"]),
            "ts": int(row["ts"]),
            "tiers": tiers,
        }

    def get_all_item_depths(
        self, economy_key: str
    ) -> Dict[int, List[Tuple[int, int]]]:
        cur = self.conn.cursor()
        cur.row_factory = None
        cur.execute(
            """
            SELECT item_id, tiers_json
            FROM item_depth
            WHERE economy_key = ?
            ORDER BY item_id ASC
            """,
            (economy_key,),
        )
        out: Dict[int, List[Tuple[int, int]]] = {}
        parse_tiers = self._parse_tiers_json
        for item_id, tiers_json in cur:
            tiers = parse_tiers(tiers_json if type(tiers_json) is str else str(tiers_json))
            if tiers:
                out[int(item_id)] = tiers
        cur.close()
        return out

    def _rebuild_velocity_locked(
        self,
        economy_key: str,
        now_ts: int,
        window_days: int = VELOCITY_WINDOW_DAYS,
    ) -> Dict[str, Any]:
        """Rebuild 7-day rolling item_velocity inside an active transaction."""
        cutoff_7d = int(now_ts) - int(window_days) * 86400
        ts_rows = self.conn.execute(
            """
            SELECT ts, MAX(dt_hours) AS dt_hours
            FROM (
                SELECT ts, dt_hours FROM velocity_obs
                WHERE economy_key = ? AND ts >= ?
                UNION ALL
                SELECT ts, dt_hours FROM velocity_windows
                WHERE economy_key = ? AND ts >= ?
            )
            GROUP BY ts
            """,
            (economy_key, cutoff_7d, economy_key, cutoff_7d),
        ).fetchall()

        self.conn.execute(
            "DELETE FROM item_velocity WHERE economy_key = ?",
            (economy_key,),
        )
        if not ts_rows:
            return {"velocity_items": 0, "obs_hours": 0, "total_hours": 0.0}

        obs_hours = len(ts_rows)
        total_hours = sum(float(r["dt_hours"]) for r in ts_rows)
        max_obs_ts = max(int(r["ts"]) for r in ts_rows)
        confidence = 3 if obs_hours >= 48 else (2 if obs_hours >= 12 else 1)
        denom_hours = max(1.0, total_hours)

        agg_rows = self.conn.execute(
            """
            SELECT
                item_id,
                SUM(raw_vanished) AS raw_7d,
                SUM(weighted_sold) AS sum_weighted
            FROM velocity_obs
            WHERE economy_key = ? AND ts >= ?
            GROUP BY item_id
            HAVING SUM(raw_vanished) > 0
            ORDER BY item_id ASC
            """,
            (economy_key, cutoff_7d),
        ).fetchall()

        vel_tuples: List[Tuple[Any, ...]] = []
        for r in agg_rows:
            item_id = int(r["item_id"])
            raw_7d = int(r["raw_7d"])
            sum_weighted = float(r["sum_weighted"])
            est_daily_sold = (sum_weighted / denom_hours) * 24.0
            est_daily_x1000 = max(0, int(round(est_daily_sold * 1000.0)))
            vel_tuples.append(
                (
                    economy_key,
                    item_id,
                    est_daily_x1000,
                    obs_hours,
                    confidence,
                    raw_7d,
                    max_obs_ts,
                )
            )

        if vel_tuples:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO item_velocity (
                    economy_key, item_id, est_daily_x1000,
                    obs_hours, confidence, raw_7d, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                vel_tuples,
            )

        return {
            "velocity_items": len(vel_tuples),
            "obs_hours": obs_hours,
            "total_hours": total_hours,
        }

    def rebuild_velocity(
        self,
        economy_key: str,
        now_ts: Optional[int] = None,
        window_days: int = VELOCITY_WINDOW_DAYS,
    ) -> Dict[str, Any]:
        """Rebuild 7-day rolling item_velocity for an economy."""
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        with self.conn:
            return self._rebuild_velocity_locked(
                economy_key=economy_key,
                now_ts=ref_ts,
                window_days=window_days,
            )

    def record_blizzard_lots(
        self,
        economy_key: str,
        snapshot_ts: int,
        lots: Iterable[Any],
    ) -> Dict[str, Any]:
        """Diff active Blizzard lots against prev_blizzard_lots and update velocity.

        Atomically replaces prev_blizzard_lots for economy_key when snapshot_ts > prev_ts.
        Records velocity_obs only when 0.25 <= dt_hours <= 6.0.
        """
        snap_ts = int(snapshot_ts)
        new_lots_map: Dict[int, Tuple[int, int, int, str]] = {}
        it = iter(lots)
        first = next(it, None)
        if first is not None:
            canonical_tl = _CANONICAL_TIME_LEFT
            if isinstance(first, dict):
                for lot in chain((first,), it):
                    aid = lot.get("auction_id", 0)
                    iid = lot.get("item_id", 0)
                    up = lot.get("unit_price", 0)
                    qty = lot.get("qty", 0)
                    if type(aid) is not int:
                        aid = int(aid or 0)
                    if type(iid) is not int:
                        iid = int(iid or 0)
                    if type(up) is not int:
                        up = int(up or 0)
                    if type(qty) is not int:
                        qty = int(qty or 0)
                    if aid <= 0 or iid <= 0 or up <= 0 or qty <= 0:
                        continue
                    raw_tl = lot.get("time_left")
                    tl = (
                        raw_tl
                        if raw_tl in canonical_tl
                        else str(raw_tl or "").strip().upper()
                    )
                    new_lots_map[aid] = (iid, up, qty, tl)
            else:
                for lot in chain((first,), it):
                    aid = lot[0]
                    iid = lot[1]
                    up = lot[2]
                    qty = lot[3]
                    if type(aid) is not int:
                        aid = int(aid)
                    if type(iid) is not int:
                        iid = int(iid)
                    if type(up) is not int:
                        up = int(up)
                    if type(qty) is not int:
                        qty = int(qty)
                    if aid <= 0 or iid <= 0 or up <= 0 or qty <= 0:
                        continue
                    raw_tl = lot[4]
                    tl = (
                        raw_tl
                        if raw_tl in canonical_tl
                        else str(raw_tl or "").strip().upper()
                    )
                    new_lots_map[aid] = (iid, up, qty, tl)

        with self.conn:
            prev_row = self.conn.execute(
                "SELECT ts FROM prev_blizzard_lots WHERE economy_key = ? LIMIT 1",
                (economy_key,),
            ).fetchone()
            prev_ts = (
                int(prev_row[0])
                if prev_row is not None and prev_row[0] is not None
                else None
            )

            if prev_ts is not None and snap_ts <= prev_ts:
                cur_vel = self.conn.execute(
                    "SELECT COUNT(*) AS c, COALESCE(MAX(obs_hours), 0) AS h FROM item_velocity WHERE economy_key = ?",
                    (economy_key,),
                ).fetchone()
                cur_lots = self.conn.execute(
                    "SELECT COUNT(*) AS c FROM prev_blizzard_lots WHERE economy_key = ?",
                    (economy_key,),
                ).fetchone()
                return {
                    "economy_key": economy_key,
                    "status": "unchanged",
                    "prev_ts": prev_ts,
                    "new_ts": snap_ts,
                    "dt_hours": 0.0,
                    "lots_stored": int(cur_lots["c"]),
                    "obs_items": 0,
                    "velocity_items": int(cur_vel["c"]),
                    "obs_hours": int(cur_vel["h"]),
                }

            status = "seeded"
            dt_hours: Optional[float] = None
            obs_items = 0

            if prev_ts is not None:
                dt_hours = (snap_ts - prev_ts) / 3600.0
                if dt_hours < VELOCITY_MIN_DT_HOURS:
                    # Preserve baseline when interval is < 0.25h so frequent updates
                    # do not slide prev_blizzard_lots forward and starve diff windows.
                    cur_vel = self.conn.execute(
                        "SELECT COUNT(*) AS c, COALESCE(MAX(obs_hours), 0) AS h FROM item_velocity WHERE economy_key = ?",
                        (economy_key,),
                    ).fetchone()
                    cur_lots = self.conn.execute(
                        "SELECT COUNT(*) AS c FROM prev_blizzard_lots WHERE economy_key = ?",
                        (economy_key,),
                    ).fetchone()
                    return {
                        "economy_key": economy_key,
                        "status": "gap_skipped",
                        "prev_ts": prev_ts,
                        "new_ts": snap_ts,
                        "dt_hours": dt_hours,
                        "lots_stored": int(cur_lots["c"]),
                        "obs_items": 0,
                        "velocity_items": int(cur_vel["c"]),
                        "obs_hours": max(
                            int(cur_vel["h"]),
                            self.get_velocity_obs_hours(economy_key, now_ts=snap_ts),
                        ),
                    }
                if VELOCITY_MIN_DT_HOURS <= dt_hours <= VELOCITY_MAX_DT_HOURS:
                    status = "diffed"
                    self.conn.execute(
                        """
                        INSERT OR REPLACE INTO velocity_windows (
                            economy_key, ts, dt_hours
                        ) VALUES (?, ?, ?)
                        """,
                        (economy_key, snap_ts, dt_hours),
                    )
                    tuple_cur = self.conn.cursor()
                    tuple_cur.row_factory = None
                    tuple_cur.execute(
                        """
                        SELECT auction_id, item_id, unit_price, qty, time_left
                        FROM prev_blizzard_lots
                        WHERE economy_key = ?
                        """,
                        (economy_key,),
                    )

                    allow_medium = dt_hours <= VELOCITY_MEDIUM_MAX_DT_HOURS
                    # prev_stats[iid] = [min_price, total_qty, {unit_price: qty}]
                    prev_stats: Dict[int, List[Any]] = {}
                    prev_stats_get = prev_stats.get
                    prev_aids: Set[int] = set()
                    surviving_untouched_min: Dict[int, int] = {}
                    is_multi_unit_item: Set[int] = set()
                    vanished_by_item: Dict[int, int] = {}
                    vanished_get = vanished_by_item.get
                    partial_shrink_by_item: Dict[int, int] = {}
                    partial_get = partial_shrink_by_item.get
                    short_expired_by_item: Dict[int, int] = {}
                    exp_get = short_expired_by_item.get
                    vanished_multi_lots_by_item: Dict[int, List[Tuple[int, int]]] = {}
                    vanished_single_by_item: Dict[int, List[int]] = {}
                    vanished_single_get = vanished_single_by_item.get
                    new_lots_get = new_lots_map.get

                    for aid, iid, up, prev_qty, raw_tl in tuple_cur:
                        prev_aids.add(aid)
                        if prev_qty > 1:
                            is_multi_unit_item.add(iid)
                        st = prev_stats_get(iid)
                        if st is None:
                            prev_stats[iid] = [up, prev_qty, {up: prev_qty}]
                        else:
                            if up < st[0]:
                                st[0] = up
                            st[1] += prev_qty
                            bp = st[2]
                            bp[up] = bp.get(up, 0) + prev_qty

                        new_entry = new_lots_get(aid)
                        if new_entry is not None and new_entry[2] > 1:
                            is_multi_unit_item.add(iid)
                        if new_entry is not None and new_entry[2] == prev_qty:
                            cur_surv = surviving_untouched_min.get(iid)
                            if cur_surv is None or up < cur_surv:
                                surviving_untouched_min[iid] = up

                        if raw_tl == "LONG" or raw_tl == "VERY_LONG":
                            eligible = True
                        elif raw_tl == "MEDIUM":
                            eligible = allow_medium
                        elif raw_tl == "SHORT":
                            eligible = False
                        else:
                            tl = str(raw_tl or "").strip().upper()
                            eligible = (tl in ("LONG", "VERY_LONG")) or (
                                tl == "MEDIUM" and allow_medium
                            )

                        if new_entry is None:
                            vanished = prev_qty
                        elif new_entry[2] < prev_qty:
                            vanished = prev_qty - new_entry[2]
                        else:
                            vanished = 0

                        if not eligible:
                            if vanished > 0:
                                short_expired_by_item[iid] = exp_get(iid, 0) + vanished
                            continue

                        if vanished > 0:
                            vanished_by_item[iid] = vanished_get(iid, 0) + vanished
                            if new_entry is not None and new_entry[2] < prev_qty:
                                # Partial stack shrink on existing auction_id: exact sale (w = 1.00)
                                partial_shrink_by_item[iid] = partial_get(iid, 0) + vanished
                            elif prev_qty == 1 and vanished == 1:
                                s_list = vanished_single_get(iid)
                                if s_list is None:
                                    vanished_single_by_item[iid] = [up]
                                else:
                                    s_list.append(up)
                            else:
                                vanished_multi_lots_by_item.setdefault(iid, []).append((up, vanished))
                    tuple_cur.close()

                    single_iids = (
                        set(vanished_single_by_item.keys())
                        if vanished_single_by_item
                        else None
                    )
                    # new_stats[iid] = [min_price, total_qty]
                    new_stats: Dict[int, List[int]] = {}
                    new_stats_get = new_stats.get
                    new_price_qty_by_item: Dict[int, Dict[int, int]] = {}
                    new_pq_get = new_price_qty_by_item.get
                    if single_iids is not None:
                        for iid, up, q, _tl in new_lots_map.values():
                            nst = new_stats_get(iid)
                            if nst is None:
                                new_stats[iid] = [up, q]
                            else:
                                if up < nst[0]:
                                    nst[0] = up
                                nst[1] += q
                            if iid in single_iids:
                                bp = new_pq_get(iid)
                                if bp is None:
                                    new_price_qty_by_item[iid] = {up: q}
                                else:
                                    bp[up] = bp.get(up, 0) + q
                    else:
                        for iid, up, q, _tl in new_lots_map.values():
                            nst = new_stats_get(iid)
                            if nst is None:
                                new_stats[iid] = [up, q]
                            else:
                                if up < nst[0]:
                                    nst[0] = up
                                nst[1] += q

                    prev_prefix_by_item: Dict[int, Tuple[List[int], List[int]]] = {}
                    new_prefix_by_item: Dict[int, Tuple[List[int], List[int]]] = {}
                    if single_iids:
                        for iid in single_iids:
                            pst = prev_stats_get(iid)
                            prev_prefix_by_item[iid] = _prefix_from_price_map(
                                pst[2] if pst is not None else {}
                            )
                            new_prefix_by_item[iid] = _prefix_from_price_map(
                                new_price_qty_by_item.get(iid, {})
                            )

                    obs_tuples: List[Tuple[Any, ...]] = []
                    item_flow_stats: Dict[int, Tuple[float, float]] = {}
                    for iid in sorted(vanished_by_item.keys()):
                        raw_vanished = vanished_by_item[iid]
                        pst = prev_stats_get(iid)
                        prev_min = pst[0] if pst is not None else 0
                        prev_tot = pst[1] if pst is not None else 0
                        nst = new_stats_get(iid)
                        new_min = nst[0] if nst is not None else None
                        new_tot = nst[1] if nst is not None else 0
                        if new_min is None or new_min > prev_min:
                            floor_dir = 1
                            base_weight = 1.0
                        elif new_min == prev_min:
                            floor_dir = 0
                            base_weight = 0.55
                        else:
                            floor_dir = -1
                            if new_tot >= prev_tot:
                                # Seller canceled and undercut-reposted without net supply drop.
                                base_weight = VELOCITY_CANCEL_REPOST_WEIGHT
                            else:
                                base_weight = 0.20

                        # Partial-stack shrinks count 100% as sales (cannot partial cancel/expire in WoW AH).
                        weighted_sold = float(partial_shrink_by_item.get(iid, 0))
                        # Apply Commodity FIFO Price-Ceiling Theorem: vanished lots above an untouched
                        # surviving commodity lot must be cancelled (w = 0).
                        p_surv = surviving_untouched_min.get(iid) if (iid in is_multi_unit_item) else None
                        for lot_up, lot_van in vanished_multi_lots_by_item.get(iid) or ():
                            if p_surv is not None and lot_up > p_surv:
                                continue
                            weighted_sold += lot_van * base_weight

                        single_prices = vanished_single_by_item.get(iid)
                        if single_prices:
                            prev_pref = prev_prefix_by_item[iid]
                            new_pref = new_prefix_by_item[iid]
                            tier_weight = max(
                                base_weight, VELOCITY_SINGLE_TIER_CLEAR_WEIGHT
                            )
                            credited_tier = 0
                            for lot_price in sorted(single_prices):
                                if p_surv is not None and lot_price > p_surv:
                                    continue
                                prev_tier = _qty_at_or_below(prev_pref, lot_price)
                                new_tier = _qty_at_or_below(new_pref, lot_price)
                                net_drop = prev_tier - new_tier
                                if credited_tier < net_drop:
                                    weighted_sold += tier_weight
                                    credited_tier += 1
                                else:
                                    weighted_sold += base_weight

                        weighted_sold = min(float(raw_vanished), weighted_sold)
                        item_flow_stats[iid] = (weighted_sold, max(0.0, float(raw_vanished) - weighted_sold))
                        obs_tuples.append(
                            (
                                economy_key,
                                iid,
                                snap_ts,
                                dt_hours,
                                raw_vanished,
                                weighted_sold,
                                floor_dir,
                            )
                        )

                    if obs_tuples:
                        self.conn.executemany(
                            """
                            INSERT OR REPLACE INTO velocity_obs (
                                economy_key, item_id, ts, dt_hours,
                                raw_vanished, weighted_sold, floor_dir
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            obs_tuples,
                        )
                    obs_items = len(obs_tuples)

                    # Persist exact segment flow rollup into segment_flow_obs
                    from .macro_aggregator import SEGMENTS, classify_item_segments, load_db2_class_map

                    cmap = load_db2_class_map()
                    seg_acc: Dict[str, List[float]] = {
                        s: [0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for s in SEGMENTS
                    }  # [active_lots, moving_items, new_qty, est_sold, est_cancelled, short_expired]
                    moving_seen: Dict[str, Set[int]] = {s: set() for s in SEGMENTS}
                    for aid, (iid, _up, qty, _tl) in new_lots_map.items():
                        is_new = aid not in prev_aids
                        for s in classify_item_segments(iid, cmap):
                            seg_acc[s][0] += 1.0
                            if is_new:
                                seg_acc[s][2] += float(qty)
                    for iid, (ws, wc) in item_flow_stats.items():
                        for s in classify_item_segments(iid, cmap):
                            seg_acc[s][3] += ws
                            seg_acc[s][4] += wc
                            if ws > 0.0:
                                moving_seen[s].add(iid)
                    for iid, exp_q in short_expired_by_item.items():
                        for s in classify_item_segments(iid, cmap):
                            seg_acc[s][5] += float(exp_q)
                    flow_tuples = [
                        (
                            economy_key,
                            snap_ts,
                            s,
                            dt_hours,
                            int(seg_acc[s][0]),
                            len(moving_seen[s]),
                            int(seg_acc[s][2]),
                            float(seg_acc[s][3]),
                            float(seg_acc[s][4]),
                            int(seg_acc[s][5]),
                        )
                        for s in SEGMENTS
                    ]
                    self.conn.executemany(
                        """
                        INSERT OR REPLACE INTO segment_flow_obs (
                            economy_key, ts, segment_key, dt_hours,
                            active_lots, moving_items, new_qty, est_sold,
                            est_cancelled, short_expired
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        flow_tuples,
                    )
                else:
                    status = "gap_skipped"

            # Atomically overwrite prev_blizzard_lots with the single latest snapshot.
            # new_lots_map deduplicates by auction_id, so plain INSERT is PK-safe after DELETE.
            self.conn.execute(
                "DELETE FROM prev_blizzard_lots WHERE economy_key = ?",
                (economy_key,),
            )
            if new_lots_map:
                self.conn.executemany(
                    """
                    INSERT INTO prev_blizzard_lots (
                        economy_key, auction_id, item_id, unit_price, qty, time_left, ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (economy_key, aid, iid, up, qty, tl, snap_ts)
                        for aid, (iid, up, qty, tl) in new_lots_map.items()
                    ],
                )

            rebuilt = self._rebuild_velocity_locked(
                economy_key=economy_key,
                now_ts=snap_ts,
                window_days=VELOCITY_WINDOW_DAYS,
            )

        return {
            "economy_key": economy_key,
            "status": status,
            "prev_ts": prev_ts,
            "new_ts": snap_ts,
            "dt_hours": dt_hours,
            "lots_stored": len(new_lots_map),
            "obs_items": obs_items,
            "velocity_items": rebuilt["velocity_items"],
            "obs_hours": rebuilt["obs_hours"],
        }

    def get_item_velocity(
        self, economy_key: str, item_id: int
    ) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT economy_key, item_id, est_daily_x1000,
                   obs_hours, confidence, raw_7d, updated_at
            FROM item_velocity
            WHERE economy_key = ? AND item_id = ?
            """,
            (economy_key, int(item_id)),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["est_daily_sold"] = int(d["est_daily_x1000"]) / 1000.0
        return d

    def get_all_item_velocities(self, economy_key: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT economy_key, item_id, est_daily_x1000,
                   obs_hours, confidence, raw_7d, updated_at
            FROM item_velocity
            WHERE economy_key = ? AND obs_hours > 0
            ORDER BY item_id ASC
            """,
            (economy_key,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["est_daily_sold"] = int(d["est_daily_x1000"]) / 1000.0
            out.append(d)
        return out

    def get_velocity_obs_hours(
        self,
        economy_key: str,
        now_ts: Optional[int] = None,
        window_days: int = VELOCITY_WINDOW_DAYS,
    ) -> int:
        """Return total distinct valid Blizzard diff hours in the trailing 7d window."""
        if now_ts is None:
            max_row = self.conn.execute(
                """
                SELECT MAX(ts) AS max_ts
                FROM (
                    SELECT ts FROM velocity_obs WHERE economy_key = ?
                    UNION ALL
                    SELECT ts FROM velocity_windows WHERE economy_key = ?
                )
                """,
                (economy_key, economy_key),
            ).fetchone()
            if max_row is None or max_row["max_ts"] is None:
                return 0
            ref_ts = max(int(time.time()), int(max_row["max_ts"]))
        else:
            ref_ts = int(now_ts)
        cutoff_7d = ref_ts - int(window_days) * 86400
        row = self.conn.execute(
            """
            SELECT COUNT(DISTINCT ts) AS c
            FROM (
                SELECT ts FROM velocity_obs WHERE economy_key = ? AND ts >= ?
                UNION ALL
                SELECT ts FROM velocity_windows WHERE economy_key = ? AND ts >= ?
            )
            """,
            (economy_key, cutoff_7d, economy_key, cutoff_7d),
        ).fetchone()
        return int(row["c"]) if row is not None else 0

    def rebuild_heatmaps(
        self,
        economy_key: str,
        now_ts: Optional[int] = None,
        retention_days: int = RETENTION_DAYS,
    ) -> int:
        """Rebuild 7x24 heatmap_cells for an economy over the trailing window.

        Deduplicates trailing Blizzard snapshots per (item_id, floor(ts / 3600))
        hour bucket, keeping the latest valid price in each hour.
        """
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        cutoff = ref_ts - int(retention_days) * 86400
        with self.conn:
            self.conn.execute(
                "DELETE FROM heatmap_cells WHERE economy_key = ?",
                (economy_key,),
            )
            self.conn.execute(
                """
                WITH priced AS (
                    SELECT
                        item_id,
                        ts,
                        dow,
                        hour,
                        COALESCE(
                            NULLIF(min_buyout, 0),
                            NULLIF(market_value, 0),
                            NULLIF(recent_value, 0)
                        ) AS price,
                        qty,
                        CAST(ts / 3600 AS INTEGER) AS hour_bucket
                    FROM snapshots
                    WHERE economy_key = ? AND source = 'blizzard' AND ts >= ?
                ),
                dedup AS (
                    SELECT
                        item_id,
                        dow,
                        hour,
                        price,
                        qty,
                        ROW_NUMBER() OVER (
                            PARTITION BY item_id, hour_bucket
                            ORDER BY ts DESC
                        ) AS rn
                    FROM priced
                    WHERE price IS NOT NULL AND price > 0
                )
                INSERT INTO heatmap_cells (
                    economy_key, item_id, dow, hour,
                    avg_price, min_price, avg_qty, sample_count
                )
                SELECT
                    ?,
                    item_id,
                    dow,
                    hour,
                    CAST(ROUND(AVG(price)) AS INTEGER) AS avg_price,
                    MIN(price) AS min_price,
                    CAST(ROUND(AVG(qty)) AS INTEGER) AS avg_qty,
                    COUNT(*) AS sample_count
                FROM dedup
                WHERE rn = 1
                GROUP BY item_id, dow, hour
                """,
                (economy_key, cutoff, economy_key),
            )
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM heatmap_cells WHERE economy_key = ?",
                (economy_key,),
            ).fetchone()
            self._set_meta_locked(f"heatmap_mode:{economy_key}", "blizzard")
            return int(row["c"])

    def recompute_blizzard_historical(
        self,
        economy_key: str,
        now_ts: Optional[int] = None,
        retention_days: int = RETENTION_DAYS,
    ) -> int:
        """Compute 30-day median Blizzard historical prices into item_latest.

        Runs in one SQLite transaction:
          1. Deduplicates trailing retention_days Blizzard snapshots per
             (item_id, hour_bucket) keeping the latest valid price per hour.
          2. Computes exact integer median per item_id.
          3. Clears stale historical=0 on Blizzard item_latest rows with no
             Blizzard snapshots inside retention_days.
          4. Bulk-updates item_latest.historical for Blizzard rows.
        """
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        cutoff = ref_ts - int(retention_days) * 86400

        with self.conn:
            cur = self.conn.cursor()
            cur.row_factory = None
            cur.execute(
                """
                WITH priced AS (
                    SELECT
                        item_id,
                        ts,
                        COALESCE(NULLIF(market_value, 0), NULLIF(min_buyout, 0)) AS price,
                        CAST(ts / 3600 AS INTEGER) AS hour_bucket
                    FROM snapshots
                    WHERE economy_key = ? AND source = 'blizzard' AND ts >= ?
                ),
                dedup AS (
                    SELECT
                        item_id,
                        price,
                        ROW_NUMBER() OVER (
                            PARTITION BY item_id, hour_bucket
                            ORDER BY ts DESC
                        ) AS rn
                    FROM priced
                    WHERE price IS NOT NULL AND price > 0
                )
                SELECT item_id, price
                FROM dedup
                WHERE rn = 1
                ORDER BY item_id ASC, price ASC
                """,
                (economy_key, cutoff),
            )

            medians: Dict[int, int] = {}
            cur_item: Optional[int] = None
            prices: List[int] = []

            def _flush_median() -> None:
                if cur_item is None or not prices:
                    return
                n = len(prices)
                mid = n // 2
                if n % 2 == 1:
                    medians[cur_item] = prices[mid]
                else:
                    medians[cur_item] = int(round((prices[mid - 1] + prices[mid]) / 2.0))

            for item_id, price in cur:
                if item_id != cur_item:
                    _flush_median()
                    cur_item = int(item_id)
                    prices = [int(price)]
                else:
                    prices.append(int(price))
            _flush_median()
            cur.close()

            # Clear stale historical on Blizzard item_latest rows with zero
            # Blizzard snapshots inside the retention window.
            existing_hist_rows = self.conn.execute(
                """
                SELECT item_id
                FROM item_latest
                WHERE economy_key = ? AND source = 'blizzard' AND historical != 0
                """,
                (economy_key,),
            ).fetchall()
            stale_tuples = [
                (economy_key, int(r["item_id"]))
                for r in existing_hist_rows
                if int(r["item_id"]) not in medians
            ]
            cleared = 0
            if stale_tuples:
                cur_clear = self.conn.executemany(
                    """
                    UPDATE item_latest
                    SET historical = 0
                    WHERE economy_key = ? AND item_id = ? AND source = 'blizzard'
                    """,
                    stale_tuples,
                )
                cleared = int(cur_clear.rowcount) if cur_clear.rowcount > 0 else 0

            updated = 0
            if medians:
                update_tuples = [
                    (med, economy_key, iid) for iid, med in medians.items()
                ]
                cur_upd = self.conn.executemany(
                    """
                    UPDATE item_latest
                    SET historical = ?
                    WHERE economy_key = ? AND item_id = ? AND source = 'blizzard'
                    """,
                    update_tuples,
                )
                updated = int(cur_upd.rowcount) if cur_upd.rowcount > 0 else 0

            self._set_meta_locked(
                f"historical_synced:{economy_key}", f"{ref_ts}:{int(retention_days)}"
            )
            return updated + cleared

    def mark_unlisted_blizzard_items(
        self,
        economy_key: str,
        snapshot_ts: int,
        active_item_ids: Iterable[int],
        retention_days: int = 14,
    ) -> Tuple[int, int]:
        """Retain temporarily unlisted Blizzard items up to retention_days.

        Zeroes min_buyout, qty, and num_auctions while preserving market_value,
        recent_value, historical, and last-seen ts. Deletes unlisted Blizzard rows
        older than retention_days. Guards against empty active_item_ids so an
        empty or broken poll never wipes an economy.
        """
        active_set = {int(i) for i in active_item_ids if int(i) > 0}
        if not active_set:
            return (0, 0)

        snap_ts = int(snapshot_ts)
        cutoff = snap_ts - int(retention_days) * 86400
        zeroed = 0
        expired_deleted = 0
        to_delete: List[Tuple[str, int]] = []
        to_zero: List[Tuple[str, int]] = []

        with self.conn:
            rows = self.conn.execute(
                """
                SELECT item_id, ts, min_buyout, qty, num_auctions
                FROM item_latest
                WHERE economy_key = ? AND source = 'blizzard'
                """,
                (economy_key,),
            ).fetchall()
            for r in rows:
                iid = int(r["item_id"])
                if iid in active_set:
                    continue
                r_ts = int(r["ts"])
                if r_ts > snap_ts:
                    continue
                if r_ts < cutoff:
                    to_delete.append((economy_key, iid))
                    expired_deleted += 1
                else:
                    if (
                        int(r["qty"]) > 0
                        or int(r["min_buyout"]) > 0
                        or int(r["num_auctions"]) > 0
                    ):
                        to_zero.append((economy_key, iid))
                        if int(r["qty"]) > 0 or int(r["min_buyout"]) > 0:
                            zeroed += 1

            if to_delete:
                self.conn.executemany(
                    "DELETE FROM item_latest WHERE economy_key = ? AND item_id = ? AND source = 'blizzard'",
                    to_delete,
                )
            if to_zero:
                self.conn.executemany(
                    """
                    UPDATE item_latest
                    SET min_buyout = 0, qty = 0, num_auctions = 0
                    WHERE economy_key = ? AND item_id = ? AND source = 'blizzard'
                    """,
                    to_zero,
                )

        return (zeroed, expired_deleted)

    def _read_heatmap_data(
        self, economy_key: str, *, include_cells: bool
    ) -> Tuple[
        Dict[int, Dict[str, Any]],
        Dict[int, List[Tuple[int, int, int, int, int]]],
    ]:
        """Single-pass PK-ordered read of heatmap_cells using a tuple cursor."""
        cur = self.conn.cursor()
        cur.row_factory = None
        cur.execute(
            """
            SELECT item_id, dow, hour, avg_price, min_price, avg_qty, sample_count
            FROM heatmap_cells
            WHERE economy_key = ?
            ORDER BY item_id ASC, dow ASC, hour ASC
            """,
            (economy_key,),
        )

        summaries: Dict[int, Dict[str, Any]] = {}
        cells_map: Dict[int, List[Tuple[int, int, int, int, int]]] = {}

        cur_item: Optional[int] = None
        cur_cells: List[Tuple[int, int, int, int, int]] = []
        total_samples = 0
        weighted_price_sum = 0
        weighted_qty_sum = 0
        weighted_pairs: List[Tuple[int, int]] = []
        hourly_sum = [0] * 24
        hourly_cnt = [0] * 24
        best_buy_slot = -1
        best_buy_dow = 0
        best_buy_hour = 0
        best_buy_p = 0
        best_buy_n = 0
        best_buy_q = 0
        best_sell_slot = -1
        best_sell_dow = 0
        best_sell_hour = 0
        best_sell_p = 0
        best_sell_n = 0
        best_sell_q = 0
        sqrt = math.sqrt

        def _flush_item() -> None:
            if cur_item is None:
                return
            if include_cells and cur_cells:
                cells_map[cur_item] = cur_cells
            if total_samples == 0:
                return
            avg_price_f = weighted_price_sum / total_samples
            avg_price = int(round(avg_price_f))
            avg_qty = int(round(weighted_qty_sum / total_samples))

            n_pairs = len(weighted_pairs)
            if n_pairs == 1:
                median_price = weighted_pairs[0][0]
                cv_pct = 0
            else:
                if avg_price_f > 0:
                    var_sum = 0.0
                    for p, n_w in weighted_pairs:
                        diff = p - avg_price_f
                        var_sum += n_w * (diff * diff)
                    cv_pct = int(
                        round((sqrt(var_sum / total_samples) / avg_price_f) * 100.0)
                    )
                else:
                    cv_pct = 0

                weighted_pairs.sort()
                pos_lo = (total_samples + 1) >> 1
                pos_hi = (total_samples + 2) >> 1
                cum = 0
                v_lo = 0
                has_lo = False
                v_hi = 0
                for v, w in weighted_pairs:
                    cum += w
                    if not has_lo and cum >= pos_lo:
                        v_lo = v
                        has_lo = True
                    if cum >= pos_hi:
                        v_hi = v
                        break
                if v_hi == v_lo:
                    median_price = v_lo
                else:
                    median_price = int(round((v_lo + v_hi) / 2.0))

            hourly_24: List[Optional[int]] = [
                int(round(s / c)) if c else None
                for s, c in zip(hourly_sum, hourly_cnt)
            ]

            best_buy = (
                {
                    "slot": best_buy_slot,
                    "dow": best_buy_dow,
                    "hour": best_buy_hour,
                    "price": best_buy_p,
                }
                if best_buy_slot >= 0
                else None
            )
            best_sell = (
                {
                    "slot": best_sell_slot,
                    "dow": best_sell_dow,
                    "hour": best_sell_hour,
                    "price": best_sell_p,
                }
                if best_sell_slot >= 0
                else None
            )

            summaries[cur_item] = {
                "item_id": cur_item,
                "avg_price": avg_price,
                "median_price": median_price,
                "avg_qty": avg_qty,
                "cv_pct": cv_pct,
                "total_samples": total_samples,
                "best_buy": best_buy,
                "best_sell": best_sell,
                "hourly_24": hourly_24,
            }

        for item_id, dow, hour, avg_p, min_p, avg_q, n in cur:
            if item_id != cur_item:
                _flush_item()
                cur_item = item_id
                cur_cells = []
                total_samples = 0
                weighted_price_sum = 0
                weighted_qty_sum = 0
                weighted_pairs = []
                hourly_sum = [0] * 24
                hourly_cnt = [0] * 24
                best_buy_slot = -1
                best_sell_slot = -1

            slot = dow * 24 + hour
            if include_cells:
                cur_cells.append((slot, avg_p, min_p, avg_q, n))

            if avg_p <= 0 or n <= 0:
                continue

            pn = avg_p * n
            total_samples += n
            weighted_price_sum += pn
            weighted_qty_sum += avg_q * n
            weighted_pairs.append((avg_p, n))
            hourly_sum[hour] += pn
            hourly_cnt[hour] += n

            if (
                best_buy_slot < 0
                or avg_p < best_buy_p
                or (
                    avg_p == best_buy_p
                    and (
                        n > best_buy_n
                        or (
                            n == best_buy_n
                            and (
                                avg_q > best_buy_q
                                or (avg_q == best_buy_q and slot < best_buy_slot)
                            )
                        )
                    )
                )
            ):
                best_buy_slot = slot
                best_buy_dow = dow
                best_buy_hour = hour
                best_buy_p = avg_p
                best_buy_n = n
                best_buy_q = avg_q

            if (
                best_sell_slot < 0
                or avg_p > best_sell_p
                or (
                    avg_p == best_sell_p
                    and (
                        n > best_sell_n
                        or (
                            n == best_sell_n
                            and (
                                avg_q > best_sell_q
                                or (avg_q == best_sell_q and slot < best_sell_slot)
                            )
                        )
                    )
                )
            ):
                best_sell_slot = slot
                best_sell_dow = dow
                best_sell_hour = hour
                best_sell_p = avg_p
                best_sell_n = n
                best_sell_q = avg_q

        _flush_item()
        cur.close()
        return summaries, cells_map

    def get_heatmap_summaries_and_cells(
        self, economy_key: str
    ) -> Tuple[
        Dict[int, Dict[str, Any]],
        Dict[int, List[Tuple[int, int, int, int, int]]],
    ]:
        """Compute HEAT24 summaries and collect sparse 7x24 cells in a single pass."""
        return self._read_heatmap_data(economy_key, include_cells=True)

    def compute_item_summaries(self, economy_key: str) -> Dict[int, Dict[str, Any]]:
        """Compute HEAT24 summary stats and best buy/sell windows per item."""
        summaries, _ = self._read_heatmap_data(economy_key, include_cells=False)
        return summaries

    def get_heatmap_cells(
        self, economy_key: str
    ) -> Dict[int, List[Tuple[int, int, int, int, int]]]:
        """Return sparse cells per item: {item_id: [(slot, avg_p, min_p, avg_q, n), ...]}."""
        cur = self.conn.cursor()
        cur.row_factory = None
        cur.execute(
            """
            SELECT item_id, dow, hour, avg_price, min_price, avg_qty, sample_count
            FROM heatmap_cells
            WHERE economy_key = ?
            ORDER BY item_id ASC, dow ASC, hour ASC
            """,
            (economy_key,),
        )
        out: Dict[int, List[Tuple[int, int, int, int, int]]] = {}
        for item_id, dow, hour, avg_p, min_p, avg_q, n in cur:
            bucket = out.get(item_id)
            cell = (dow * 24 + hour, avg_p, min_p, avg_q, n)
            if bucket is None:
                out[item_id] = [cell]
            else:
                bucket.append(cell)
        cur.close()
        return out

    def get_latest_items(self, economy_key: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT economy_key, item_id, ts, source,
                   min_buyout, market_value, historical, recent_value,
                   qty, num_auctions
            FROM item_latest
            WHERE economy_key = ? AND source = 'blizzard'
            ORDER BY item_id ASC
            """,
            (economy_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_snapshot_ts(self) -> int:
        """Return the newest snapshot timestamp across all economies in item_latest (0 if empty)."""
        row = self.conn.execute(
            "SELECT COALESCE(MAX(ts), 0) AS max_ts FROM item_latest"
        ).fetchone()
        return int(row["max_ts"]) if row and row["max_ts"] else 0

    def get_item_latest(
        self, economy_key: str, item_id: int
    ) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """
            SELECT economy_key, item_id, ts, source,
                   min_buyout, market_value, historical, recent_value,
                   qty, num_auctions
            FROM item_latest
            WHERE economy_key = ? AND item_id = ?
            """,
            (economy_key, int(item_id)),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_economies(self) -> List[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT economy_key FROM item_latest WHERE source = 'blizzard' ORDER BY economy_key ASC"
        ).fetchall()
        return [str(r["economy_key"]) for r in rows]

    def get_blizzard_snapshot_economies(
        self, now_ts: Optional[int] = None, retention_days: int = RETENTION_DAYS
    ) -> List[str]:
        """Return economies with Blizzard snapshots within retention_days."""
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        cutoff = ref_ts - int(retention_days) * 86400
        rows = self.conn.execute(
            """
            SELECT DISTINCT economy_key
            FROM snapshots
            WHERE source = 'blizzard' AND ts >= ?
            ORDER BY economy_key ASC
            """,
            (cutoff,),
        ).fetchall()
        return [str(r["economy_key"]) for r in rows]

    def get_chronological_history(
        self,
        economy_key: str,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return chronological <=24h hourly and 8-day daily prices from snapshots.

        - hist24: exact last 24 epoch hours [cur_hour - 23 .. cur_hour], picking
          the latest non-zero price (min_buyout if >0 else market_value) per
          (item_id, epoch_hour).
        - hist7d: exact last 8 UTC calendar days [cur_day - 7 .. cur_day] (full
          7 completed prior UTC days for dOff=1..7 backfill plus today), picking
          the daily closing/latest non-zero price (min_buyout if >0 else
          market_value) per (item_id, epoch_day).
        """
        ref_ts = int(now_ts) if now_ts is not None else int(time.time())
        cur_hour = int(ref_ts // 3600)
        start_hour = cur_hour - 23
        cur_day = int(ref_ts // 86400)
        start_day = cur_day - 7
        hist7d_days = 8

        cutoff_24h = start_hour * 3600
        cutoff_7d = start_day * 86400

        cur = self.conn.cursor()
        cur.row_factory = None

        hist24: Dict[int, List[Optional[int]]] = {}
        cur.execute(
            """
            SELECT
                item_id,
                CAST(ts / 3600 AS INTEGER) AS epoch_hour,
                MAX(ts) AS max_ts,
                min_buyout,
                market_value
            FROM snapshots
            WHERE economy_key = ?
              AND source = 'blizzard'
              AND ts >= ?
              AND ts <= ?
              AND (min_buyout > 0 OR market_value > 0)
            GROUP BY item_id, epoch_hour
            ORDER BY item_id ASC, epoch_hour ASC
            """,
            (economy_key, cutoff_24h, ref_ts),
        )
        for item_id, epoch_hour, _max_ts, min_b, mkt_v in cur:
            idx = int(epoch_hour) - start_hour
            if 0 <= idx < 24:
                price = int(min_b) if int(min_b) > 0 else int(mkt_v)
                if price > 0:
                    iid = int(item_id)
                    slots = hist24.get(iid)
                    if slots is None:
                        slots = [None] * 24
                        hist24[iid] = slots
                    slots[idx] = price

        hist7d: Dict[int, List[Optional[int]]] = {}
        cur.execute(
            """
            SELECT
                item_id,
                CAST(ts / 86400 AS INTEGER) AS epoch_day,
                MAX(ts) AS max_ts,
                min_buyout,
                market_value
            FROM snapshots
            WHERE economy_key = ?
              AND source = 'blizzard'
              AND ts >= ?
              AND ts <= ?
              AND (min_buyout > 0 OR market_value > 0)
            GROUP BY item_id, epoch_day
            ORDER BY item_id ASC, epoch_day ASC
            """,
            (economy_key, cutoff_7d, ref_ts),
        )
        for item_id, epoch_day, _max_ts, min_b, mkt_v in cur:
            idx = int(epoch_day) - start_day
            if 0 <= idx < hist7d_days:
                price = int(min_b) if int(min_b) > 0 else int(mkt_v)
                if price > 0:
                    iid = int(item_id)
                    slots = hist7d.get(iid)
                    if slots is None:
                        slots = [None] * hist7d_days
                        hist7d[iid] = slots
                    slots[idx] = price

        cur.close()
        return {
            "start_hour": start_hour,
            "cur_hour": cur_hour,
            "start_day": start_day,
            "cur_day": cur_day,
            "hist24": hist24,
            "hist7d": hist7d,
        }

    def get_economy_source_label(self, economy_key: str) -> str:
        rows = self.conn.execute(
            """
            SELECT DISTINCT source FROM snapshots
            WHERE economy_key = ? AND source = 'blizzard'
            ORDER BY source ASC
            """,
            (economy_key,),
        ).fetchall()
        sources = [str(r["source"]) for r in rows if r["source"]]
        if not sources:
            rows = self.conn.execute(
                "SELECT DISTINCT source FROM item_latest WHERE economy_key = ? AND source = 'blizzard' ORDER BY source ASC",
                (economy_key,),
            ).fetchall()
            sources = [str(r["source"]) for r in rows if r["source"]]
        return "+".join(sources) if sources else "unknown"

    def _set_meta_locked(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO builder_meta (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(key), str(value)),
        )

    def _delete_meta_prefix_locked(self, prefix: str) -> None:
        self.conn.execute(
            "DELETE FROM builder_meta WHERE key LIKE ?",
            (f"{prefix}%",),
        )

    def get_meta(self, key: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM builder_meta WHERE key = ?",
            (str(key),),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self._set_meta_locked(key, value)

    def get_http_cache(self, url: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT url, last_modified, etag, updated_at FROM http_cache WHERE url = ?",
            (url,),
        ).fetchone()
        return dict(row) if row is not None else None

    def set_http_cache(
        self,
        url: str,
        last_modified: Optional[str],
        etag: Optional[str],
        updated_at: Optional[int] = None,
    ) -> None:
        ts = int(updated_at) if updated_at is not None else int(time.time())
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO http_cache (url, last_modified, etag, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    last_modified = excluded.last_modified,
                    etag = excluded.etag,
                    updated_at = excluded.updated_at
                """,
                (url, last_modified, etag, ts),
            )

    def get_synced_github_packages(self) -> Dict[str, Dict[str, Any]]:
        """Return synced GitHub Release packages keyed by package_key."""
        rows = self.conn.execute(
            """
            SELECT package_key, kind, day_utc, hour_utc, sha256,
                   rows_count, bytes, synced_at
            FROM github_sync_packages
            ORDER BY package_key ASC
            """
        ).fetchall()
        return {str(r["package_key"]): dict(r) for r in rows}

    def _record_synced_github_package_locked(
        self,
        package_key: str,
        kind: str,
        day_utc: str,
        hour_utc: str,
        sha256: str,
        rows_count: int,
        byte_size: int,
        synced_at: Optional[int] = None,
    ) -> None:
        ts = int(synced_at) if synced_at is not None else int(time.time())
        self.conn.execute(
            """
            INSERT INTO github_sync_packages (
                package_key, kind, day_utc, hour_utc, sha256,
                rows_count, bytes, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(package_key) DO UPDATE SET
                kind = excluded.kind,
                day_utc = excluded.day_utc,
                hour_utc = excluded.hour_utc,
                sha256 = excluded.sha256,
                rows_count = excluded.rows_count,
                bytes = excluded.bytes,
                synced_at = excluded.synced_at
            """,
            (
                str(package_key),
                str(kind),
                str(day_utc),
                str(hour_utc or ""),
                str(sha256).lower(),
                max(0, int(rows_count)),
                max(0, int(byte_size)),
                ts,
            ),
        )

    def record_synced_github_package(
        self,
        package_key: str,
        kind: str,
        day_utc: str,
        hour_utc: str,
        sha256: str,
        rows_count: int,
        byte_size: int,
        synced_at: Optional[int] = None,
    ) -> None:
        """Upsert a synced GitHub package receipt into github_sync_packages."""
        if self.conn.in_transaction:
            self._record_synced_github_package_locked(
                package_key,
                kind,
                day_utc,
                hour_utc,
                sha256,
                rows_count,
                byte_size,
                synced_at,
            )
            return
        with self.conn:
            self._record_synced_github_package_locked(
                package_key,
                kind,
                day_utc,
                hour_utc,
                sha256,
                rows_count,
                byte_size,
                synced_at,
            )

    def prune_github_sync_packages(self, cutoff_day_utc: str) -> int:
        """Delete tracked GitHub day/hour packages older than cutoff_day_utc."""
        cutoff = str(cutoff_day_utc or "").strip()
        if not cutoff:
            return 0

        def _run() -> int:
            cur = self.conn.execute(
                """
                DELETE FROM github_sync_packages
                WHERE kind != 'meta' AND day_utc != '' AND day_utc < ?
                """,
                (cutoff,),
            )
            return int(cur.rowcount) if cur.rowcount > 0 else 0

        if self.conn.in_transaction:
            return _run()
        with self.conn:
            return _run()

    def export_snapshot_rows_for_range(
        self, start_ts: int, end_ts: int
    ) -> List[Tuple[Any, ...]]:
        """Export canonical 12-column snapshot rows in [start_ts, end_ts)."""
        cur = self.conn.cursor()
        cur.row_factory = None
        cur.execute(
            """
            SELECT
                economy_key, item_id, ts, dow, hour, source,
                min_buyout, market_value, historical, recent_value,
                qty, num_auctions
            FROM snapshots
            WHERE ts >= ? AND ts < ?
            ORDER BY ts ASC, economy_key ASC, item_id ASC
            """,
            (int(start_ts), int(end_ts)),
        )
        rows = cur.fetchall()
        cur.close()
        return rows

    def ingest_snapshot_rows_bulk(
        self, rows: Iterable[Tuple[Any, ...]]
    ) -> Tuple[int, Set[str]]:
        """Bulk INSERT OR REPLACE canonical 12-column snapshot tuples."""
        clean_rows: List[Tuple[Any, ...]] = []
        affected: Set[str] = set()
        for row in rows:
            if len(row) < 12:
                continue
            econ = str(row[0]).strip()
            item_id = int(row[1])
            if not econ or item_id <= 0:
                continue
            ts = int(row[2])
            dow = int(row[3])
            hour = int(row[4])
            source = str(row[5]).strip() or "blizzard"
            min_b = max(0, int(row[6]))
            mkt_v = max(0, int(row[7]))
            hist_v = max(0, int(row[8]))
            rec_v = max(0, int(row[9]))
            qty = max(0, int(row[10]))
            num_a = max(0, int(row[11]))
            clean_rows.append(
                (
                    econ,
                    item_id,
                    ts,
                    dow,
                    hour,
                    source,
                    min_b,
                    mkt_v,
                    hist_v,
                    rec_v,
                    qty,
                    num_a,
                )
            )
            affected.add(econ)

        if not clean_rows:
            return (0, set())

        def _run() -> None:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO snapshots (
                    economy_key, item_id, ts, dow, hour, source,
                    min_buyout, market_value, historical, recent_value,
                    qty, num_auctions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                clean_rows,
            )
            for econ in sorted(affected):
                self._set_meta_locked(f"heatmap_mode:{econ}", "dirty")
                self._set_meta_locked(f"historical_synced:{econ}", "")

        if self.conn.in_transaction:
            _run()
        else:
            with self.conn:
                _run()
        return (len(clean_rows), affected)

    def export_latest_meta_payload(self) -> Dict[str, Any]:
        """Export deterministic latest item_depth, item_velocity, and velocity_windows."""
        cur = self.conn.cursor()
        cur.row_factory = None

        cur.execute(
            """
            SELECT economy_key, item_id, ts, tiers_json
            FROM item_depth
            ORDER BY economy_key ASC, item_id ASC
            """
        )
        depth_rows = [
            [str(econ), int(iid), int(ts), str(tiers_json)]
            for econ, iid, ts, tiers_json in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT economy_key, item_id, est_daily_x1000,
                   obs_hours, confidence, raw_7d, updated_at
            FROM item_velocity
            ORDER BY economy_key ASC, item_id ASC
            """
        )
        vel_rows = [
            [
                str(econ),
                int(iid),
                int(est_daily_x1000),
                int(obs_hours),
                int(confidence),
                int(raw_7d),
                int(updated_at),
            ]
            for econ, iid, est_daily_x1000, obs_hours, confidence, raw_7d, updated_at in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT economy_key, ts, dt_hours
            FROM velocity_windows
            ORDER BY economy_key ASC, ts ASC
            """
        )
        win_rows = [
            [str(econ), int(ts), float(dt_hours)]
            for econ, ts, dt_hours in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT economy_key, item_id, ts, source,
                   min_buyout, market_value, historical, recent_value, qty, num_auctions
            FROM item_latest
            WHERE economy_key NOT IN (SELECT DISTINCT economy_key FROM snapshots)
            ORDER BY economy_key ASC, item_id ASC
            """
        )
        latest_only_rows = [
            [
                str(econ),
                int(iid),
                int(ts),
                str(source),
                int(min_b),
                int(mkt_v),
                int(hist_v),
                int(rec_v),
                int(qty),
                int(num_a),
            ]
            for econ, iid, ts, source, min_b, mkt_v, hist_v, rec_v, qty, num_a in cur.fetchall()
        ]
        cur.close()

        econs = sorted(
            {r[0] for r in depth_rows}
            | {r[0] for r in vel_rows}
            | {r[0] for r in win_rows}
        )
        latest_only_econs = sorted({r[0] for r in latest_only_rows})
        return {
            "schema_version": 2,
            "economies": econs,
            "item_depth": depth_rows,
            "item_velocity": vel_rows,
            "velocity_windows": win_rows,
            "latest_only_economies": latest_only_econs,
            "latest_only": latest_only_rows,
        }

    def ingest_latest_meta_payload(self, payload: Dict[str, Any]) -> None:
        """Ingest item_depth, item_velocity, velocity_windows, and latest-only houses from a meta payload."""
        if not isinstance(payload, dict):
            raise ValueError("meta payload must be a JSON object")

        raw_econs = payload.get("economies") or []
        declared_econs = {
            str(e).strip() for e in raw_econs if isinstance(e, str) and e.strip()
        }

        depth_tuples: List[Tuple[str, int, int, str]] = []
        depth_econs: Set[str] = set(declared_econs)
        for entry in payload.get("item_depth") or []:
            if isinstance(entry, dict):
                econ = str(entry.get("economy_key", "")).strip()
                iid = int(entry.get("item_id", 0) or 0)
                ts = int(entry.get("ts", 0) or 0)
                tiers_raw = entry.get("tiers_json")
                if tiers_raw is None and "tiers" in entry:
                    tiers_raw = json.dumps(entry["tiers"], separators=(",", ":"))
                tiers_json = str(tiers_raw or "[]")
            elif isinstance(entry, (list, tuple)) and len(entry) >= 4:
                econ = str(entry[0]).strip()
                iid = int(entry[1])
                ts = int(entry[2])
                tiers_json = str(entry[3])
            else:
                continue
            if not econ or iid <= 0:
                continue
            depth_econs.add(econ)
            depth_tuples.append((econ, iid, ts, tiers_json))

        vel_tuples: List[Tuple[str, int, int, int, int, int, int]] = []
        vel_econs: Set[str] = set(declared_econs)
        for entry in payload.get("item_velocity") or []:
            if isinstance(entry, dict):
                econ = str(entry.get("economy_key", "")).strip()
                iid = int(entry.get("item_id", 0) or 0)
                est = int(entry.get("est_daily_x1000", 0) or 0)
                obs_h = int(entry.get("obs_hours", 0) or 0)
                conf = int(entry.get("confidence", 0) or 0)
                raw_7d = int(entry.get("raw_7d", 0) or 0)
                upd = int(entry.get("updated_at", 0) or 0)
            elif isinstance(entry, (list, tuple)) and len(entry) >= 7:
                econ = str(entry[0]).strip()
                iid = int(entry[1])
                est = int(entry[2])
                obs_h = int(entry[3])
                conf = int(entry[4])
                raw_7d = int(entry[5])
                upd = int(entry[6])
            else:
                continue
            if not econ or iid <= 0:
                continue
            vel_econs.add(econ)
            vel_tuples.append((econ, iid, est, obs_h, conf, raw_7d, upd))

        win_tuples: List[Tuple[str, int, float]] = []
        win_econs: Set[str] = set(declared_econs)
        for entry in payload.get("velocity_windows") or []:
            if isinstance(entry, dict):
                econ = str(entry.get("economy_key", "")).strip()
                ts = int(entry.get("ts", 0) or 0)
                dt_h = float(entry.get("dt_hours", 0.0) or 0.0)
            elif isinstance(entry, (list, tuple)) and len(entry) >= 3:
                econ = str(entry[0]).strip()
                ts = int(entry[1])
                dt_h = float(entry[2])
            else:
                continue
            if not econ or ts <= 0:
                continue
            win_econs.add(econ)
            win_tuples.append((econ, ts, dt_h))

        latest_only_econs: Set[str] = {
            str(e).strip()
            for e in (payload.get("latest_only_economies") or [])
            if isinstance(e, str) and str(e).strip()
        }
        latest_only_tuples: List[Tuple[str, int, int, str, int, int, int, int, int, int]] = []
        for entry in payload.get("latest_only") or []:
            if isinstance(entry, dict):
                econ = str(entry.get("economy_key", "")).strip()
                iid = int(entry.get("item_id", 0) or 0)
                ts = int(entry.get("ts", 0) or 0)
                src = str(entry.get("source", "blizzard") or "blizzard").strip() or "blizzard"
                min_b = max(0, int(entry.get("min_buyout", 0) or 0))
                mkt_v = max(0, int(entry.get("market_value", 0) or 0))
                hist_v = max(0, int(entry.get("historical", 0) or 0))
                rec_v = max(0, int(entry.get("recent_value", 0) or 0))
                qty = max(0, int(entry.get("qty", 0) or 0))
                num_a = max(0, int(entry.get("num_auctions", 0) or 0))
            elif isinstance(entry, (list, tuple)) and len(entry) >= 10:
                econ = str(entry[0]).strip()
                iid = int(entry[1])
                ts = int(entry[2])
                src = str(entry[3] or "blizzard").strip() or "blizzard"
                min_b = max(0, int(entry[4]))
                mkt_v = max(0, int(entry[5]))
                hist_v = max(0, int(entry[6]))
                rec_v = max(0, int(entry[7]))
                qty = max(0, int(entry[8]))
                num_a = max(0, int(entry[9]))
            else:
                continue
            if not econ or iid <= 0 or ts <= 0:
                continue
            latest_only_econs.add(econ)
            latest_only_tuples.append(
                (econ, iid, ts, src, min_b, mkt_v, hist_v, rec_v, qty, num_a)
            )

        def _run() -> None:
            for econ in sorted(depth_econs):
                self.conn.execute(
                    "DELETE FROM item_depth WHERE economy_key = ?", (econ,)
                )
            if depth_tuples:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO item_depth (
                        economy_key, item_id, ts, tiers_json
                    ) VALUES (?, ?, ?, ?)
                    """,
                    depth_tuples,
                )

            for econ in sorted(vel_econs):
                self.conn.execute(
                    "DELETE FROM item_velocity WHERE economy_key = ?", (econ,)
                )
            if vel_tuples:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO item_velocity (
                        economy_key, item_id, est_daily_x1000,
                        obs_hours, confidence, raw_7d, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    vel_tuples,
                )

            for econ in sorted(win_econs):
                self.conn.execute(
                    "DELETE FROM velocity_windows WHERE economy_key = ?", (econ,)
                )
            if win_tuples:
                self.conn.executemany(
                    """
                    INSERT OR REPLACE INTO velocity_windows (
                        economy_key, ts, dt_hours
                    ) VALUES (?, ?, ?)
                    """,
                    win_tuples,
                )

            if latest_only_econs or latest_only_tuples:
                snap_econs = {
                    str(r[0])
                    for r in self.conn.execute(
                        "SELECT DISTINCT economy_key FROM snapshots"
                    ).fetchall()
                }
                for econ in sorted(latest_only_econs - snap_econs):
                    self.conn.execute(
                        "DELETE FROM item_latest WHERE economy_key = ?", (econ,)
                    )
                filtered_latest_only = [
                    row for row in latest_only_tuples if row[0] not in snap_econs
                ]
                if filtered_latest_only:
                    self.conn.executemany(
                        """
                        INSERT OR REPLACE INTO item_latest (
                            economy_key, item_id, ts, source,
                            min_buyout, market_value, historical, recent_value,
                            qty, num_auctions
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        filtered_latest_only,
                    )

        if self.conn.in_transaction:
            _run()
        else:
            with self.conn:
                _run()

    def rebuild_derived_tables(
        self,
        economies: Iterable[str],
        now_ts: Optional[int] = None,
        retention_days: int = RETENTION_DAYS,
    ) -> None:
        """Recompute item_latest, historical medians, and heatmap_cells from snapshots."""
        econ_list = sorted({str(e).strip() for e in economies if str(e).strip()})
        if not econ_list:
            return

        if now_ts is not None:
            ref_ts = int(now_ts)
        else:
            placeholders = ",".join("?" for _ in econ_list)
            row = self.conn.execute(
                f"SELECT MAX(ts) AS max_ts FROM snapshots WHERE economy_key IN ({placeholders})",
                tuple(econ_list),
            ).fetchone()
            ref_ts = (
                int(row["max_ts"])
                if row is not None and row["max_ts"] is not None
                else int(time.time())
            )

        for econ in econ_list:
            with self.conn:
                self.conn.execute(
                    "DELETE FROM item_latest WHERE economy_key = ?",
                    (econ,),
                )
                self.conn.execute(
                    """
                    WITH ranked AS (
                        SELECT
                            economy_key, item_id, ts, source,
                            min_buyout, market_value, historical, recent_value,
                            qty, num_auctions,
                            ROW_NUMBER() OVER (
                                PARTITION BY economy_key, item_id
                                ORDER BY ts DESC,
                                         CASE WHEN source = 'blizzard' THEN 0 ELSE 1 END ASC
                            ) AS rn
                        FROM snapshots
                        WHERE economy_key = ?
                    )
                    INSERT INTO item_latest (
                        economy_key, item_id, ts, source,
                        min_buyout, market_value, historical, recent_value,
                        qty, num_auctions
                    )
                    SELECT
                        economy_key, item_id, ts, source,
                        min_buyout, market_value, historical, recent_value,
                        qty, num_auctions
                    FROM ranked
                    WHERE rn = 1
                    """,
                    (econ,),
                )
                self._set_meta_locked(f"heatmap_mode:{econ}", "dirty")
                self._set_meta_locked(f"historical_synced:{econ}", "")

            self.recompute_blizzard_historical(
                economy_key=econ,
                now_ts=ref_ts,
                retention_days=retention_days,
            )
            self.rebuild_heatmaps(
                economy_key=econ,
                now_ts=ref_ts,
                retention_days=retention_days,
            )

    def get_status(self) -> Dict[str, Any]:
        """Collect exact status metrics across all economies."""
        economies = self.get_economies()
        econ_info: Dict[str, Dict[str, Any]] = {}
        for econ in economies:
            snap_stats = self.conn.execute(
                """
                SELECT
                    COUNT(*) AS snapshot_rows,
                    COUNT(DISTINCT CAST(ts / 3600 AS INTEGER)) AS hour_buckets,
                    COUNT(DISTINCT CAST(ts / 86400 AS INTEGER)) AS day_buckets,
                    MIN(ts) AS min_ts,
                    MAX(ts) AS max_ts
                FROM snapshots
                WHERE economy_key = ?
                """,
                (econ,),
            ).fetchone()
            latest_cnt = self.conn.execute(
                "SELECT COUNT(*) AS c, MAX(ts) AS max_ts FROM item_latest WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            heat_stats = self.conn.execute(
                "SELECT COUNT(*) AS cells, COUNT(DISTINCT item_id) AS items FROM heatmap_cells WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            depth_stats = self.conn.execute(
                "SELECT COUNT(*) AS items, MAX(ts) AS max_ts FROM item_depth WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            prev_lot_stats = self.conn.execute(
                "SELECT COUNT(*) AS lots, MAX(ts) AS max_ts FROM prev_blizzard_lots WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            vel_stats = self.conn.execute(
                "SELECT COUNT(*) AS items, COALESCE(MAX(obs_hours), 0) AS obs_hours FROM item_velocity WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            vel_obs_stats = self.conn.execute(
                "SELECT COUNT(*) AS obs_rows, COUNT(DISTINCT ts) AS obs_ts_count FROM velocity_obs WHERE economy_key = ?",
                (econ,),
            ).fetchone()
            vel_obs_hours = max(
                int(vel_stats["obs_hours"]),
                self.get_velocity_obs_hours(econ),
            )
            last_run = self.conn.execute(
                """
                SELECT started_at, finished_at, source, snapshot_ts, items_ingested, status, message
                FROM sync_runs
                WHERE economy_key = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (econ,),
            ).fetchone()
            econ_info[econ] = {
                "snapshot_rows": int(snap_stats["snapshot_rows"]),
                "hour_buckets": int(snap_stats["hour_buckets"]),
                "day_buckets": int(snap_stats["day_buckets"]),
                "min_ts": snap_stats["min_ts"],
                "max_ts": snap_stats["max_ts"],
                "latest_items": int(latest_cnt["c"]),
                "latest_ts": latest_cnt["max_ts"],
                "heatmap_cells": int(heat_stats["cells"]),
                "heatmap_items": int(heat_stats["items"]),
                "depth_items": int(depth_stats["items"]),
                "depth_ts": depth_stats["max_ts"],
                "prev_lots": int(prev_lot_stats["lots"]),
                "prev_lots_ts": prev_lot_stats["max_ts"],
                "velocity_items": int(vel_stats["items"]),
                "velocity_obs_hours": vel_obs_hours,
                "velocity_obs_rows": int(vel_obs_stats["obs_rows"]),
                "velocity_obs_ts_count": int(vel_obs_stats["obs_ts_count"]),
                "source": self.get_economy_source_label(econ),
                "last_run": dict(last_run) if last_run is not None else None,
            }

        total_runs = self.conn.execute(
            "SELECT COUNT(*) AS c FROM sync_runs"
        ).fetchone()["c"]
        return {
            "db_path": str(self.db_path),
            "economies": econ_info,
            "total_sync_runs": int(total_runs),
        }

    def get_system_telemetry(self) -> Dict[str, Any]:
        """Collect SQLite storage, schema, table row/column stats, and sync_runs summary."""
        page_size = int(self.conn.execute("PRAGMA page_size;").fetchone()[0])
        page_count = int(self.conn.execute("PRAGMA page_count;").fetchone()[0])
        freelist = int(self.conn.execute("PRAGMA freelist_count;").fetchone()[0])
        jmode_row = self.conn.execute("PRAGMA journal_mode;").fetchone()
        journal_mode = str(jmode_row[0]).lower() if jmode_row is not None else "unknown"

        db_bytes = 0
        wal_bytes = 0
        shm_bytes = 0
        db_str = str(self.db_path)
        if db_str != ":memory:":
            try:
                if self.db_path.is_file():
                    db_bytes = int(self.db_path.stat().st_size)
                wal_path = Path(db_str + "-wal")
                if wal_path.is_file():
                    wal_bytes = int(wal_path.stat().st_size)
                shm_path = Path(db_str + "-shm")
                if shm_path.is_file():
                    shm_bytes = int(shm_path.stat().st_size)
            except OSError:
                pass

        table_names = [
            str(r[0])
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name ASC"
            ).fetchall()
        ]
        tables_info: List[Dict[str, Any]] = []
        for tname in table_names:
            quoted_t = '"' + tname.replace('"', '""') + '"'
            row_cnt = int(
                self.conn.execute(f"SELECT COUNT(*) FROM {quoted_t}").fetchone()[0]
            )
            if tname == "github_sync_packages" and row_cnt == 0:
                continue
            col_rows = self.conn.execute(f"PRAGMA table_info({quoted_t})").fetchall()
            col_names = [str(c[1]) for c in col_rows]
            tables_info.append(
                {
                    "name": tname,
                    "rows": row_cnt,
                    "cols": len(col_names),
                    "fields": ", ".join(col_names),
                }
            )

        run_counts = {
            "total": 0,
            "blizzard": 0,
            "error": 0,
        }
        for r in self.conn.execute(
            "SELECT source, status, COUNT(*) AS c FROM sync_runs GROUP BY source, status"
        ).fetchall():
            cnt = int(r["c"])
            src = str(r["source"] or "")
            st = str(r["status"] or "")
            run_counts["total"] += cnt
            if st == "error":
                run_counts["error"] += cnt
            elif st == "ok" and src == "blizzard":
                run_counts["blizzard"] += cnt

        err_row = self.conn.execute(
            """
            SELECT finished_at, source, message
            FROM sync_runs
            WHERE status = 'error'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        last_error = ""
        last_error_at = 0
        if err_row is not None:
            last_error_at = int(err_row["finished_at"] or 0)
            raw_err = f"[{err_row['source']}] {err_row['message'] or 'error'}"
            ascii_err = raw_err.encode("ascii", errors="replace").decode("ascii")
            last_error = ascii_err[:160]

        snap_dist: Dict[str, int] = {}
        for r in self.conn.execute(
            "SELECT source, COUNT(DISTINCT ts) AS c FROM snapshots GROUP BY source"
        ).fetchall():
            snap_dist[str(r["source"] or "")] = int(r["c"])

        return {
            "db_path": db_str,
            "db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "shm_bytes": shm_bytes,
            "page_size": page_size,
            "page_count": page_count,
            "freelist": freelist,
            "journal_mode": journal_mode,
            "tables": tables_info,
            "total_runs": run_counts["total"],
            "blizzard_runs": run_counts["blizzard"],
            "error_runs": run_counts["error"],
            "last_error": last_error,
            "last_error_at": last_error_at,
            "distinct_snapshots": snap_dist,
        }

    def vacuum(self) -> Dict[str, int]:
        """Checkpoint WAL and VACUUM the SQLite file to reclaim free space."""
        db_str = str(self.db_path)
        before = 0
        if db_str != ":memory:" and self.db_path.is_file():
            before = int(self.db_path.stat().st_size)
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        self.conn.execute("VACUUM;")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        after = before
        if db_str != ":memory:" and self.db_path.is_file():
            after = int(self.db_path.stat().st_size)
        return {"bytes_before": before, "bytes_after": after}
