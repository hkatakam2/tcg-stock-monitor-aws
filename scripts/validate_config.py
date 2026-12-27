#!/usr/bin/env python3
"""Validate targets.json structure, safe relative paths, HTTPS URLs, and USD invariants."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import sys
from typing import Any
from urllib.parse import urlparse

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "targets.json"
REQUIRED_TARGET_FIELDS = ("id", "site", "name", "state_file", "url")


ALLOWED_FILTER_KEYS = frozenset(
    {
        "include_keywords",
        "exclude_keywords",
        "include_product_types",
        "exclude_product_types",
    }
)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_safe_relative_path(value: Any) -> bool:
    if not _is_non_empty_str(value):
        return False
    if "\\" in value or value.startswith("/"):
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts


def _is_valid_https_url(value: Any) -> bool:
    if not _is_non_empty_str(value) or not value.startswith("https://"):
        return False
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.hostname)


def validate_config(config: Any) -> list[str]:
    """Return a list of validation error messages for a parsed targets configuration."""
    errors: list[str] = []
    if not isinstance(config, dict):
        return ["Top-level configuration must be a JSON object."]

    health_file = config.get("health_file")
    if not _is_safe_relative_path(health_file):
        errors.append(
            f"health_file must be a non-empty safe relative path without '..' or leading '/': {health_file!r}"
        )

    if "retry_wait_seconds" in config:
        retry_wait = config["retry_wait_seconds"]
        if not _is_number(retry_wait) or retry_wait < 0:
            errors.append(f"retry_wait_seconds must be a non-negative number: {retry_wait!r}")

    if "max_retries" in config:
        max_retries = config["max_retries"]
        if not _is_int(max_retries) or max_retries < 0:
            errors.append(f"max_retries must be a non-negative integer: {max_retries!r}")

    sites = config.get("sites")
    if not isinstance(sites, dict) or not sites:
        errors.append("sites must be a non-empty JSON object.")
        sites = {}
    else:
        for site_name, site_cfg in sites.items():
            if not _is_non_empty_str(site_name):
                errors.append(f"Site name must be a non-empty string: {site_name!r}")
                continue
            if not isinstance(site_cfg, dict):
                errors.append(f"Site '{site_name}' config must be a JSON object.")
                continue
            if not _is_valid_https_url(site_cfg.get("base_url")):
                errors.append(
                    f"Site '{site_name}' base_url must be a valid https:// URL: {site_cfg.get('base_url')!r}"
                )
            if "max_pages" in site_cfg:
                max_pages = site_cfg["max_pages"]
                if not _is_int(max_pages) or max_pages < 1:
                    errors.append(f"Site '{site_name}' max_pages must be an integer >= 1: {max_pages!r}")
            if "request_delay_seconds" in site_cfg:
                delay = site_cfg["request_delay_seconds"]
                if not _is_number(delay) or delay < 0:
                    errors.append(
                        f"Site '{site_name}' request_delay_seconds must be a non-negative number: {delay!r}"
                    )
            if site_cfg.get("currency") != "USD":
                errors.append(f"Site '{site_name}' currency must be 'USD': {site_cfg.get('currency')!r}")
            if site_cfg.get("currency_prefix") != "$":
                errors.append(
                    f"Site '{site_name}' currency_prefix must be '$': {site_cfg.get('currency_prefix')!r}"
                )

    targets = config.get("targets")
    if not isinstance(targets, list) or not targets:
        errors.append("targets must be a non-empty JSON array.")
        return errors

    seen_ids: set[str] = set()
    seen_state_files: set[str] = set()
    for index, target in enumerate(targets):
        label = f"targets[{index}]"
        if not isinstance(target, dict):
            errors.append(f"{label} must be a JSON object.")
            continue

        for field in REQUIRED_TARGET_FIELDS:
            if not _is_non_empty_str(target.get(field)):
                errors.append(f"{label}.{field} must be a non-empty string.")

        target_id = target.get("id")
        if _is_non_empty_str(target_id):
            label = f"target '{target_id}'"
            if target_id in seen_ids:
                errors.append(f"Duplicate target id: '{target_id}'.")
            seen_ids.add(target_id)

        site_ref = target.get("site")
        if _is_non_empty_str(site_ref) and site_ref not in sites:
            errors.append(f"{label} references unknown site '{site_ref}'.")

        state_file = target.get("state_file")
        if _is_non_empty_str(state_file):
            if not _is_safe_relative_path(state_file):
                errors.append(
                    f"{label} state_file must be a safe relative path without '..' or leading '/': {state_file!r}"
                )
            elif state_file in seen_state_files:
                errors.append(f"Duplicate target state_file: '{state_file}'.")
            else:
                seen_state_files.add(state_file)

        url = target.get("url")
        if _is_non_empty_str(url) and not _is_valid_https_url(url):
            errors.append(f"{label} url must be a valid https:// URL: {url!r}")

        if "enabled" in target and not isinstance(target["enabled"], bool):
            errors.append(f"{label} enabled must be a boolean: {target['enabled']!r}")

        if "notify" in target and not isinstance(target["notify"], bool):
            errors.append(f"{label} notify must be a boolean: {target['notify']!r}")

        if "filters" in target:
            filters = target["filters"]
            if not isinstance(filters, dict):
                errors.append(f"{label} filters must be a JSON object.")
            else:
                for key, value in filters.items():
                    if key not in ALLOWED_FILTER_KEYS:
                        errors.append(f"{label} filters contains unknown key '{key}'.")
                        continue
                    if not isinstance(value, list) or not all(_is_non_empty_str(entry) for entry in value):
                        errors.append(
                            f"{label} filters.{key} must be a list of non-empty strings."
                        )

    return errors


def validate_config_file(path: Path) -> list[str]:
    """Load JSON from path and return a list of validation errors."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"Could not read config file '{path}': {exc}"]

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return [f"Invalid JSON in '{path}': {exc}"]

    return validate_config(parsed)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1:
        print("Usage: validate_config.py [path/to/targets.json]", file=sys.stderr)
        return 2

    config_path = Path(args[0]) if args else DEFAULT_CONFIG_PATH
    errors = validate_config_file(config_path)
    if errors:
        print(f"Config validation failed for {config_path}:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    data = json.loads(config_path.read_text(encoding="utf-8"))
    print(f"Config valid: {config_path} ({len(data['sites'])} sites, {len(data['targets'])} targets)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
