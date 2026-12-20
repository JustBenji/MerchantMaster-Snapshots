"""Blizzard Official Game Data API poller for WoW: Forever (pure stdlib)."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import gzip
import http.client
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.error
import urllib.parse
import urllib.request

from .config import (
    DEFAULT_BLIZZARD_REGION,
    HouseKey,
    get_blizzard_credentials,
)
from .db import MAX_DEPTH_TIERS, SnapshotDB
from .raw_archive import write_raw_snapshot_archive

HttpResponse = Tuple[int, Dict[str, str], bytes]
HttpTransport = Callable[[str, str, Dict[str, str], Optional[bytes], float], HttpResponse]

RawLot = Tuple[int, int, int, int, str, int]  # (auction_id, item_id, unit_price, qty, time_left, is_commodity)


def _default_transport(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read()
            return int(resp.status), resp_headers, raw
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        raw = exc.read() if exc.fp is not None else b""
        return int(exc.code), resp_headers, raw
    except http.client.HTTPException as exc:
        raise RuntimeError(
            f"Blizzard HTTP transport error ({type(exc).__name__})"
        ) from exc


def _decode_json_body(headers: Dict[str, str], body: bytes) -> Any:
    if not body:
        return {}
    enc = headers.get("content-encoding", "").lower()
    try:
        data = gzip.decompress(body) if "gzip" in enc else body
        return json.loads(data.decode("utf-8"))
    except (OSError, EOFError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(
            f"Blizzard API returned invalid response body ({type(exc).__name__})"
        ) from exc


def _parse_last_modified(header_val: Optional[str], fallback_ts: int) -> int:
    if not header_val:
        return fallback_ts
    try:
        dt = parsedate_to_datetime(header_val)
        return int(dt.timestamp())
    except Exception:
        return fallback_ts


def _extract_id_from_entry(entry: Dict[str, Any]) -> Optional[int]:
    if "id" in entry and isinstance(entry["id"], int):
        return int(entry["id"])
    key_href = ""
    if isinstance(entry.get("key"), dict):
        key_href = str(entry["key"].get("href", ""))
    elif isinstance(entry.get("href"), str):
        key_href = entry["href"]
    if key_href:
        path = urllib.parse.urlparse(key_href).path.rstrip("/")
        tail = path.rsplit("/", 1)[-1]
        if tail.isdigit():
            return int(tail)
    return None


def _extract_localized_name(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for loc in ("en_US", "en_GB"):
            v = val.get(loc)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for v in val.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


_STD_TIME_LEFTS = ("LONG", "VERY_LONG", "MEDIUM", "SHORT")


def _parse_blizzard_auctions(
    non_comm_auctions: Optional[List[Dict[str, Any]]] = None,
    comm_auctions: Optional[List[Dict[str, Any]]] = None,
    *,
    include_items: bool = True,
    include_lots: bool = True,
) -> Tuple[List[Dict[str, Any]], List[RawLot]]:
    """Single-pass aggregation and raw lot extraction over Blizzard auction lists."""
    lots_by_item: Dict[int, List[Tuple[int, int]]] = {}
    comm_item_ids: Set[int] = set()
    raw_lots: List[RawLot] = []

    if non_comm_auctions:
        for a in non_comm_auctions:
            if not isinstance(a, dict):
                continue
            item_obj = a.get("item")
            if not isinstance(item_obj, dict):
                continue
            item_id = int(item_obj.get("id", 0) or 0)
            if item_id <= 0:
                continue
            qty = max(1, int(a.get("quantity", 1) or 1))
            buyout = int(a.get("buyout", 0) or 0)
            if buyout <= 0:
                continue
            unit_price = max(1, int(round(buyout / qty)))
            if include_items:
                bucket = lots_by_item.get(item_id)
                if bucket is None:
                    lots_by_item[item_id] = [(unit_price, qty)]
                else:
                    bucket.append((unit_price, qty))
            if include_lots:
                auction_id = int(a.get("id", 0) or 0)
                if auction_id > 0:
                    raw_tl = a.get("time_left")
                    if raw_tl in _STD_TIME_LEFTS:
                        time_left = raw_tl
                    else:
                        time_left = str(raw_tl or "").strip().upper()
                    raw_lots.append((auction_id, item_id, unit_price, qty, time_left, 0))

    if comm_auctions:
        for a in comm_auctions:
            if not isinstance(a, dict):
                continue
            item_obj = a.get("item")
            if not isinstance(item_obj, dict):
                continue
            item_id = int(item_obj.get("id", 0) or 0)
            if item_id <= 0:
                continue
            qty = max(1, int(a.get("quantity", 1) or 1))
            unit_price = int(a.get("unit_price", 0) or 0)
            if unit_price <= 0:
                continue
            comm_item_ids.add(item_id)
            if include_items:
                bucket = lots_by_item.get(item_id)
                if bucket is None:
                    lots_by_item[item_id] = [(unit_price, qty)]
                else:
                    bucket.append((unit_price, qty))
            if include_lots:
                auction_id = int(a.get("id", 0) or 0)
                if auction_id > 0:
                    raw_tl = a.get("time_left")
                    if raw_tl in _STD_TIME_LEFTS:
                        time_left = raw_tl
                    else:
                        time_left = str(raw_tl or "").strip().upper()
                    raw_lots.append((auction_id, item_id, unit_price, qty, time_left, 1))

    if not include_items:
        return [], raw_lots

    results: List[Dict[str, Any]] = []
    for item_id in sorted(lots_by_item.keys()):
        lots = lots_by_item[item_id]
        lots.sort(key=lambda pair: pair[0])
        min_buyout = lots[0][0]
        total_qty = sum(q for _, q in lots)

        # Collapse identical unit prices into exact ascending rungs first so a real
        # supply level split across many small auctions is never misclassified as dust.
        exact_rungs: List[Tuple[int, int]] = []
        for unit_p, q in lots:
            if exact_rungs and exact_rungs[-1][0] == unit_p:
                exact_rungs[-1] = (unit_p, exact_rungs[-1][1] + q)
            else:
                exact_rungs.append((unit_p, q))

        # Cumulative micro-front outlier trim: skip consecutive thin front rungs while
        # cumulative qty <= max(2, min(10, total_qty // 50)) (never trimming the whole
        # book when total_qty <= 2 or >20% of tiny books, or when a single price level
        # holds real supply) whenever the non-dust anchor rung sits >= 15% higher.
        clean_rungs = exact_rungs
        if len(exact_rungs) >= 2 and total_qty > 2:
            max_trim_qty = min(max(2, min(10, total_qty // 50)), (total_qty - 1) // 5)
            if max_trim_qty >= 1:
                cum_qty = 0
                anchor_idx = 0
                for idx, (_, rq) in enumerate(exact_rungs):
                    if cum_qty + rq <= max_trim_qty and idx + 1 < len(exact_rungs):
                        cum_qty += rq
                        anchor_idx = idx + 1
                    else:
                        break
                if anchor_idx > 0:
                    anchor_price = exact_rungs[anchor_idx][0]
                    trim_idx = 0
                    while (
                        trim_idx < anchor_idx
                        and anchor_price >= int(math.ceil(exact_rungs[trim_idx][0] * 1.15))
                    ):
                        trim_idx += 1
                    if trim_idx > 0:
                        clean_rungs = exact_rungs[trim_idx:]

        clean_qty = sum(q for _, q in clean_rungs) or total_qty
        target_qty = max(1, int(math.ceil(clean_qty * 0.30)))

        remaining = target_qty
        weighted_sum = 0
        for unit_p, q in clean_rungs:
            take = q if q <= remaining else remaining
            weighted_sum += unit_p * take
            remaining -= take
            if remaining <= 0:
                break
        market_value = max(1, int(round(weighted_sum / target_qty)))

        # Bucketed depth tiers: keep rungs 1-3 exact for front-of-book bait detection,
        # then merge rungs > 3 into 1% relative price buckets up to MAX_DEPTH_TIERS
        # so 6x 1c layering collapses into one rung instead of blinding real supply.
        depth_tiers: List[Tuple[int, int]] = []
        bucket_limit = 0
        bucket_qty = 0
        bucket_cost = 0
        for unit_p, q in exact_rungs:
            if len(depth_tiers) < 3:
                depth_tiers.append((unit_p, q))
                continue
            if bucket_qty == 0:
                if len(depth_tiers) >= MAX_DEPTH_TIERS:
                    break
                bucket_limit = unit_p + max(1, unit_p // 100)
                bucket_qty = q
                bucket_cost = unit_p * q
            elif unit_p <= bucket_limit:
                bucket_qty += q
                bucket_cost += unit_p * q
            else:
                depth_tiers.append((max(1, int(round(bucket_cost / bucket_qty))), bucket_qty))
                if len(depth_tiers) >= MAX_DEPTH_TIERS:
                    bucket_qty = 0
                    break
                bucket_limit = unit_p + max(1, unit_p // 100)
                bucket_qty = q
                bucket_cost = unit_p * q
        if bucket_qty > 0 and len(depth_tiers) < MAX_DEPTH_TIERS:
            depth_tiers.append((max(1, int(round(bucket_cost / bucket_qty))), bucket_qty))

        results.append(
            {
                "item_id": item_id,
                "min_buyout": min_buyout,
                "market_value": market_value,
                # Populated over trailing 30d Blizzard window by SnapshotDB.recompute_blizzard_historical().
                "historical": 0,
                "recent_value": market_value,
                "qty": total_qty,
                "num_auctions": len(lots),
                "depth_tiers": depth_tiers,
                "is_commodity": 1 if item_id in comm_item_ids else 0,
            }
        )

    return results, raw_lots


def extract_blizzard_lots(
    non_comm_auctions: Optional[List[Dict[str, Any]]] = None,
    comm_auctions: Optional[List[Dict[str, Any]]] = None,
) -> List[RawLot]:
    """Extract active raw lots as (auction_id, item_id, unit_price, qty, time_left, is_commodity)."""
    _, lots = _parse_blizzard_auctions(
        non_comm_auctions, comm_auctions, include_items=False, include_lots=True
    )
    return lots


def aggregate_blizzard_auctions(
    non_comm_auctions: Optional[List[Dict[str, Any]]] = None,
    comm_auctions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Aggregate raw Blizzard non-commodity and commodity auction lists.

    Computes per-item:
      - min_buyout: minimum unit price across lots
      - market_value: lowest-30%-by-quantity weighted average (trimmed mean)
      - historical: 0 on single-poll rows; SnapshotDB.recompute_blizzard_historical()
        populates item_latest.historical over the trailing 30-day Blizzard window
      - qty: total units listed
      - num_auctions: total auction lots
      - depth_tiers: cheapest up to 10 ascending (unit_price, total_qty) tiers
        (rungs 1-3 exact, rungs >3 merged into 1% relative price buckets)
    """
    items, _ = _parse_blizzard_auctions(
        non_comm_auctions, comm_auctions, include_items=True, include_lots=False
    )
    return items


