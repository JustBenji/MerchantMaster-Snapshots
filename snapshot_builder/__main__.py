"""CLI entry point for MerchantMaster Local Snapshot Builder."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime
import getpass
import http.client
import logging
import logging.handlers
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence
import urllib.error

# Support both `python -m snapshot_builder` and direct `pythonw.exe __main__.py`.
if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parents[1])
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
    from snapshot_builder.blizzard_poller import (
        discover_blizzard_houses,
        poll_blizzard,
    )
    from snapshot_builder.config import (
        DEFAULT_BLIZZARD_REGION,
        DEFAULT_CATALOG_PATH,
        DEFAULT_GITHUB_REPO,
        DEFAULT_GITHUB_TAG,
        DEFAULT_OUT_DIR,
        ENV_CLIENT_ID,
        ENV_CLIENT_SECRET,
        MAX_EXPORT_BYTES,
        RETENTION_DAYS,
        SYNC_MODE_BLIZZARD,
        SYNC_MODE_GITHUB,
        SYNC_MODE_PUBLISHER,
        VALID_SYNC_MODES,
        SnapshotConfig,
        clear_blizzard_house_map,
        default_data_dir,
        default_db_path,
        default_house_map_path,
        format_bytes_decimal,
        get_blizzard_credentials,
        has_blizzard_credentials,
        load_blizzard_compare_house_map,
        load_blizzard_house_map,
        load_runner_config,
        resolve_default_catalog_path,
        resolve_default_db_path,
        resolve_default_out_dir,
        save_blizzard_house_map_entry,
        save_runner_config,
        set_blizzard_credentials,
    )
    from snapshot_builder.db import SnapshotDB
    from snapshot_builder.github_sync import (
        publish_to_github,
        pull_from_github,
    )
    from snapshot_builder.lua_exporter import export_snapshot_lua
    from snapshot_builder.scheduler import (
        DEFAULT_INTERVAL_MINUTES,
        install_task,
        task_status,
        uninstall_task,
    )
    from snapshot_builder.setup_gui import (
        apply_gui_values,
        launch_gui,
        parse_house_spec,
    )
else:
    from .blizzard_poller import discover_blizzard_houses, poll_blizzard
    from .config import (
        DEFAULT_BLIZZARD_REGION,
        DEFAULT_CATALOG_PATH,
        DEFAULT_GITHUB_REPO,
        DEFAULT_GITHUB_TAG,
        DEFAULT_OUT_DIR,
        ENV_CLIENT_ID,
        ENV_CLIENT_SECRET,
        MAX_EXPORT_BYTES,
        RETENTION_DAYS,
        SYNC_MODE_BLIZZARD,
        SYNC_MODE_GITHUB,
        SYNC_MODE_PUBLISHER,
        VALID_SYNC_MODES,
        SnapshotConfig,
        clear_blizzard_house_map,
        default_data_dir,
        default_db_path,
        default_house_map_path,
        format_bytes_decimal,
        get_blizzard_credentials,
        has_blizzard_credentials,
        load_blizzard_compare_house_map,
        load_blizzard_house_map,
        load_runner_config,
        resolve_default_catalog_path,
        resolve_default_db_path,
        resolve_default_out_dir,
        save_blizzard_house_map_entry,
        save_runner_config,
        set_blizzard_credentials,
    )
    from .db import SnapshotDB
    from .github_sync import publish_to_github, pull_from_github
    from .lua_exporter import export_snapshot_lua
    from .scheduler import (
        DEFAULT_INTERVAL_MINUTES,
        install_task,
        task_status,
        uninstall_task,
    )
    from .setup_gui import (
        apply_gui_values,
        launch_gui,
        parse_house_spec,
    )

_INITIAL_CATALOG_PATH = DEFAULT_CATALOG_PATH


def _effective_catalog_path() -> Path:
    if DEFAULT_CATALOG_PATH != _INITIAL_CATALOG_PATH:
        return Path(DEFAULT_CATALOG_PATH)
    return resolve_default_catalog_path()

_DOW_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SYNC_LOG_MAX_BYTES = 1024 * 1024  # 1 MB
SYNC_LOG_BACKUP_COUNT = 3
_SECRET_TOKEN_RE = re.compile(
    r"(?i)("
    r"authorization\s*[:=]\s*(?:(?:bearer|basic)\s+)?"
    r"|bearer\s+"
    r"|basic\s+"
    r"|access_token[\"'\s:=]+"
    r"|(?<![A-Za-z0-9_])token[\"']?\s*[:=]\s*[\"']?"
    r"|client_secret[\"'\s:=]+"
    r"|client_id[\"'\s:=]+"
    r")([^\s,;\"'&]+)"
)
_GITHUB_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])(?:ghp|github_pat|gho|ghu|ghs)_[A-Za-z0-9_]+")


class _ExplicitSourceAction(argparse.Action):
    """Record when --source was explicitly supplied on the CLI."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: Optional[str] = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "_source_explicit", True)


def _scheduler_display_name(
    backend: Optional[str] = None, platform: Optional[str] = None
) -> str:
    """Return explicit OS background scheduler name for human output."""
    b = (backend or "").strip().lower()
    if b == "schtasks":
        return "Windows Task Scheduler"
    if b == "launchd":
        return "macOS launchd agent"
    if b == "systemd":
        return "Linux systemd user timer"
    if b == "cron":
        return "Linux systemd user timer (cron fallback)"
    plat = platform if platform is not None else sys.platform
    if plat == "win32":
        return "Windows Task Scheduler"
    if plat == "darwin":
        return "macOS launchd agent"
    return "Linux systemd user timer"


def default_log_path() -> Path:
    """Resolve the default rotating sync log path (<data_dir>/sync.log)."""
    env_override = os.environ.get("MERCHANTMASTER_SYNC_LOG", "").strip()
    if env_override:
        return Path(env_override)
    return default_data_dir() / "sync.log"


def _sanitize_log_message(message: str, extra_secrets: Sequence[str] = ()) -> str:
    """Strip any accidental credential/token patterns before logging or storing."""
    cleaned = _SECRET_TOKEN_RE.sub(r"\1[REDACTED]", str(message))
    cleaned = _GITHUB_TOKEN_RE.sub("[REDACTED]", cleaned)
    secrets_to_scrub: List[str] = []
    for env_key in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, "GITHUB_TOKEN"):
        secret_val = os.environ.get(env_key, "").strip()
        if secret_val:
            secrets_to_scrub.append(secret_val)
    for extra in extra_secrets:
        val = str(extra or "").strip()
        if val:
            secrets_to_scrub.append(val)
    creds = get_blizzard_credentials()
    if creds is not None:
        cid, csec = creds
        secrets_to_scrub.extend([cid, csec])
        b64_basic = base64.b64encode(f"{cid}:{csec}".encode("utf-8")).decode("ascii")
        secrets_to_scrub.append(b64_basic)
    for secret_val in sorted(set(secrets_to_scrub), key=len, reverse=True):
        if secret_val and secret_val in cleaned:
            cleaned = cleaned.replace(secret_val, "[REDACTED]")
    return cleaned


