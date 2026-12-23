"""Unified entrypoint wiring local or S3 state, Playwright scraper, diff engine, and Discord."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable, Dict, List, Optional

from src import monitor, notifier, scraper


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "targets.json"
DEFAULT_STATE_DIR = REPO_ROOT / "state"


def _is_not_found_error(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str((response.get("Error") or {}).get("Code") or "")
    status = str((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or "")
    return code in ("NoSuchKey", "404", "NotFound") or status == "404"


def _state_files(config: Dict[str, Any]) -> List[str]:
    files = [str(config.get("health_file") or "run_health.json")]
    for target_cfg in config.get("targets") or []:
        if isinstance(target_cfg, dict):
            state_file = target_cfg.get("state_file")
            if state_file:
                files.append(str(state_file))
    return files


class LocalStateStore:
    """Stores baselines/*.json and run_health.json on the local filesystem."""

    def __init__(self, state_dir: Path = DEFAULT_STATE_DIR) -> None:
        self.state_dir = Path(state_dir).resolve()

    def describe(self) -> str:
        return str(self.state_dir)

    def _target_path(self, rel_path: str) -> Path:
        resolved = (self.state_dir / rel_path.lstrip("/")).resolve()
        resolved.relative_to(self.state_dir)
        return resolved

    def download_state(self, config: Dict[str, Any], work_dir: Path) -> List[str]:
        """Copy existing state JSON files from state_dir into work_dir."""
        downloaded: List[str] = []
        for rel_path in _state_files(config):
            src = self._target_path(rel_path)
            if not src.exists():
                continue
            dest = work_dir / rel_path.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(dest))
            downloaded.append(rel_path)
        return downloaded

    def upload_state(self, config: Dict[str, Any], work_dir: Path) -> List[str]:
        """Atomically persist updated state JSON files from work_dir into state_dir."""
        uploaded: List[str] = []
        for rel_path in _state_files(config):
            src = work_dir / rel_path.lstrip("/")
            if not src.exists():
                continue
            dest = self._target_path(rel_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: Optional[str] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=str(dest.parent),
                    prefix=f".{dest.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    tmp_path = handle.name
                    handle.write(src.read_bytes())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, str(dest))
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            uploaded.append(rel_path)
        return uploaded


class S3StateStore:
    """Stores baselines/*.json and run_health.json in an Amazon S3 bucket."""

    def __init__(self, bucket: str, prefix: str = "", s3_client: Any = None) -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._s3_client = s3_client

    def describe(self) -> str:
        if self.prefix:
            return f"s3://{self.bucket}/{self.prefix}"
        return f"s3://{self.bucket}"

    @property
    def s3(self) -> Any:
        if self._s3_client is None:
            import boto3

            self._s3_client = boto3.client("s3")
        return self._s3_client

    def _object_key(self, rel_path: str) -> str:
        clean = rel_path.lstrip("/")
        if self.prefix:
            return f"{self.prefix}/{clean}"
        return clean

    def download_state(self, config: Dict[str, Any], work_dir: Path) -> List[str]:
        """Download existing state JSON files from S3 into work_dir."""
        downloaded: List[str] = []
        for rel_path in _state_files(config):
            key = self._object_key(rel_path)
            dest = work_dir / rel_path
            try:
                obj = self.s3.get_object(Bucket=self.bucket, Key=key)
                body = obj["Body"].read()
            except Exception as exc:
                if _is_not_found_error(exc):
                    continue
                raise
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
            downloaded.append(rel_path)
        return downloaded

    def upload_state(self, config: Dict[str, Any], work_dir: Path) -> List[str]:
        """Upload updated state JSON files from work_dir back to S3."""
        uploaded: List[str] = []
        for rel_path in _state_files(config):
            src = work_dir / rel_path
            if not src.exists():
                continue
            key = self._object_key(rel_path)
            self.s3.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=src.read_bytes(),
                ContentType="application/json",
            )
            uploaded.append(rel_path)
        return uploaded


def create_state_store(
    backend: str,
    *,
    state_dir: Optional[Path] = None,
    bucket: str = "",
    prefix: str = "",
) -> Any:
    """Create either a LocalStateStore or S3StateStore from backend name."""
    mode = (backend or "").strip().lower()
    if mode == "local":
        return LocalStateStore(state_dir=state_dir or DEFAULT_STATE_DIR)
    if mode == "s3":
        clean_bucket = bucket.strip()
        if not clean_bucket:
            raise ValueError("STATE_BUCKET environment variable is required when STATE_BACKEND=s3")
        return S3StateStore(bucket=clean_bucket, prefix=prefix.strip())
    raise ValueError(f"Unsupported STATE_BACKEND: {backend!r} (expected 'local' or 's3')")


def _parse_csv_list(value: Any) -> List[str]:
    if value is None:
        return []
    raw_items: List[Any]
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raw_items = [str(value)]

    result: List[str] = []
    seen = set()
    for item in raw_items:
        for part in str(item).split(","):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
    return result


def filter_config_targets(
    config: Dict[str, Any],
    sites: Optional[List[str]] = None,
    target_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Filter configured targets by site name and/or target ID."""
    site_list = _parse_csv_list(sites)
    target_list = _parse_csv_list(target_ids)
    raw_targets = [t for t in (config.get("targets") or []) if isinstance(t, dict)]

    known_target_ids = {str(t.get("id") or "").strip() for t in raw_targets} - {""}
    if target_list:
        unknown_targets = [tid for tid in target_list if tid not in known_target_ids]
        if unknown_targets:
            raise ValueError(f"Unknown target ID(s): {', '.join(unknown_targets)}")

    known_sites = set((config.get("sites") or {}).keys()) | {
        str(t.get("site") or "").strip() for t in raw_targets
    }
    known_sites.discard("")
    if site_list:
        unknown_sites = [site for site in site_list if site not in known_sites]
        if unknown_sites:
            raise ValueError(f"Unknown site(s): {', '.join(unknown_sites)}")

    selected: List[Dict[str, Any]] = []
    for target in raw_targets:
        tid = str(target.get("id") or "").strip()
        tsite = str(target.get("site") or "").strip()
        if target_list:
            if tid in target_list and (not site_list or tsite in site_list):
                selected.append(target)
        else:
            if target.get("enabled", True) is False:
                continue
            if not site_list or tsite in site_list:
                selected.append(target)

    if not selected:
        raise ValueError("No targets matched the requested filters")

    return {**config, "targets": selected}


def run_monitor(
    config_path: Path,
    state_store: Any,
    webhook_url: str = "",
    scrape_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    notify_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    dry_run: bool = False,
    suppress_notifications: bool = False,
    sites: Optional[List[str]] = None,
    target_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Execute one full monitor cycle: download state, scrape, diff, upload, notify."""
    raw_config = monitor.load_config(config_path)
    config = filter_config_targets(raw_config, sites=sites, target_ids=target_ids)
    active_scrape = scrape_fn if scrape_fn is not None else scraper.scrape_all_targets
    active_notify = notify_fn if notify_fn is not None else notifier.send_discord_webhook

    with tempfile.TemporaryDirectory(prefix="tcg-monitor-") as tmpdir:
        work_dir = Path(tmpdir)
        tmp_config_path = work_dir / config_path.name
        monitor.atomic_write_json(tmp_config_path, config)

        downloaded = state_store.download_state(config, work_dir)
        scrape_result = active_scrape(config)
        diff_result = monitor.batch_diff(tmp_config_path, scrape_result, allow_init=True)

        uploaded: List[str] = []
        if not dry_run:
            uploaded = state_store.upload_state(config, work_dir)

    payload = notifier.build_discord_payload(diff_result)
    if payload is None:
        notification: Dict[str, Any] = {"sent": False, "reason": "no_actionable_alerts"}
    elif dry_run:
        notification = {"sent": False, "reason": "dry_run", "payload_preview": payload}
    elif suppress_notifications:
        notification = {"sent": False, "reason": "notifications_suppressed"}
    elif not webhook_url:
        notification = {"sent": False, "reason": "missing_webhook_url"}
    else:
        notification = active_notify(webhook_url, payload)

    return {
        "run_at": diff_result["run_at"],
        "dry_run": dry_run,
        "state_backend": state_store.describe() if hasattr(state_store, "describe") else "",
        "summary": diff_result["summary"],
        "alerts": diff_result["alerts"],
        "targets": diff_result["targets"],
        "errors": diff_result["errors"],
        "state_downloaded": downloaded,
        "state_uploaded": uploaded,
        "notification": notification,
    }


def get_monitor_status(
    config_path: Path,
    state_store: Any,
    sites: Optional[List[str]] = None,
    target_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Return baseline status and health metrics for configured targets from state_store."""
    raw_config = monitor.load_config(config_path)
    config = filter_config_targets(raw_config, sites=sites, target_ids=target_ids)

    with tempfile.TemporaryDirectory(prefix="tcg-monitor-status-") as tmpdir:
        work_dir = Path(tmpdir)
        tmp_config_path = work_dir / config_path.name
        monitor.atomic_write_json(tmp_config_path, config)
        state_store.download_state(config, work_dir)
        status = monitor.get_status(tmp_config_path)

    status["config"] = str(config_path.resolve())
    status["state_location"] = state_store.describe() if hasattr(state_store, "describe") else ""
    return status


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def load_dotenv_if_present(dotenv_path: Path) -> None:
    """Load simple KEY=VALUE lines from a .env file without overriding existing env vars."""
    if not dotenv_path.is_file():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def lambda_handler(event: Optional[Dict[str, Any]], context: Any) -> Dict[str, Any]:
    """AWS Lambda entrypoint."""
    event = event if isinstance(event, dict) else {}
    backend = str(event.get("state_backend", os.environ.get("STATE_BACKEND", "s3"))).strip().lower() or "s3"
    state_dir = Path(os.environ.get("STATE_DIR", str(DEFAULT_STATE_DIR)))
    bucket = os.environ.get("STATE_BUCKET", "").strip()
    prefix = os.environ.get("STATE_PREFIX", "").strip()
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    config_path = Path(os.environ.get("CONFIG_PATH", str(DEFAULT_CONFIG_PATH)))
    dry_run = _parse_bool(event.get("dry_run", os.environ.get("DRY_RUN", "false")))
    suppress_notifications = _parse_bool(
        event.get("suppress_notifications", os.environ.get("SUPPRESS_NOTIFICATIONS", "false"))
    )
    sites = _parse_csv_list(event.get("sites", os.environ.get("ENABLED_SITES", "")))
    target_ids = _parse_csv_list(event.get("targets", os.environ.get("ENABLED_TARGETS", "")))

    state_store = create_state_store(
        backend,
        state_dir=state_dir,
        bucket=bucket,
        prefix=prefix,
    )
    result = run_monitor(
        config_path=config_path,
        state_store=state_store,
        webhook_url=webhook_url,
        dry_run=dry_run,
        suppress_notifications=suppress_notifications,
        sites=sites,
        target_ids=target_ids,
    )
    print(json.dumps(result, ensure_ascii=False))
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run TCG stock monitor locally or against S3 state."
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("CONFIG_PATH", str(DEFAULT_CONFIG_PATH)),
        help="Path to targets.json config file.",
    )
    parser.add_argument(
        "--state-backend",
        choices=["local", "s3"],
        default=os.environ.get("STATE_BACKEND", "local").strip().lower() or "local",
        help="State storage backend (default: STATE_BACKEND or 'local').",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("STATE_DIR", str(DEFAULT_STATE_DIR)),
        help="Local state directory when --state-backend=local.",
    )
    parser.add_argument(
        "--state-bucket",
        default=os.environ.get("STATE_BUCKET", ""),
        help="S3 bucket name when --state-backend=s3.",
    )
    parser.add_argument(
        "--state-prefix",
        default=os.environ.get("STATE_PREFIX", ""),
        help="Optional S3 key prefix when --state-backend=s3.",
    )
    parser.add_argument(
        "--webhook-url",
        default=os.environ.get("DISCORD_WEBHOOK_URL", ""),
        help="Discord webhook URL for alerts (default: DISCORD_WEBHOOK_URL).",
    )
    parser.add_argument(
        "--site",
        action="append",
        default=None,
        help="Only run targets for this site (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="Only run specific target ID (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=_parse_bool(os.environ.get("DRY_RUN", "false")),
        help="Scrape and diff without writing state or sending Discord alerts.",
    )
    parser.add_argument(
        "--suppress-notifications",
        action="store_true",
        default=_parse_bool(os.environ.get("SUPPRESS_NOTIFICATIONS", "false")),
        help="Write updated state without sending Discord alerts (useful for silent baseline expansion).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current baseline/health status without scraping.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv_if_present(REPO_ROOT / ".env")
    args = build_arg_parser().parse_args(argv)

    config_path = Path(args.config)
    state_store = create_state_store(
        args.state_backend,
        state_dir=Path(args.state_dir),
        bucket=args.state_bucket,
        prefix=args.state_prefix,
    )
    sites = (
        _parse_csv_list(args.site)
        if args.site is not None
        else _parse_csv_list(os.environ.get("ENABLED_SITES", ""))
    )
    target_ids = (
        _parse_csv_list(args.target)
        if args.target is not None
        else _parse_csv_list(os.environ.get("ENABLED_TARGETS", ""))
    )

    if args.status:
        result = get_monitor_status(
            config_path=config_path,
            state_store=state_store,
            sites=sites,
            target_ids=target_ids,
        )
    else:
        result = run_monitor(
            config_path=config_path,
            state_store=state_store,
            webhook_url=args.webhook_url.strip(),
            dry_run=args.dry_run,
            suppress_notifications=args.suppress_notifications,
            sites=sites,
            target_ids=target_ids,
        )

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