class BlizzardForeverClient:
    """Stdlib HTTP client for WoW: Forever Game Data Auction endpoints."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        region: str = DEFAULT_BLIZZARD_REGION,
        db: Optional[SnapshotDB] = None,
        transport: Optional[HttpTransport] = None,
        timeout: float = 30.0,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self.region = region.lower().strip() or DEFAULT_BLIZZARD_REGION
        self.namespace = f"dynamic-forever-{self.region}"
        self.api_base = f"https://{self.region}.api.blizzard.com"
        self.oauth_url = "https://oauth.battle.net/token"
        self._db = db
        self._transport = transport or _default_transport
        self._timeout = timeout
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def __repr__(self) -> str:
        return (
            f"BlizzardForeverClient(region={self.region!r}, "
            f"namespace={self.namespace!r})"
        )

    def _get_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        basic_raw = f"{self._client_id}:{self._client_secret}".encode("utf-8")
        basic_b64 = base64.b64encode(basic_raw).decode("ascii")
        headers = {
            "Authorization": f"Basic {basic_b64}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip",
        }
        status, resp_headers, body = self._transport(
            "POST",
            self.oauth_url,
            headers,
            b"grant_type=client_credentials",
            self._timeout,
        )
        if status != 200:
            raise RuntimeError(f"Blizzard OAuth token request failed (HTTP {status})")
        payload = _decode_json_body(resp_headers, body)
        if not isinstance(payload, dict):
            raise RuntimeError("Blizzard OAuth response was not a JSON object")
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("Blizzard OAuth response missing access_token")
        expires_in = int(payload.get("expires_in", 3600) or 3600)
        self._token = str(token)
        self._token_expires_at = now + expires_in
        return self._token

    def _build_api_url(self, path: str, locale: Optional[str] = None) -> str:
        sep = "&" if "?" in path else "?"
        url = f"{self.api_base}{path}{sep}namespace={urllib.parse.quote(self.namespace)}"
        if locale:
            url += f"&locale={urllib.parse.quote(locale)}"
        return url

    def _build_auth_headers(
        self,
        token: str,
        url: str,
        use_cache: bool,
        bypass_cache: bool,
    ) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept-Encoding": "gzip",
            "Accept": "application/json",
        }
        if use_cache and not bypass_cache and self._db is not None:
            cached = self._db.get_http_cache(url)
            if cached:
                if cached.get("last_modified"):
                    headers["If-Modified-Since"] = str(cached["last_modified"])
                if cached.get("etag"):
                    headers["If-None-Match"] = str(cached["etag"])
        return headers

    def _http_get_decoded(
        self,
        path: str,
        url: str,
        headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Optional[Any]]:
        """Execute HTTP GET and decode gzip/JSON without touching SQLite (thread-safe)."""
        status, resp_headers, body = self._transport(
            "GET", url, headers, None, self._timeout
        )
        if status == 304:
            return 304, resp_headers, None
        if status == 404:
            return 404, resp_headers, None
        if status != 200:
            raise RuntimeError(f"Blizzard API request failed (HTTP {status}) for {path}")

        decoded = _decode_json_body(resp_headers, body)
        return 200, resp_headers, decoded

    def _api_get(
        self,
        path: str,
        use_cache: bool = True,
        locale: Optional[str] = None,
        bypass_cache: bool = False,
        commit_cache: bool = True,
    ) -> Tuple[int, Dict[str, str], Optional[Any]]:
        url = self._build_api_url(path, locale=locale)
        token = self._get_token()
        headers = self._build_auth_headers(
            token, url, use_cache=use_cache, bypass_cache=bypass_cache
        )
        status, resp_headers, decoded = self._http_get_decoded(path, url, headers)
        if status == 200 and use_cache and commit_cache and self._db is not None:
            self._db.set_http_cache(
                url,
                resp_headers.get("last-modified"),
                resp_headers.get("etag"),
            )
        return status, resp_headers, decoded

    def list_rulesets(self) -> List[int]:
        status, _, payload = self._api_get("/data/wow/ruleset/index", use_cache=False)
        if status != 200 or not isinstance(payload, dict):
            return []
        entries = payload.get("rulesets") or payload.get("ruleset") or []
        ids: List[int] = []
        for entry in entries:
            if isinstance(entry, dict):
                rid = _extract_id_from_entry(entry)
                if rid is not None:
                    ids.append(rid)
        return sorted(set(ids))

    def get_ruleset_detail(self, ruleset_id: int) -> Dict[str, Any]:
        rid = int(ruleset_id)
        status, _, payload = self._api_get(
            f"/data/wow/ruleset/{rid}", use_cache=False, locale="en_US"
        )
        if status != 200 or not isinstance(payload, dict):
            return {"id": rid, "name": "", "status": ""}
        status_obj = payload.get("status")
        status_name = ""
        if isinstance(status_obj, dict):
            status_name = _extract_localized_name(status_obj.get("name")) or str(
                status_obj.get("type", "")
            )
        return {
            "id": rid,
            "name": _extract_localized_name(payload.get("name")),
            "status": status_name,
        }

    def list_house_details(self, ruleset_id: int) -> List[Dict[str, Any]]:
        # Trailing slash is required on Forever ruleset auctions index.
        status, _, payload = self._api_get(
            f"/data/wow/ruleset/{int(ruleset_id)}/auctions/",
            use_cache=False,
            locale="en_US",
        )
        if status != 200 or not isinstance(payload, dict):
            return []
        entries = (
            payload.get("auctions")
            or payload.get("auction_houses")
            or payload.get("houses")
            or []
        )
        by_id: Dict[int, Dict[str, Any]] = {}
        for entry in entries:
            if isinstance(entry, dict):
                hid = _extract_id_from_entry(entry)
                if hid is not None:
                    by_id[hid] = {
                        "id": hid,
                        "name": _extract_localized_name(entry.get("name")),
                    }
        return [by_id[hid] for hid in sorted(by_id.keys())]

    def list_houses(self, ruleset_id: int) -> List[int]:
        # Trailing slash is required on Forever ruleset auctions index.
        status, _, payload = self._api_get(
            f"/data/wow/ruleset/{int(ruleset_id)}/auctions/", use_cache=False
        )
        if status != 200 or not isinstance(payload, dict):
            return []
        entries = (
            payload.get("auctions")
            or payload.get("auction_houses")
            or payload.get("houses")
            or []
        )
        ids: List[int] = []
        for entry in entries:
            if isinstance(entry, dict):
                hid = _extract_id_from_entry(entry)
                if hid is not None:
                    ids.append(hid)
        return sorted(set(ids))

    def discover_houses(self) -> Dict[str, Any]:
        """Discover all rulesets and auction houses for this region/namespace."""
        rulesets_out: List[Dict[str, Any]] = []
        for rid in self.list_rulesets():
            detail = self.get_ruleset_detail(rid)
            houses = self.list_house_details(rid)
            rulesets_out.append(
                {
                    "id": rid,
                    "name": detail.get("name", ""),
                    "status": detail.get("status", ""),
                    "houses": houses,
                }
            )
        return {
            "region": self.region,
            "namespace": self.namespace,
            "rulesets": rulesets_out,
        }

    def fetch_house_snapshot(
        self,
        ruleset_id: int,
        house_id: int,
        bypass_cache: bool = False,
        include_lots: bool = True,
        include_raw_payloads: bool = False,
    ) -> Dict[str, Any]:
        """Fetch non-commodity and commodity endpoints for one (ruleset, house)."""
        now_ts = int(time.time())
        nc_path = f"/data/wow/ruleset/{int(ruleset_id)}/auctions/{int(house_id)}"
        c_path = f"{nc_path}/commodities"
        nc_url = self._build_api_url(nc_path)
        c_url = self._build_api_url(c_path)

        # Pre-fetch OAuth token and read SQLite http_cache on main thread before parallel HTTP.
        token = self._get_token()
        nc_req_headers = self._build_auth_headers(
            token, nc_url, use_cache=True, bypass_cache=bypass_cache
        )
        c_req_headers = self._build_auth_headers(
            token, c_url, use_cache=True, bypass_cache=bypass_cache
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_nc = pool.submit(self._http_get_decoded, nc_path, nc_url, nc_req_headers)
            f_c = pool.submit(self._http_get_decoded, c_path, c_url, c_req_headers)
            nc_status, nc_headers, nc_payload = f_nc.result()
            c_status, c_headers, c_payload = f_c.result()

        updated_non_commodities = (nc_status == 200)
        updated_commodities = (c_status == 200)

        if (nc_status == 304 and c_status in (304, 404)) or (
            c_status == 304 and nc_status == 404
        ):
            return {
                "status": "not_modified",
                "last_modified": nc_headers.get("last-modified")
                or c_headers.get("last-modified")
                or "",
                "snapshot_ts": now_ts,
                "items": [],
                "lots": [],
            }
        if nc_status == 404 and c_status == 404:
            return {
                "status": "not_found",
                "last_modified": "",
                "snapshot_ts": now_ts,
                "items": [],
                "lots": [],
            }

        # If one half refreshed while the other returned 304, re-fetch the 304
        # half uncached so we always aggregate a complete house snapshot.
        def _refetch_changed(
            resp_headers: Dict[str, str], req_headers: Dict[str, str]
        ) -> bool:
            new_lm = resp_headers.get("last-modified")
            new_etag = resp_headers.get("etag")
            old_lm = req_headers.get("If-Modified-Since")
            old_etag = req_headers.get("If-None-Match")
            if old_lm and new_lm and new_lm != old_lm:
                return True
            if old_etag and new_etag and new_etag != old_etag:
                return True
            return False

        if nc_status == 304 and c_status == 200:
            nc_uncached_headers = self._build_auth_headers(
                token, nc_url, use_cache=False, bypass_cache=True
            )
            nc_status, nc_headers, nc_payload = self._http_get_decoded(
                nc_path, nc_url, nc_uncached_headers
            )
            if nc_status == 200 and _refetch_changed(nc_headers, nc_req_headers):
                updated_non_commodities = True
        elif c_status == 304 and nc_status == 200:
            c_uncached_headers = self._build_auth_headers(
                token, c_url, use_cache=False, bypass_cache=True
            )
            c_status, c_headers, c_payload = self._http_get_decoded(
                c_path, c_url, c_uncached_headers
            )
            if c_status == 200 and _refetch_changed(c_headers, c_req_headers):
                updated_commodities = True

        non_comm = (
            nc_payload.get("auctions", [])
            if isinstance(nc_payload, dict) and nc_status == 200
            else []
        )
        comm = (
            c_payload.get("auctions", [])
            if isinstance(c_payload, dict) and c_status == 200
            else []
        )

        lm_nc = nc_headers.get("last-modified")
        lm_c = c_headers.get("last-modified")
        lm_str = (
            (lm_nc if updated_non_commodities and lm_nc else None)
            or (lm_c if updated_commodities and lm_c else None)
            or lm_nc
            or lm_c
            or ""
        )
        raw_nc_ts = _parse_last_modified(lm_nc, 0)
        raw_c_ts = _parse_last_modified(lm_c, 0)
        nc_ts = (
            raw_nc_ts
            or _parse_last_modified(nc_req_headers.get("If-Modified-Since"), 0)
            or now_ts
        )
        c_ts = (
            raw_c_ts
            or _parse_last_modified(c_req_headers.get("If-Modified-Since"), 0)
            or now_ts
        )
        snap_ts = max(
            raw_nc_ts if nc_status == 200 else 0,
            raw_c_ts if c_status == 200 else 0,
        ) or now_ts

        items, lots = _parse_blizzard_auctions(
            non_comm, comm, include_items=True, include_lots=include_lots
        )

        # Commit HTTP cache only after BOTH endpoints succeeded, decoded cleanly,
        # and aggregated valid items so partial/corrupt responses never poison cache.
        if self._db is not None and items:
            if nc_status == 200 and updated_non_commodities:
                self._db.set_http_cache(
                    nc_url,
                    nc_headers.get("last-modified"),
                    nc_headers.get("etag"),
                )
            if c_status == 200 and updated_commodities:
                self._db.set_http_cache(
                    c_url,
                    c_headers.get("last-modified"),
                    c_headers.get("etag"),
                )

        result: Dict[str, Any] = {
            "status": "ok",
            "last_modified": lm_str,
            "snapshot_ts": snap_ts,
            "items": items,
            "lots": lots,
            "updated_commodities": updated_commodities,
            "updated_non_commodities": updated_non_commodities,
            "comm_snapshot_ts": int(c_ts),
            "non_comm_snapshot_ts": int(nc_ts),
        }
        if include_raw_payloads:
            result["raw_non_comm_payload"] = (
                nc_payload if isinstance(nc_payload, dict) and nc_status == 200 else {}
            )
            result["raw_comm_payload"] = (
                c_payload if isinstance(c_payload, dict) and c_status == 200 else {}
            )
            result["non_comm_last_modified"] = str(lm_nc or "")
            result["comm_last_modified"] = str(lm_c or "")
            result["ruleset_id"] = int(ruleset_id)
            result["house_id"] = int(house_id)
            result["region"] = self.region
            result["namespace"] = self.namespace
        return result


def discover_blizzard_houses(
    region: str = DEFAULT_BLIZZARD_REGION,
    transport: Optional[HttpTransport] = None,
) -> Dict[str, Any]:
    """Query Blizzard Forever rulesets and houses for the given region."""
    creds = get_blizzard_credentials()
    if creds is None:
        return {
            "status": "skipped",
            "reason": "no Blizzard credentials",
            "region": region.lower().strip() or DEFAULT_BLIZZARD_REGION,
            "namespace": f"dynamic-forever-{region.lower().strip() or DEFAULT_BLIZZARD_REGION}",
            "rulesets": [],
        }

    client = BlizzardForeverClient(
        client_id=creds[0],
        client_secret=creds[1],
        region=region,
        db=None,
        transport=transport,
    )
    info = client.discover_houses()
    info["status"] = "ok"
    info["reason"] = ""
    return info


def poll_blizzard(
    db: Optional[SnapshotDB] = None,
    region: str = DEFAULT_BLIZZARD_REGION,
    house_map: Optional[Dict[HouseKey, str]] = None,
    transport: Optional[HttpTransport] = None,
    force: bool = False,
    include_lots: bool = True,
    raw_archive_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Poll configured WoW: Forever Blizzard auction houses.

    Reads BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET from os.environ (or Windows
    HKCU\\Environment read-only fallback). When credentials are absent, returns
    status='skipped' cleanly.
    """
    creds = get_blizzard_credentials()
    if creds is None:
        return {
            "status": "skipped",
            "reason": "no Blizzard credentials",
            "economies": {},
        }

    if not house_map:
        return {
            "status": "skipped",
            "reason": "no Blizzard house map configured",
            "economies": {},
        }

    client = BlizzardForeverClient(
        client_id=creds[0],
        client_secret=creds[1],
        region=region,
        db=db,
        transport=transport,
    )

    # Resolve explicit (ruleset_id, house_id) -> economy_key targets.
    targets: List[Tuple[int, int, str]] = []
    plain_house_map: Dict[int, str] = {}
    for k, econ in house_map.items():
        if isinstance(k, tuple):
            targets.append((int(k[0]), int(k[1]), econ))
        else:
            plain_house_map[int(k)] = econ

    if plain_house_map:
        rulesets = client.list_rulesets()
        matched_houses: Set[int] = set()
        for rid in rulesets:
            for hid in client.list_houses(rid):
                if hid in plain_house_map and hid not in matched_houses:
                    targets.append((rid, hid, plain_house_map[hid]))
                    matched_houses.add(hid)

    economies: Dict[str, Dict[str, Any]] = {}
    seen_pools: Set[Tuple[int, str]] = set()
    not_modified_count = 0

    for rid, hid, econ_key in targets:
        res = client.fetch_house_snapshot(
            rid,
            hid,
            bypass_cache=force,
            include_lots=include_lots,
            include_raw_payloads=bool(raw_archive_dir),
        )
        st = res["status"]
        if st == "not_modified":
            not_modified_count += 1
            continue
        if st != "ok":
            continue

        pool_key = (
            hid,
            f"{res.get('non_comm_snapshot_ts', 0)}:{res.get('comm_snapshot_ts', 0)}:{res['last_modified'] or res['snapshot_ts']}",
        )
        if pool_key in seen_pools:
            continue
        seen_pools.add(pool_key)

        if not res["items"]:
            continue

        econ_entry: Dict[str, Any] = {
            "snapshot_ts": int(res["snapshot_ts"]),
            "source": "blizzard",
            "items": res["items"],
            "lots": res.get("lots", []),
            "updated_commodities": bool(res.get("updated_commodities", True)),
            "updated_non_commodities": bool(res.get("updated_non_commodities", True)),
            "comm_snapshot_ts": int(res.get("comm_snapshot_ts", res["snapshot_ts"])),
            "non_comm_snapshot_ts": int(res.get("non_comm_snapshot_ts", res["snapshot_ts"])),
        }
        if raw_archive_dir:
            try:
                saved_path = write_raw_snapshot_archive(
                    raw_archive_dir,
                    economy_key=econ_key,
                    region=str(res.get("region", client.region)),
                    namespace=str(res.get("namespace", client.namespace)),
                    ruleset_id=int(res.get("ruleset_id", rid)),
                    house_id=int(res.get("house_id", hid)),
                    snapshot_ts=int(res["snapshot_ts"]),
                    non_comm_payload=res.get("raw_non_comm_payload") or {},
                    comm_payload=res.get("raw_comm_payload") or {},
                    non_comm_last_modified=str(res.get("non_comm_last_modified", "")),
                    comm_last_modified=str(res.get("comm_last_modified", "")),
                )
                econ_entry["raw_archive_path"] = str(saved_path)
            except (OSError, ValueError) as exc:
                econ_entry["raw_archive_error"] = f"{type(exc).__name__}: {exc}"
        economies[econ_key] = econ_entry

    if not economies and not_modified_count > 0:
        return {
            "status": "not_modified",
            "reason": f"{not_modified_count} house(s) returned 304 Not Modified",
            "economies": {},
        }

    return {
        "status": "ok",
        "reason": "",
        "economies": economies,
    }