def _open_sync_logger(log_path: Path) -> tuple[logging.Logger, Optional[logging.Handler]]:
    """Create a RotatingFileHandler (1 MB x 3) logger for background sync runs."""
    logger = logging.getLogger(f"merchantmaster.snapshot_sync.{id(log_path)}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for old_h in list(logger.handlers):
        logger.removeHandler(old_h)
        try:
            old_h.close()
        except Exception:
            pass
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            filename=str(log_path),
            maxBytes=SYNC_LOG_MAX_BYTES,
            backupCount=SYNC_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        logger.addHandler(handler)
        return logger, handler
    except OSError:
        logger.addHandler(logging.NullHandler())
        return logger, None


def _close_sync_logger(logger: logging.Logger, handler: Optional[logging.Handler]) -> None:
    if handler is not None:
        logger.removeHandler(handler)
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass


def _fmt_copper(copper: int) -> str:
    c = int(copper)
    if c <= 0:
        return "0c"
    gold, rem = divmod(c, 10000)
    silver, cop = divmod(rem, 100)
    if gold > 0:
        return f"{gold}g {silver:02d}s {cop:02d}c"
    if silver > 0:
        return f"{silver}s {cop:02d}c"
    return f"{cop}c"


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_age(ts: Optional[int], now_ts: int) -> str:
    if not ts:
        return "n/a"
    delta = max(0, int(now_ts) - int(ts))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m {delta % 60}s"
    hours, rem = divmod(delta, 3600)
    return f"{hours}h {rem // 60}m"


def _resolve_effective_sync_mode(
    args: argparse.Namespace, runner_cfg: Dict[str, object]
) -> str:
    """Resolve sync mode from explicit --source override or runner_config.sync_mode."""
    explicit_source = bool(getattr(args, "_source_explicit", False))
    arg_source = str(getattr(args, "source", "") or "").strip().lower()
    if explicit_source and arg_source in VALID_SYNC_MODES:
        return arg_source
    if arg_source in (SYNC_MODE_GITHUB, SYNC_MODE_PUBLISHER):
        return arg_source
    cfg_mode = str(runner_cfg.get("sync_mode") or SYNC_MODE_BLIZZARD).strip().lower()
    return cfg_mode if cfg_mode in VALID_SYNC_MODES else SYNC_MODE_BLIZZARD


def _print_github_pull_summary(
    res: Dict[str, Any], log_fn: Any = None
) -> None:
    """Print and optionally log human-readable GitHub pull summary in decimal B/KB/MB/GB."""
    def _emit(line: str) -> None:
        if log_fn is not None:
            log_fn(line)
        print(line)

    repo = res.get("repo") or DEFAULT_GITHUB_REPO
    tag = res.get("tag") or DEFAULT_GITHUB_TAG
    plan = res.get("plan") or {}
    missing_days = plan.get("missing_days") or []
    missing_hours = plan.get("missing_hours") or []
    need_meta = bool(plan.get("need_meta"))
    day_labels = [str(e.get("day_utc") or "") for e in missing_days if e.get("day_utc")]
    hour_labels = [
        f"{str(e.get('hour_utc') or '').zfill(2)}:00"
        for e in missing_hours
        if str(e.get("hour_utc") or "").strip() != ""
    ]

    if res.get("check_only"):
        _emit(
            f"[github-pull] check-only {repo}@{tag}: "
            f"{plan.get('summary_text') or format_bytes_decimal(int(plan.get('total_bytes') or 0))}"
        )
        if day_labels:
            _emit(f"  missing days ({len(day_labels)}): {', '.join(day_labels)}")
        if hour_labels:
            _emit(f"  missing hours ({len(hour_labels)}): {', '.join(hour_labels)}")
        return

    dl_human = format_bytes_decimal(int(res.get("bytes_downloaded") or 0))
    pkgs = int(res.get("packages_downloaded") or 0)
    rows = int(res.get("rows_ingested") or 0)
    pruned = int(res.get("pruned_rows") or 0)
    already = int(plan.get("already_synced_count") or 0)

    if res.get("not_modified"):
        _emit(
            f"[github-pull] {repo}@{tag}: up to date "
            f"(304 Not Modified, {already} package(s) already synced, {dl_human} downloaded)"
        )
    elif plan.get("up_to_date"):
        _emit(
            f"[github-pull] {repo}@{tag}: up to date "
            f"({already} package(s) already synced, {dl_human} downloaded)"
        )
    else:
        parts = [f"{len(missing_days)} day(s)", f"{len(missing_hours)} hour(s)"]
        if need_meta:
            parts.append("latest meta")
        _emit(
            f"[github-pull] {repo}@{tag}: pulled {pkgs} package(s) "
            f"({', '.join(parts)}) | downloaded {dl_human} | rows={rows:,}"
        )
        if day_labels:
            _emit(f"  caught up days ({len(day_labels)}): {', '.join(day_labels)}")
        if hour_labels:
            _emit(f"  caught up hours ({len(hour_labels)}): {', '.join(hour_labels)}")
    if pruned > 0:
        _emit(f"[prune] deleted {pruned:,} expired rows")
    if res.get("export_skipped"):
        _emit(f"[export] skipped ({res.get('export_path') or 'SnapshotData.lua'} already up to date)")
    elif res.get("export_path"):
        exp_human = format_bytes_decimal(int(res.get("export_bytes") or 0))
        _emit(f"[export] {res['export_path']} ({exp_human})")


def run_pull_github(args: argparse.Namespace) -> int:
    runner_cfg = load_runner_config()
    repo = str(
        getattr(args, "repo", None)
        or runner_cfg.get("github_repo")
        or DEFAULT_GITHUB_REPO
    ).strip()
    tag = str(
        getattr(args, "tag", None)
        or runner_cfg.get("github_tag")
        or DEFAULT_GITHUB_TAG
    ).strip()
    local_dir = getattr(args, "local_dir", None)
    db_path = resolve_default_db_path(getattr(args, "db", None))
    no_export = bool(getattr(args, "no_export", False))
    out_dir = None if no_export else resolve_default_out_dir(getattr(args, "out_dir", None))
    check_only = bool(getattr(args, "check_only", False))
    force = bool(getattr(args, "force", False))
    retention_days = int(runner_cfg.get("retention_days") or RETENTION_DAYS)
    max_export_bytes = int(runner_cfg.get("max_export_bytes") or MAX_EXPORT_BYTES)

    log_path = Path(args.log_file) if getattr(args, "log_file", None) else default_log_path()
    logger, log_handler = _open_sync_logger(log_path)

    def _log_info(msg: str) -> None:
        logger.info("%s", _sanitize_log_message(msg))

    def _log_error(msg: str) -> None:
        logger.error("%s", _sanitize_log_message(msg))

    _log_info(
        f"sync start source=github repo={repo} tag={tag} check_only={check_only} force={force}"
    )
    try:
        with SnapshotDB(db_path) as db:
            res = pull_from_github(
                db=db,
                repo=repo,
                tag=tag,
                local_dir=local_dir,
                out_dir=out_dir,
                catalog_path=_effective_catalog_path(),
                check_only=check_only,
                force=force,
                retention_days=retention_days,
                max_export_bytes=max_export_bytes,
                strict_catalog=False,
            )
        _print_github_pull_summary(res, log_fn=_log_info)
        _log_info("github pull complete ok")
        return 0
    except ValueError as exc:
        err_msg = _sanitize_log_message(f"{type(exc).__name__}: {exc}")
        _log_error(f"[github-pull] error: {err_msg}")
        print(f"[github-pull] error: {err_msg}", file=sys.stderr)
        return 1
    except (
        FileNotFoundError,
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        RuntimeError,
    ) as exc:
        err_msg = _sanitize_log_message(f"{type(exc).__name__}: {exc}")
        _log_error(f"[github-pull] error: {err_msg}")
        print(f"[github-pull] error: {err_msg}", file=sys.stderr)
        return 1
    finally:
        _close_sync_logger(logger, log_handler)


def run_publish_github(args: argparse.Namespace) -> int:
    runner_cfg = load_runner_config()
    repo = str(
        getattr(args, "repo", None)
        or runner_cfg.get("github_repo")
        or DEFAULT_GITHUB_REPO
    ).strip()
    tag = str(
        getattr(args, "tag", None)
        or runner_cfg.get("github_tag")
        or DEFAULT_GITHUB_TAG
    ).strip()
    dry_run = bool(getattr(args, "dry_run", False))
    explicit_token = getattr(args, "token", None)
    token_val = (
        str(explicit_token).strip()
        if explicit_token is not None
        else ("" if dry_run else os.environ.get("GITHUB_TOKEN", "").strip())
    )
    extra_secrets = (token_val,) if token_val else ()
    stage_dir = getattr(args, "stage_dir", None)
    db_path = resolve_default_db_path(getattr(args, "db", None))
    retention_days = int(runner_cfg.get("retention_days") or RETENTION_DAYS)
    max_export_bytes = int(runner_cfg.get("max_export_bytes") or MAX_EXPORT_BYTES)
    force = bool(getattr(args, "force", False))

    if not db_path.is_file():
        print(f"ERROR: DB not found at {db_path}", file=sys.stderr)
        return 2

    if not dry_run and not token_val:
        print(
            "ERROR: GitHub publish requires --token or GITHUB_TOKEN environment variable.",
            file=sys.stderr,
        )
        return 2

    log_path = Path(args.log_file) if getattr(args, "log_file", None) else default_log_path()
    logger, log_handler = _open_sync_logger(log_path)

    def _log_info(msg: str) -> None:
        logger.info("%s", _sanitize_log_message(msg, extra_secrets=extra_secrets))

    def _log_error(msg: str) -> None:
        logger.error("%s", _sanitize_log_message(msg, extra_secrets=extra_secrets))

    _log_info(f"github publish start repo={repo} tag={tag} dry_run={dry_run}")
    try:
        try:
            catalog_path: Optional[Path] = _effective_catalog_path()
        except RuntimeError:
            catalog_path = None
        with SnapshotDB(db_path) as db:
            res = publish_to_github(
                db=db,
                repo=repo,
                tag=tag,
                token=token_val if not dry_run else None,
                stage_dir=stage_dir,
                lua_path=None,
                export_lua=True,
                catalog_path=catalog_path,
                max_export_bytes=max_export_bytes,
                force=force,
                dry_run=dry_run,
                retention_days=retention_days,
            )
        bundle_human = format_bytes_decimal(int(res.get("total_bundle_bytes") or 0))
        if dry_run:
            planned = res.get("planned_assets") or []
            msg = (
                f"[github-publish] dry-run {res['repo']}@{res['tag']}: "
                f"staged {len(planned)} asset(s) ({bundle_human})"
            )
            if res.get("stage_dir"):
                msg += f" -> {res['stage_dir']}"
        else:
            uploaded = res.get("uploaded") or []
            skipped = res.get("skipped_unchanged") or []
            deleted = res.get("deleted_remote") or []
            up_human = format_bytes_decimal(int(res.get("bytes_uploaded") or 0))
            msg = (
                f"[github-publish] {res['repo']}@{res['tag']}: "
                f"uploaded {len(uploaded)} asset(s) ({up_human}), "
                f"skipped {len(skipped)} unchanged, deleted {len(deleted)} obsolete | "
                f"bundle {bundle_human}"
            )
        _log_info(msg)
        print(msg)
        return 0
    except (
        ValueError,
        FileNotFoundError,
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        RuntimeError,
    ) as exc:
        err_msg = _sanitize_log_message(
            f"{type(exc).__name__}: {exc}", extra_secrets=extra_secrets
        )
        _log_error(f"[github-publish] error: {err_msg}")
        print(f"[github-publish] error: {err_msg}", file=sys.stderr)
        return 1
    finally:
        _close_sync_logger(logger, log_handler)


def run_sync(args: argparse.Namespace) -> int:
    runner_cfg = load_runner_config()
    effective_mode = _resolve_effective_sync_mode(args, runner_cfg)
    if effective_mode == SYNC_MODE_GITHUB:
        gh_ns = argparse.Namespace(
            repo=getattr(args, "repo", None),
            tag=getattr(args, "tag", None),
            local_dir=getattr(args, "local_dir", None),
            db=getattr(args, "db", None),
            out_dir=getattr(args, "out_dir", None),
            check_only=False,
            force=bool(getattr(args, "force", False)),
            no_export=bool(getattr(args, "no_export", False)),
            log_file=getattr(args, "log_file", None),
        )
        return run_pull_github(gh_ns)

    cfg = SnapshotConfig(
        db_path=resolve_default_db_path(args.db),
        out_dir=resolve_default_out_dir(args.out_dir),
        catalog_path=_effective_catalog_path(),
        retention_days=int(runner_cfg.get("retention_days") or RETENTION_DAYS),
        max_export_bytes=int(runner_cfg.get("max_export_bytes") or MAX_EXPORT_BYTES),
        blizzard_house_map=load_blizzard_house_map(),
        blizzard_compare_house_map=load_blizzard_compare_house_map(),
    )
    log_path = Path(args.log_file) if getattr(args, "log_file", None) else default_log_path()
    logger, log_handler = _open_sync_logger(log_path)

    now_ts = int(time.time())
    dirty_economies = set()
    compare_changed = False
    results: List[Dict[str, Any]] = []
    source_errors: Dict[str, str] = {}
    pub_token_raw = getattr(args, "token", None)
    pub_token = (
        str(pub_token_raw).strip()
        if pub_token_raw is not None
        else os.environ.get("GITHUB_TOKEN", "").strip()
    )
    extra_secrets = (pub_token,) if pub_token else ()

    def _log_info(msg: str) -> None:
        logger.info("%s", _sanitize_log_message(msg, extra_secrets=extra_secrets))

    def _log_error(msg: str) -> None:
        logger.error("%s", _sanitize_log_message(msg, extra_secrets=extra_secrets))

    _log_info(f"sync start source={effective_mode} force={bool(args.force)}")
    try:
        with SnapshotDB(cfg.db_path) as db:
            velocity_rebuilt_economies = set()
            try:
                raw_archive_dir = getattr(args, "raw_archive_dir", None)
                poll_kwargs: Dict[str, Any] = {}
                if raw_archive_dir:
                    poll_kwargs["raw_archive_dir"] = raw_archive_dir
                blizz = poll_blizzard(
                    db=db,
                    region=cfg.blizzard_region,
                    house_map=cfg.blizzard_house_map,
                    force=bool(args.force),
                    **poll_kwargs,
                )
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                RuntimeError,
            ) as exc:
                err_msg = _sanitize_log_message(f"{type(exc).__name__}: {exc}")
                source_errors["blizzard"] = err_msg
                _log_error(f"[blizzard] error: {err_msg}")
                print(f"[blizzard] error: {err_msg}", file=sys.stderr)
                db.record_sync_run(
                    started_at=now_ts,
                    finished_at=int(time.time()),
                    source="blizzard",
                    economy_key="*",
                    snapshot_ts=now_ts,
                    items_ingested=0,
                    status="error",
                    message=err_msg,
                )
                blizz = None

            if blizz is not None:
                if blizz["status"] == "skipped":
                    if (
                        not cfg.blizzard_compare_house_map
                        or blizz["reason"] == "no Blizzard credentials"
                    ):
                        msg = f"Blizzard sync skipped: {blizz['reason']}"
                        _log_info(msg)
                        print(msg, file=sys.stderr)
                        return 2
                    msg = f"[blizzard] skipped ({blizz['reason']})"
                    _log_info(msg)
                    print(msg)
                elif blizz["status"] == "not_modified":
                    msg = f"[blizzard] {blizz['reason']}"
                    _log_info(msg)
                    print(msg)
                else:
                    for econ, snap in sorted(blizz["economies"].items()):
                        if snap.get("raw_archive_path"):
                            ra_msg = f"[raw-archive] {econ}: saved {snap['raw_archive_path']}"
                            _log_info(ra_msg)
                            print(ra_msg)
                        elif snap.get("raw_archive_error"):
                            ra_warn = f"[raw-archive] {econ}: warning: {snap['raw_archive_error']}"
                            _log_info(ra_warn)
                            print(ra_warn, file=sys.stderr)
                        upd_c = bool(snap.get("updated_commodities", True))
                        upd_nc = bool(snap.get("updated_non_commodities", True))
                        half_skew = upd_c != upd_nc
                        res = db.ingest_snapshot(
                            economy_key=econ,
                            source="blizzard",
                            snapshot_ts=snap["snapshot_ts"],
                            rows=snap["items"],
                            force=bool(args.force) or half_skew,
                            tz=cfg.tz,
                            include_depth=False,
                        )
                        results.append(res)
                        if res["status"] == "ok":
                            dirty_economies.add(econ)
                            zeroed_cnt, expired_cnt = db.mark_unlisted_blizzard_items(
                                economy_key=econ,
                                snapshot_ts=snap["snapshot_ts"],
                                active_item_ids=[r["item_id"] for r in snap["items"]],
                                retention_days=14,
                            )
                            depth_cnt = db.upsert_item_depth(
                                economy_key=econ,
                                snapshot_ts=snap["snapshot_ts"],
                                rows=snap["items"],
                                replace_economy=True,
                            )
                            vel_res = db.record_blizzard_lots(
                                economy_key=econ,
                                snapshot_ts=snap["snapshot_ts"],
                                lots=snap.get("lots", []),
                                updated_commodities=upd_c,
                                updated_non_commodities=upd_nc,
                                comm_snapshot_ts=snap.get("comm_snapshot_ts"),
                                non_comm_snapshot_ts=snap.get("non_comm_snapshot_ts"),
                            )
                            velocity_rebuilt_economies.add(econ)
                            if zeroed_cnt or expired_cnt:
                                u_msg = (
                                    f"[unlisted] {econ}: zeroed={zeroed_cnt} "
                                    f"expired={expired_cnt}"
                                )
                                _log_info(u_msg)
                                print(u_msg)
                            d_msg = f"[depth] {econ}: {depth_cnt} items stored"
                            v_msg = (
                                f"[velocity] {econ}: status={vel_res['status']} "
                                f"lots={vel_res['lots_stored']} obs_items={vel_res['obs_items']} "
                                f"velocity_items={vel_res['velocity_items']} obs_hours={vel_res['obs_hours']}"
                            )
                            _log_info(d_msg)
                            _log_info(v_msg)
                            print(d_msg)
                            print(v_msg)

            primary_econs = set(cfg.blizzard_house_map.values())
            extra_compare_map = {
                k: econ
                for k, econ in cfg.blizzard_compare_house_map.items()
                if k not in cfg.blizzard_house_map and econ not in primary_econs
            }
            if extra_compare_map:
                try:
                    cmp_blizz = poll_blizzard(
                        db=db,
                        region=cfg.blizzard_region,
                        house_map=extra_compare_map,
                        force=bool(args.force),
                        include_lots=False,
                    )
                except (
                    urllib.error.URLError,
                    http.client.HTTPException,
                    TimeoutError,
                    OSError,
                    RuntimeError,
                ) as exc:
                    err_msg = _sanitize_log_message(f"{type(exc).__name__}: {exc}")
                    _log_error(f"[compare] error: {err_msg}")
                    print(f"[compare] error: {err_msg}", file=sys.stderr)
                    cmp_blizz = None
                if cmp_blizz is not None:
                    if cmp_blizz["status"] == "skipped":
                        c_msg = f"[compare] skipped ({cmp_blizz['reason']})"
                        _log_info(c_msg)
                        print(c_msg)
                    elif cmp_blizz["status"] == "not_modified":
                        c_msg = f"[compare] {cmp_blizz['reason']}"
                        _log_info(c_msg)
                        print(c_msg)
                    else:
                        for econ, snap in sorted(cmp_blizz["economies"].items()):
                            res = db.ingest_latest_only(
                                economy_key=econ,
                                source="blizzard",
                                snapshot_ts=snap["snapshot_ts"],
                                rows=snap["items"],
                                force=bool(args.force),
                            )
                            results.append(res)
                            if res["status"] == "ok":
                                compare_changed = True

            prev_export_mode = db.get_meta("last_export_mode")
            mode_changed = prev_export_mode != "blizzard"

            pruned = db.prune_old(now_ts=now_ts, retention_days=cfg.retention_days)
            rebuild_economies = set(dirty_economies)
            if pruned > 0 or args.force or mode_changed:
                rebuild_economies |= set(
                    db.get_blizzard_snapshot_economies(
                        now_ts=now_ts, retention_days=cfg.retention_days
                    )
                )
            for econ in sorted(rebuild_economies):
                cells = db.rebuild_heatmaps(
                    economy_key=econ,
                    now_ts=now_ts,
                    retention_days=cfg.retention_days,
                )
                hist_cnt = db.recompute_blizzard_historical(
                    economy_key=econ,
                    now_ts=now_ts,
                    retention_days=cfg.retention_days,
                )
                h_msg = (
                    f"[heatmap] {econ}: {cells} cells rebuilt "
                    f"(window={cfg.retention_days}d, hist_items={hist_cnt})"
                )
                _log_info(h_msg)
                print(h_msg)
                if econ not in velocity_rebuilt_economies:
                    db.rebuild_velocity(economy_key=econ, now_ts=now_ts)

            for r in results:
                r_msg = (
                    f"[{r['source']}] {r['economy_key']}: status={r['status']} "
                    f"items={r['items_ingested']} snapshot_ts={r['snapshot_ts']}"
                    + (f" ({r['message']})" if r["message"] else "")
                )
                _log_info(r_msg)
                print(r_msg)
            if pruned > 0:
                p_msg = f"[prune] deleted {pruned} rows older than {cfg.retention_days}d"
                _log_info(p_msg)
                print(p_msg)

            if not args.no_export:
                target_lua = cfg.out_dir / "SnapshotData.lua"
                needs_export = bool(
                    rebuild_economies
                    or compare_changed
                    or pruned > 0
                    or args.force
                    or mode_changed
                    or not target_lua.is_file()
                )
                if needs_export:
                    exp = export_snapshot_lua(
                        db=db,
                        out_dir=cfg.out_dir,
                        catalog_path=cfg.catalog_path,
                        retention_days=cfg.retention_days,
                        max_export_bytes=cfg.max_export_bytes,
                        now_ts=now_ts,
                    )
                    e_msg = f"[export] {exp['path']} ({exp['bytes']} bytes, truncated={exp['truncated']})"
                    _log_info(e_msg)
                    print(e_msg)
                    for econ, stats in sorted(exp["economies"].items()):
                        s_msg = (
                            f"  {econ}: items={stats['item_count']} "
                            f"depth={stats['depth_count']} velocity={stats['velocity_count']} "
                            f"(obsH={stats['velocity_obs_hours']}) "
                            f"heat24={stats['heat24_count']} heat7x24={stats['heatmap_count']} "
                            f"source={stats['source']}"
                        )
                        _log_info(s_msg)
                        print(s_msg)
                else:
                    skip_msg = "[export] skipped (no snapshot changes)"
                    _log_info(skip_msg)
                    print(skip_msg)

            if effective_mode == SYNC_MODE_PUBLISHER and "blizzard" not in source_errors:
                if not pub_token:
                    warn_msg = (
                        "[github-publish] warning: GITHUB_TOKEN not set; "
                        "skipping GitHub Release publish (local Blizzard sync succeeded)"
                    )
                    logger.warning("%s", _sanitize_log_message(warn_msg))
                    print(warn_msg, file=sys.stderr)
                else:
                    pub_repo = str(
                        getattr(args, "repo", None)
                        or runner_cfg.get("github_repo")
                        or DEFAULT_GITHUB_REPO
                    ).strip()
                    pub_tag = str(
                        getattr(args, "tag", None)
                        or runner_cfg.get("github_tag")
                        or DEFAULT_GITHUB_TAG
                    ).strip()
                    try:
                        pub_res = publish_to_github(
                            db=db,
                            repo=pub_repo,
                            tag=pub_tag,
                            token=pub_token,
                            lua_path=None,
                            export_lua=True,
                            catalog_path=cfg.catalog_path,
                            max_export_bytes=cfg.max_export_bytes,
                            force=bool(args.force),
                            dry_run=False,
                            retention_days=cfg.retention_days,
                        )
                        p_msg = (
                            f"[github-publish] {pub_res['repo']}@{pub_res['tag']}: "
                            f"uploaded {len(pub_res['uploaded'])} asset(s) "
                            f"({format_bytes_decimal(int(pub_res.get('bytes_uploaded') or 0))}), "
                            f"skipped {len(pub_res['skipped_unchanged'])} unchanged, "
                            f"deleted {len(pub_res['deleted_remote'])} obsolete | "
                            f"bundle {format_bytes_decimal(int(pub_res.get('total_bundle_bytes') or 0))}"
                        )
                        _log_info(p_msg)
                        print(p_msg)
                    except (
                        ValueError,
                        FileNotFoundError,
                        urllib.error.URLError,
                        http.client.HTTPException,
                        TimeoutError,
                        OSError,
                        RuntimeError,
                    ) as exc:
                        err_msg = _sanitize_log_message(
                            f"{type(exc).__name__}: {exc}",
                            extra_secrets=extra_secrets,
                        )
                        source_errors["github_publish"] = err_msg
                        _log_error(f"[github-publish] error: {err_msg}")
                        print(f"[github-publish] error: {err_msg}", file=sys.stderr)

        if "blizzard" in source_errors:
            _log_info("sync finished with blizzard source error")
            return 1
        if "github_publish" in source_errors:
            _log_info("sync finished with github publish error")
            return 1
        _log_info("sync complete ok")
        return 0
    finally:
        _close_sync_logger(logger, log_handler)


