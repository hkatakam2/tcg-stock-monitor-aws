"""Discord webhook notification builder and sender (stdlib only)."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

from src.monitor import _alert_dedupe_key, _truncate_text


USER_AGENT = "tcg-stock-monitor-aws/1.0"
DISCORD_FIELD_LIMIT = 1024
DISCORD_DESCRIPTION_LIMIT = 4096

COLOR_RESTOCK = 0x2ECC71   # green
COLOR_NEW_STOCK = 0x3498DB # blue
COLOR_ERROR = 0xE74C3C     # red


def _format_discord_line(item: Dict[str, Any]) -> str:
    title = str(item.get("title") or item.get("handle") or "Unknown item").strip()
    price = str(item.get("price") or "").strip()
    url = str(item.get("url") or "").strip()
    label = f"[{title}]({url})" if url else title
    if price:
        return f"• {label} — {price}"
    return f"• {label}"


def _format_section_lines(items: List[str], limit: int = DISCORD_FIELD_LIMIT) -> str:
    lines: List[str] = []
    current_len = 0
    for idx, line in enumerate(items):
        remaining = len(items) - idx
        candidate = line if not lines else f"\n{line}"
        suffix = f"\n...and {remaining} more" if remaining > 1 else ""
        if current_len + len(candidate) + len(suffix) > limit:
            if not lines:
                return _truncate_text(line, limit)
            lines.append(f"...and {remaining} more")
            break
        lines.append(line)
        current_len += len(candidate)
    return "\n".join(lines)


def build_discord_payload(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
) -> Optional[Dict[str, Any]]:
    """Build a Discord webhook payload from batch_diff output, or None if quiet."""
    alerts = diff_result.get("alerts") or {}
    raw_restocks = alerts.get("restocks") or []
    raw_new_in_stock = alerts.get("new_in_stock") or []

    seen_keys = set()
    restocks: List[Dict[str, Any]] = []
    for item in raw_restocks:
        if not isinstance(item, dict):
            continue
        key = _alert_dedupe_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        restocks.append(item)

    new_in_stock: List[Dict[str, Any]] = []
    for item in raw_new_in_stock:
        if not isinstance(item, dict):
            continue
        key = _alert_dedupe_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        new_in_stock.append(item)

    persistent_errors: List[Dict[str, Any]] = []
    for err in diff_result.get("errors") or []:
        if not isinstance(err, dict):
            continue
        try:
            consecutive = int(err.get("consecutive_errors", 0))
        except (TypeError, ValueError):
            continue
        if consecutive == error_threshold or (
            consecutive > error_threshold
            and error_repeat_interval > 0
            and (consecutive - error_threshold) % error_repeat_interval == 0
        ):
            persistent_errors.append(err)

    if not restocks and not new_in_stock and not persistent_errors:
        return None

    has_stock = bool(restocks or new_in_stock)
    if restocks:
        color = COLOR_RESTOCK
    elif new_in_stock:
        color = COLOR_NEW_STOCK
    else:
        color = COLOR_ERROR

    title = "TCG Stock Alert" if has_stock else "TCG Monitor Error"
    fields: List[Dict[str, Any]] = []

    if restocks:
        restock_lines = [_format_discord_line(item) for item in restocks]
        fields.append(
            {
                "name": f"Restocks ({len(restocks)})",
                "value": _format_section_lines(restock_lines, DISCORD_FIELD_LIMIT),
                "inline": False,
            }
        )

    if new_in_stock:
        new_lines = [_format_discord_line(item) for item in new_in_stock]
        fields.append(
            {
                "name": f"New In-Stock ({len(new_in_stock)})",
                "value": _format_section_lines(new_lines, DISCORD_FIELD_LIMIT),
                "inline": False,
            }
        )

    if persistent_errors:
        err_lines = [
            f"• {err.get('target_name') or err.get('target_id') or 'Unknown'} "
            f"({err.get('consecutive_errors')}x): {_truncate_text(str(err.get('error') or 'Unknown error'), 120)}"
            for err in persistent_errors
        ]
        fields.append(
            {
                "name": f"Persistent Errors ({len(persistent_errors)})",
                "value": _format_section_lines(err_lines, DISCORD_FIELD_LIMIT),
                "inline": False,
            }
        )

    embed: Dict[str, Any] = {
        "title": title,
        "color": color,
        "fields": fields,
    }
    run_at = diff_result.get("run_at")
    if run_at:
        embed["timestamp"] = str(run_at)
        embed["description"] = _truncate_text(
            f"Detected at `{run_at}`", DISCORD_DESCRIPTION_LIMIT
        )

    return {"embeds": [embed]}


def send_discord_webhook(
    webhook_url: str,
    payload: Dict[str, Any],
    timeout: int = 10,
) -> Dict[str, Any]:
    """POST a JSON payload to a Discord webhook URL using Python stdlib."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return {"sent": True, "status": status}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return {
            "sent": False,
            "status": exc.code,
            "error": err_body or str(exc),
        }
    except (urllib.error.URLError, OSError) as exc:
        return {"sent": False, "error": str(exc)}