def _print_task_status() -> None:
    ts = task_status()
    sched_name = _scheduler_display_name(ts.get("backend"))
    if ts["installed"]:
        state_label = "enabled" if ts["enabled"] else "disabled"
        status_label = ts["status"] or "unknown"
        next_run = ts["next_run_time"] or "unknown"
        repeat = ts["repeat_every"]
        extra = f" | repeat={repeat}" if repeat else ""
        print(
            f"Scheduled Task: {ts['task_name']} | installed ({state_label}, status={status_label}) | "
            f"next_run={next_run}{extra}"
        )
    else:
        print(f"Scheduled Task: {ts['task_name']} | not installed")
    print(f"  Background Scheduler: {sched_name} (OS-scheduled Python background script)")


def run_status(args: argparse.Namespace) -> int:
    db_path = resolve_default_db_path(args.db)
    out_dir = resolve_default_out_dir(args.out_dir)
    now_ts = int(time.time())

    print(f"DB Path: {db_path}")
    if not db_path.is_file():
        print("Status: database does not exist yet (run `sync` first)")
        _print_task_status()
        return 0

    with SnapshotDB(db_path) as db:
        st = db.get_status()

    print(f"Total Sync Runs: {st['total_sync_runs']}")
    if not st["economies"]:
        print("Economies: none")
    else:
        for econ, info in sorted(st["economies"].items()):
            last_run = info["last_run"]
            last_src = last_run["source"] if last_run else info["source"]
            last_status = last_run["status"] if last_run else "unknown"
            latest_ts = info["latest_ts"]
            print(
                f"Economy: {econ} | source={info['source']} | "
                f"latest_items={info['latest_items']} | "
                f"snapshot_rows={info['snapshot_rows']} | "
                f"heatmap_items={info['heatmap_items']} ({info['heatmap_cells']} cells)"
            )
            print(
                f"  Last Snapshot: {_fmt_ts(latest_ts)} (age={_fmt_age(latest_ts, now_ts)}) | "
                f"coverage={info['day_buckets']}d / {info['hour_buckets']}h | "
                f"last_run={last_src}:{last_status}"
            )
            print(
                f"  Depth & Velocity: depth_items={info['depth_items']} | "
                f"prev_lots={info['prev_lots']} | "
                f"velocity_items={info['velocity_items']} "
                f"(obs_hours={info['velocity_obs_hours']}, obs_rows={info['velocity_obs_rows']})"
            )

    lua_path = out_dir / "SnapshotData.lua"
    if lua_path.is_file():
        stat = lua_path.stat()
        print(
            f"Export File: {lua_path} | size={stat.st_size} bytes | "
            f"mtime={_fmt_ts(int(stat.st_mtime))}"
        )
    else:
        print(f"Export File: {lua_path} (not generated yet)")

    log_path = default_log_path()
    if log_path.is_file():
        lstat = log_path.stat()
        print(f"Sync Log: {log_path} | size={lstat.st_size} bytes")
    else:
        print(f"Sync Log: {log_path} (not created yet)")
    _print_task_status()
    return 0


def run_inspect(args: argparse.Namespace) -> int:
    db_path = resolve_default_db_path(args.db)
    item_id = int(args.item_id)
    if not db_path.is_file():
        print(f"ERROR: DB not found at {db_path}", file=sys.stderr)
        return 2

    with SnapshotDB(db_path) as db:
        econ = args.economy
        if not econ:
            economies = db.get_economies()
            if not economies:
                print("ERROR: No economies in database", file=sys.stderr)
                return 2
            econ = economies[0]

        latest = db.get_item_latest(econ, item_id)
        depth = db.get_item_depth(econ, item_id)
        vel = db.get_item_velocity(econ, item_id)
        vel_obs_hours = db.get_velocity_obs_hours(econ)
        summaries, cells_map = db.get_heatmap_summaries_and_cells(econ)

    if latest is None:
        print(f"Item {item_id} not found in economy '{econ}'")
        return 1

    print(f"Item {item_id} ({econ})")
    print(
        f"  Latest ({latest['source']} @ {_fmt_ts(latest['ts'])}): "
        f"minBuyout={latest['min_buyout']}c ({_fmt_copper(latest['min_buyout'])}) | "
        f"marketValue={latest['market_value']}c ({_fmt_copper(latest['market_value'])}) | "
        f"historical={latest['historical']}c ({_fmt_copper(latest['historical'])})"
    )
    print(
        f"  Supply: qty={latest['qty']} | numAuctions={latest['num_auctions']} | "
        f"recentValue={latest['recent_value']}c"
    )

    if depth and depth.get("tiers"):
        tiers = depth["tiers"]
        print(f"  Order-Book Depth (top {len(tiers)} tiers @ {_fmt_ts(depth['ts'])}):")
        for idx, (price, qty) in enumerate(tiers, start=1):
            print(f"    Tier {idx}: {price}c ({_fmt_copper(price)}) x {qty}")
    else:
        print("  Order-Book Depth: none")

    if vel:
        print(
            f"  Sales Velocity (7d rolling): estDailySold={vel['est_daily_sold']:.3f}/day | "
            f"raw7d={vel['raw_7d']} | obsHours={vel['obs_hours']} | "
            f"confidence={vel['confidence']}/3 (updated {_fmt_ts(vel['updated_at'])})"
        )
    else:
        print(f"  Sales Velocity: none (economy obsHours={vel_obs_hours})")

    summary = summaries.get(item_id)
    if summary:
        bb = summary["best_buy"]
        bs = summary["best_sell"]
        bb_txt = (
            f"{_DOW_NAMES[bb['dow']]} {bb['hour']:02d}:00 @ {bb['price']}c ({_fmt_copper(bb['price'])})"
            if bb
            else "none"
        )
        bs_txt = (
            f"{_DOW_NAMES[bs['dow']]} {bs['hour']:02d}:00 @ {bs['price']}c ({_fmt_copper(bs['price'])})"
            if bs
            else "none"
        )
        print(
            f"  30d Summary: avg={summary['avg_price']}c | median={summary['median_price']}c | "
            f"avgQty={summary['avg_qty']} | cv={summary['cv_pct']}% | samples={summary['total_samples']}"
        )
        print(f"  Best Buy:  {bb_txt}")
        print(f"  Best Sell: {bs_txt}")

    cells = cells_map.get(item_id, [])
    if cells:
        grid = [[None for _ in range(24)] for _ in range(7)]
        for cell in cells:
            slot, avg_p, min_p, avg_q, n = cell[0], cell[1], cell[2], cell[3], cell[4]
            grid[slot // 24][slot % 24] = (avg_p, min_p, avg_q, n)
        print("  7x24 Populated Cells (avg_c / n):")
        for dow in range(7):
            populated = [
                f"{h:02d}h={grid[dow][h][0]}c(n={grid[dow][h][3]})"
                for h in range(24)
                if grid[dow][h] is not None
            ]
            if populated:
                print(f"    {_DOW_NAMES[dow]}: " + ", ".join(populated))
    else:
        print("  7x24 Heatmap: no cells yet")
    return 0


def run_export(args: argparse.Namespace) -> int:
    runner_cfg = load_runner_config()
    db_path = resolve_default_db_path(args.db)
    out_dir = resolve_default_out_dir(args.out_dir)
    retention_days = int(runner_cfg.get("retention_days") or RETENTION_DAYS)
    max_bytes = (
        int(args.max_bytes)
        if getattr(args, "max_bytes", None)
        else int(runner_cfg.get("max_export_bytes") or MAX_EXPORT_BYTES)
    )
    if not db_path.is_file():
        print(f"ERROR: DB not found at {db_path}", file=sys.stderr)
        return 2
    with SnapshotDB(db_path) as db:
        exp = export_snapshot_lua(
            db=db,
            out_dir=out_dir,
            catalog_path=_effective_catalog_path(),
            retention_days=retention_days,
            max_export_bytes=max_bytes,
        )
    print(
        f"[export] {exp['path']} ({exp['bytes']} bytes, truncated={exp['truncated']})"
    )
    for econ, stats in sorted(exp["economies"].items()):
        print(
            f"  {econ}: items={stats['item_count']} "
            f"depth={stats['depth_count']} velocity={stats['velocity_count']} "
            f"(obsH={stats['velocity_obs_hours']}) "
            f"heat24={stats['heat24_count']} heat7x24={stats['heatmap_count']} "
            f"source={stats['source']}"
        )
    return 0


def _parse_save_house_spec(spec: str) -> tuple[int, int, str]:
    text = spec.strip()
    if "=" not in text:
        raise ValueError(
            f"Invalid --save-house value {spec!r}; expected '<rulesetId>:<houseId>=<Economy>'"
        )
    lhs, econ = text.split("=", 1)
    if ":" not in lhs:
        raise ValueError(
            f"Invalid --save-house value {spec!r}; expected '<rulesetId>:<houseId>=<Economy>'"
        )
    rs_s, h_s = lhs.split(":", 1)
    try:
        rid = int(rs_s.strip())
        hid = int(h_s.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid --save-house value {spec!r}; rulesetId and houseId must be integers"
        ) from exc
    econ = econ.strip()
    if rid <= 0 or hid <= 0 or not econ:
        raise ValueError(
            f"Invalid --save-house value {spec!r}; expected positive IDs and non-empty Economy"
        )
    return rid, hid, econ


def run_discover(args: argparse.Namespace) -> int:
    save_specs: List[tuple[int, int, str]] = []
    for raw_spec in args.save_house or []:
        try:
            save_specs.append(_parse_save_house_spec(raw_spec))
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    house_map_path = (
        Path(args.house_map_file) if args.house_map_file else default_house_map_path()
    )

    try:
        info = discover_blizzard_houses(region=args.region)
    except Exception as exc:
        print(f"ERROR: Blizzard discovery failed: {exc}", file=sys.stderr)
        return 1

    if info.get("status") != "ok":
        print(
            f"Blizzard discovery skipped: {info.get('reason', 'unknown')}",
            file=sys.stderr,
        )
        return 2

    for rid, hid, econ in save_specs:
        saved_path = save_blizzard_house_map_entry(
            ruleset_id=rid,
            house_id=hid,
            economy_key=econ,
            path=house_map_path,
        )
        print(f"[saved] {rid}:{hid} -> {econ} ({saved_path})")

    current_map = load_blizzard_house_map(default_path=house_map_path)
    rulesets = info.get("rulesets", [])
    print(f"Region: {info['region']} | Namespace: {info['namespace']}")
    print(f"Rulesets ({len(rulesets)}):")
    for rs in rulesets:
        rs_name = rs.get("name") or "Unknown"
        rs_status = rs.get("status") or "unknown"
        print(
            f"  {rs['id']}: {rs_name} [{rs_status}] ({len(rs.get('houses', []))} houses)"
        )

    if rulesets:
        first_houses = [
            (h["id"], h.get("name", "")) for h in rulesets[0].get("houses", [])
        ]
        all_same = all(
            [(h["id"], h.get("name", "")) for h in rs.get("houses", [])] == first_houses
            for rs in rulesets[1:]
        )
        if all_same and first_houses:
            print(f"Houses ({len(first_houses)}, shared across all rulesets):")
            for hid, hname in first_houses:
                mapped_tags = []
                for k, econ in sorted(
                    current_map.items(),
                    key=lambda kv: (0, kv[0][0], kv[0][1])
                    if isinstance(kv[0], tuple)
                    else (1, kv[0], 0),
                ):
                    if isinstance(k, tuple) and k[1] == hid:
                        mapped_tags.append(f"{k[0]}:{k[1]}={econ}")
                    elif isinstance(k, int) and k == hid:
                        mapped_tags.append(f"{k}={econ}")
                suffix = f" [mapped: {', '.join(mapped_tags)}]" if mapped_tags else ""
                print(f"  {hid}: {hname or 'Unknown'}{suffix}")
        else:
            print("Houses by ruleset:")
            for rs in rulesets:
                rid = rs["id"]
                print(f"  Ruleset {rid} ({rs.get('name') or 'Unknown'}):")
                for h in rs.get("houses", []):
                    hid = h["id"]
                    econ = current_map.get((rid, hid)) or current_map.get(hid)
                    suffix = f" [mapped: {econ}]" if econ else ""
                    print(f"    {rid}:{hid}: {h.get('name') or 'Unknown'}{suffix}")

    if current_map:
        print(f"Configured House Map ({house_map_path}): {len(current_map)} entry/entries")
    else:
        print(
            "Tip: save a mapping with "
            "`python -m snapshot_builder discover --save-house 2:114=Normal-Horde`"
        )
    return 0


def run_install_task(args: argparse.Namespace) -> int:
    runner_cfg = load_runner_config()
    effective_source = str(
        getattr(args, "source", None)
        or runner_cfg.get("sync_mode")
        or SYNC_MODE_GITHUB
    ).strip().lower()
    raw_repo = getattr(args, "repo", None) or runner_cfg.get("github_repo")
    raw_tag = getattr(args, "tag", None) or runner_cfg.get("github_tag")
    task_repo = (
        str(raw_repo).strip()
        if raw_repo and str(raw_repo).strip() != DEFAULT_GITHUB_REPO
        else None
    )
    task_tag = (
        str(raw_tag).strip()
        if raw_tag and str(raw_tag).strip() != DEFAULT_GITHUB_TAG
        else None
    )
    db_target = resolve_default_db_path(getattr(args, "db", None))
    out_target = resolve_default_out_dir(getattr(args, "out_dir", None))
    try:
        res = install_task(
            source=effective_source,
            db_path=str(db_target) if getattr(args, "db", None) or runner_cfg.get("db_path") else None,
            out_dir=str(out_target) if getattr(args, "out_dir", None) or runner_cfg.get("out_dir") else None,
            dry_run=bool(args.dry_run),
            interval_minutes=args.every_minutes,
            repo=task_repo,
            tag=task_tag,
            log_file=getattr(args, "log_file", None),
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    sched_name = _scheduler_display_name(res.get("backend"))
    print(f"OS Background Scheduler: {sched_name} (OS-scheduled Python background script)")
    if res.get("command"):
        print("Command:", " ".join(res["command"]))
    if args.dry_run:
        if res.get("xml"):
            print(res["xml"])
        if res.get("service"):
            print("--- service ---")
            print(res["service"])
        if res.get("timer"):
            print("--- timer ---")
            print(res["timer"])
        if res.get("cron_line"):
            print(res["cron_line"])
        if res.get("plist"):
            print(res["plist"])
    if res.get("stdout"):
        print(res["stdout"])
    if res.get("stderr"):
        print(res["stderr"], file=sys.stderr)
    return 0 if res["ok"] else 1


def run_uninstall_task(args: argparse.Namespace) -> int:
    res = uninstall_task(dry_run=bool(args.dry_run))
    sched_name = _scheduler_display_name(res.get("backend"))
    print(f"OS Background Scheduler: {sched_name}")
    if res.get("command"):
        print("Command:", " ".join(res["command"]))
    if res.get("stdout"):
        print(res["stdout"])
    if res.get("stderr"):
        print(res["stderr"], file=sys.stderr)
    return 0 if res["ok"] else 1


def run_configure(args: argparse.Namespace) -> int:
    house_map_path = (
        Path(args.house_map_file)
        if getattr(args, "house_map_file", None)
        else default_house_map_path()
    )
    values: Dict[str, Any] = {}
    if getattr(args, "region", None):
        values["region"] = args.region
    if getattr(args, "source", None):
        values["source"] = args.source
    if getattr(args, "sync_mode", None):
        values["sync_mode"] = args.sync_mode
    if getattr(args, "github_repo", None):
        values["github_repo"] = args.github_repo
    if getattr(args, "github_tag", None):
        values["github_tag"] = args.github_tag
    if getattr(args, "every_minutes", None) is not None:
        values["interval_minutes"] = int(args.every_minutes)
    if getattr(args, "retention_days", None) is not None:
        values["retention_days"] = int(args.retention_days)
    if getattr(args, "max_export_mb", None) is not None:
        values["max_export_bytes"] = int(args.max_export_mb) * 1024 * 1024
        values["max_export_mb"] = int(args.max_export_mb)
    if getattr(args, "db_path", None):
        values["db_path"] = str(args.db_path)
    if getattr(args, "out_dir", None):
        values["out_dir"] = str(args.out_dir)

    cid = getattr(args, "client_id", None) or ""
    csec = getattr(args, "client_secret", None) or ""
    if getattr(args, "prompt_creds", False):
        if not cid:
            cid = getpass.getpass("Blizzard Client ID (leave blank to keep): ")
        if not csec:
            csec = getpass.getpass("Blizzard Client Secret (leave blank to keep): ")
    if cid:
        values["client_id"] = cid
    if csec:
        values["client_secret"] = csec

    existing_map = load_blizzard_house_map(default_path=house_map_path)
    if getattr(args, "clear_houses", False):
        existing_map = {}
    if getattr(args, "house", None):
        for spec in args.house:
            try:
                rid, hid, econ = parse_house_spec(spec)
            except ValueError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            existing_map[(rid, hid)] = econ
    if getattr(args, "clear_houses", False) or getattr(args, "house", None):
        values["houses"] = [
            f"{k[0]}:{k[1]}={v}" if isinstance(k, tuple) else f"{k}={v}"
            for k, v in sorted(
                existing_map.items(),
                key=lambda kv: (0, kv[0][0], kv[0][1])
                if isinstance(kv[0], tuple)
                else (1, int(kv[0]), 0),
            )
        ]

    try:
        res = apply_gui_values(
            values,
            house_map_path=house_map_path,
            apply_task=bool(getattr(args, "apply_task", False)),
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    saved_cfg = res["config"]
    print(f"Config saved: {res['config_path']}")
    print(
        f"Settings: region={saved_cfg.get('region', DEFAULT_BLIZZARD_REGION)} | "
        f"sync_mode={saved_cfg.get('sync_mode', SYNC_MODE_BLIZZARD)} | "
        f"source={saved_cfg.get('source', 'blizzard')} | "
        f"every={saved_cfg.get('interval_minutes', DEFAULT_INTERVAL_MINUTES)}m | "
        f"retention={saved_cfg.get('retention_days', RETENTION_DAYS)}d | "
        f"cap_bytes={saved_cfg.get('max_export_bytes', MAX_EXPORT_BYTES)}"
    )
    print(f"Blizzard Credentials Configured: {res['creds']['configured']}")
    if res.get("task_result") is not None:
        tr = res["task_result"]
        sched_name = _scheduler_display_name(tr.get("backend"))
        print(
            f"OS Background Scheduler: {sched_name} (OS-scheduled Python background script)"
        )
        print(f"Scheduled Task Apply: ok={tr.get('ok')} ({tr.get('stdout') or tr.get('stderr')})")

    if getattr(args, "vacuum", False):
        db_target = resolve_default_db_path(getattr(args, "db_path", None))
        if db_target.is_file():
            with SnapshotDB(db_target) as db:
                vac = db.vacuum()
            print(
                f"Vacuum: {format_bytes_decimal(vac['bytes_before'])} -> "
                f"{format_bytes_decimal(vac['bytes_after'])}"
            )
        else:
            print(f"Vacuum skipped: DB not found at {db_target}")

    if getattr(args, "sync_now", False):
        mode = str(saved_cfg.get("sync_mode") or SYNC_MODE_BLIZZARD)
        sync_ns = argparse.Namespace(
            source=mode,
            _source_explicit=True,
            repo=saved_cfg.get("github_repo"),
            tag=saved_cfg.get("github_tag"),
            local_dir=None,
            token=None,
            db=saved_cfg.get("db_path"),
            out_dir=saved_cfg.get("out_dir"),
            log_file=None,
            force=False,
            no_export=False,
        )
        return run_sync(sync_ns)
    return 0


def run_setup_gui(args: argparse.Namespace) -> int:
    return int(launch_gui())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m snapshot_builder",
        description="MerchantMaster Local Snapshot Builder (GitHub V2 Community Sync or Blizzard Forever -> SQLite -> Lua)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser(
        "sync",
        help="Sync snapshots (GitHub Community V2, Blizzard API, or Publisher), rebuild heatmaps, and export SnapshotData.lua",
    )
    p_sync.add_argument(
        "--source",
        choices=VALID_SYNC_MODES,
        default=SYNC_MODE_BLIZZARD,
        action=_ExplicitSourceAction,
        help="Override sync mode (blizzard, github, publisher; omit to follow runner_config sync_mode)",
    )
    p_sync.add_argument("--repo", default=None, help="Override GitHub repo slug (owner/repo) for github/publisher mode")
    p_sync.add_argument("--tag", default=None, help="Override GitHub Release tag for github/publisher mode")
    p_sync.add_argument("--local-dir", default=None, help="Local bundle dir for github mode testing")
    p_sync.add_argument("--token", default=None, help="GitHub API token for publisher mode (defaults to GITHUB_TOKEN)")
    p_sync.add_argument("--db", default=None, help="Override SQLite DB path")
    p_sync.add_argument("--out-dir", default=None, help="Override MerchantMaster_Snapshots dir")
    p_sync.add_argument("--log-file", default=None, help="Override rotating sync.log path")
    p_sync.add_argument(
        "--raw-archive-dir",
        default=None,
        help="Optional directory to write raw hourly Blizzard JSON snapshots for external backup",
    )
    p_sync.add_argument("--force", action="store_true", help="Re-ingest even if snapshot_ts already synced")
    p_sync.add_argument("--no-export", action="store_true", help="Skip generating SnapshotData.lua")
    p_sync.set_defaults(func=run_sync)

    p_pull_gh = sub.add_parser(
        "pull-github",
        help="Pull missing daily/hourly snapshot packages from GitHub Releases (no Blizzard API key needed)",
    )
    p_pull_gh.add_argument(
        "--repo",
        default=None,
        help=f"GitHub data repo slug (default: {DEFAULT_GITHUB_REPO})",
    )
    p_pull_gh.add_argument(
        "--tag",
        default=None,
        help=f"GitHub Release tag (default: {DEFAULT_GITHUB_TAG})",
    )
    p_pull_gh.add_argument(
        "--local-dir",
        default=None,
        help="Read manifest.json and .csv.gz packages from a local directory instead of GitHub",
    )
    p_pull_gh.add_argument("--db", default=None, help="Override SQLite DB path")
    p_pull_gh.add_argument("--out-dir", default=None, help="Override MerchantMaster_Snapshots dir")
    p_pull_gh.add_argument(
        "--check-only",
        action="store_true",
        help="Inspect manifest and print missing days/hours and download size without mutating DB",
    )
    p_pull_gh.add_argument(
        "--force",
        action="store_true",
        help="Re-download all rolling days, today's hours, and meta packages regardless of cached receipts",
    )
    p_pull_gh.add_argument("--no-export", action="store_true", help="Skip generating SnapshotData.lua")
    p_pull_gh.add_argument("--log-file", default=None, help="Override rotating sync.log path")
    p_pull_gh.set_defaults(func=run_pull_github)

    p_pub_gh = sub.add_parser(
        "publish-github",
        help="Build 30-day rolling daily/hourly .csv.gz bundle and publish delta assets to GitHub Releases",
    )
    p_pub_gh.add_argument(
        "--repo",
        default=None,
        help=f"GitHub data repo slug (default: {DEFAULT_GITHUB_REPO})",
    )
    p_pub_gh.add_argument(
        "--tag",
        default=None,
        help=f"GitHub Release tag (default: {DEFAULT_GITHUB_TAG})",
    )
    p_pub_gh.add_argument(
        "--token",
        default=None,
        help="GitHub API token (defaults to GITHUB_TOKEN env var when not --dry-run)",
    )
    p_pub_gh.add_argument("--stage-dir", default=None, help="Directory to write staged bundle assets")
    p_pub_gh.add_argument("--db", default=None, help="Override SQLite DB path")
    p_pub_gh.add_argument("--out-dir", default=None, help="Override MerchantMaster_Snapshots dir")
    p_pub_gh.add_argument(
        "--dry-run",
        action="store_true",
        help="Build bundle locally and print planned upload summary without calling GitHub API",
    )
    p_pub_gh.add_argument(
        "--force",
        action="store_true",
        help="Bypass unchanged shortcut and verify/upload any differing assets",
    )
    p_pub_gh.add_argument("--log-file", default=None, help="Override rotating sync.log path")
    p_pub_gh.set_defaults(func=run_publish_github)

    p_status = sub.add_parser("status", help="Show DB coverage, last sync age, and export status")
    p_status.add_argument("--db", default=None, help="Override SQLite DB path")
    p_status.add_argument("--out-dir", default=None, help="Override MerchantMaster_Snapshots dir")
    p_status.set_defaults(func=run_status)

    p_inspect = sub.add_parser("inspect", help="Inspect one item's latest snapshot and 7x24 heatmap")
    p_inspect.add_argument("item_id", type=int, help="WoW numeric itemID")
    p_inspect.add_argument("--economy", default="Normal-Horde", help="Economy key (default: Normal-Horde)")
    p_inspect.add_argument("--db", default=None, help="Override SQLite DB path")
    p_inspect.set_defaults(func=run_inspect)

    p_export = sub.add_parser("export", help="Export SnapshotData.lua from current SQLite DB")
    p_export.add_argument("--db", default=None, help="Override SQLite DB path")
    p_export.add_argument("--out-dir", default=None, help="Override MerchantMaster_Snapshots dir")
    p_export.add_argument("--max-bytes", type=int, default=None, help="Max export byte cap")
    p_export.set_defaults(func=run_export)

    p_disc = sub.add_parser(
        "discover",
        help="Query Blizzard Forever rulesets and auction houses (and optionally save house_map.json)",
    )
    p_disc.add_argument(
        "--region",
        default=DEFAULT_BLIZZARD_REGION,
        help="Blizzard API region (default: eu)",
    )
    p_disc.add_argument(
        "--save-house",
        action="append",
        default=None,
        metavar="RULESET:HOUSE=ECONOMY",
        help="Save non-secret house mapping to house_map.json (e.g. 2:114=Normal-Horde)",
    )
    p_disc.add_argument(
        "--house-map-file",
        default=None,
        help="Override non-secret house_map.json path",
    )
    p_disc.set_defaults(func=run_discover)

    p_inst = sub.add_parser(
        "install-task",
        help="Register per-user background scheduled task (default: every 15 minutes)",
    )
    p_inst.add_argument("--source", choices=VALID_SYNC_MODES, default=None)
    p_inst.add_argument("--repo", default=None, help="Override GitHub repo slug (owner/repo) for github/publisher mode")
    p_inst.add_argument("--tag", default=None, help="Override GitHub Release tag for github/publisher mode")
    p_inst.add_argument("--db", default=None)
    p_inst.add_argument("--out-dir", default=None)
    p_inst.add_argument("--log-file", default=None)
    p_inst.add_argument(
        "--every-minutes",
        type=int,
        default=DEFAULT_INTERVAL_MINUTES,
        help="Schedule interval in minutes (1..1439, default: 15; 60 uses 1h)",
    )
    p_inst.add_argument("--dry-run", action="store_true", help="Print scheduler command/definition without executing")
    p_inst.set_defaults(func=run_install_task)

    p_uninst = sub.add_parser("uninstall-task", help="Remove per-user background scheduled task")
    p_uninst.add_argument("--dry-run", action="store_true", help="Print scheduler command without executing")
    p_uninst.set_defaults(func=run_uninstall_task)

    p_cfg = sub.add_parser(
        "configure",
        help="Configure sync mode, GitHub repo/tag, region, Forever server/house, schedule, retention, storage paths, or API credentials",
    )
    p_cfg.add_argument("--region", choices=("eu", "us", "kr", "tw"), default=None)
    p_cfg.add_argument(
        "--sync-mode",
        choices=VALID_SYNC_MODES,
        default=None,
        help="Sync mode: github (V2 no API key), blizzard (direct API), or publisher",
    )
    p_cfg.add_argument("--github-repo", default=None, help="GitHub data repo slug (owner/repo)")
    p_cfg.add_argument("--github-tag", default=None, help="GitHub Release tag (e.g. snapshots-live)")
    p_cfg.add_argument(
        "--house",
        action="append",
        default=None,
        help="Server preset (e.g. Normal-Horde) or RULESET:HOUSE=ECONOMY",
    )
    p_cfg.add_argument("--clear-houses", action="store_true", help="Clear existing mapped houses first")
    p_cfg.add_argument("--house-map-file", default=None, help="Override non-secret house_map.json path")
    p_cfg.add_argument("--every-minutes", type=int, default=None, help="Sync interval in minutes (1..1439)")
    p_cfg.add_argument("--retention-days", type=int, default=None, help="SQLite retention days (1..3650)")
    p_cfg.add_argument("--max-export-mb", type=int, default=None, help="Max SnapshotData.lua cap in MB (1..64)")
    p_cfg.add_argument("--db-path", default=None, help="Custom snapshots.sqlite3 path")
    p_cfg.add_argument("--out-dir", default=None, help="Custom MerchantMaster_Snapshots dir")
    p_cfg.add_argument("--source", choices=VALID_SYNC_MODES, default=None)
    p_cfg.add_argument(
        "--client-id",
        default=None,
        help="Blizzard API Client ID (saved to user environment on Windows or mode-0600 credentials.env on Linux/macOS)",
    )
    p_cfg.add_argument(
        "--client-secret",
        default=None,
        help="Blizzard API Client Secret (saved to user environment on Windows or mode-0600 credentials.env on Linux/macOS)",
    )
    p_cfg.add_argument("--prompt-creds", action="store_true", help="Prompt interactively for masked Blizzard credentials")
    p_cfg.add_argument("--apply-task", action="store_true", help="Install/update the background scheduled task")
    p_cfg.add_argument("--sync-now", action="store_true", help="Run sync and export immediately after saving")
    p_cfg.add_argument("--vacuum", action="store_true", help="Checkpoint WAL and VACUUM SQLite database")
    p_cfg.set_defaults(func=run_configure)

    p_gui = sub.add_parser("setup-gui", help="Launch visual Setup & Runner Console window")
    p_gui.set_defaults(func=run_setup_gui)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
