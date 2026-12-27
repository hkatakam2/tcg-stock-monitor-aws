"""Discord webhook notification builders and senders (stdlib only)."""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from src.monitor import _alert_dedupe_key, _truncate_text


USER_AGENT = "tcg-stock-monitor-aws/1.0"
DISCORD_CONTENT_LIMIT = 2000
DISCORD_TITLE_LIMIT = 250
DISCORD_AUTHOR_LIMIT = 256
DISCORD_FIELD_LIMIT = 1024
DISCORD_DESCRIPTION_LIMIT = 4096
DISCORD_FOOTER_LIMIT = 2048
DISCORD_MAX_EMBEDS = 10
DISCORD_SAFE_EMBED_CHARS = 5600
MAX_STOCK_CARDS = 20

COLOR_RESTOCK = 0x2ECC71    # green
COLOR_NEW_STOCK = 0x3498DB  # blue
COLOR_ERROR = 0xE74C3C      # red
COLOR_HEARTBEAT = 0x95A5A6  # neutral gray

SAMPLE_PREFIX = "🧪 **[SAMPLE]** "

_MERGE_FIELDS = (
    "price",
    "compare_at_price",
    "image_url",
    "variant_id",
    "available_variants",
    "product_type",
    "previous_price",
    "url",
)


def _safe_http_url(url: Any) -> Optional[str]:
    if not url:
        return None
    text = str(url).strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    split = urlsplit(text)
    if split.scheme not in ("http", "https") or not split.netloc:
        return None
    return text


def _build_shopify_cart_url(product_url: Optional[str], variant_id: Any) -> Optional[str]:
    safe_url = _safe_http_url(product_url)
    if not safe_url:
        return None
    vid = str(variant_id or "").strip()
    if not vid.isdigit():
        return None
    split = urlsplit(safe_url)
    return f"{split.scheme}://{split.netloc}/cart/{vid}:1"


def _is_generic_all_target(target_name: Any) -> bool:
    return "(all)" in str(target_name or "").lower()


def _site_display_name(item: Dict[str, Any]) -> str:
    site = str(item.get("site") or "").strip().lower()
    if site == "hobbiesville":
        return "Hobbiesville"
    if site == "laytongaming":
        return "Layton Gaming"
    target_name = str(item.get("target_name") or "").strip()
    if "—" in target_name:
        return target_name.split("—", 1)[0].strip()
    if site:
        return site.replace("_", " ").replace("-", " ").title()
    url = _safe_http_url(item.get("url"))
    if url:
        return urlsplit(url).netloc.removeprefix("www.")
    return "Store"


def _format_domain(item: Dict[str, Any]) -> str:
    url = _safe_http_url(item.get("url")) or _safe_http_url(item.get("target_url"))
    if url:
        return urlsplit(url).netloc.removeprefix("www.")
    return str(item.get("site") or "TCG Stock Monitor")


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


def _embed_char_count(embed: Dict[str, Any]) -> int:
    total = 0
    total += len(str(embed.get("title") or ""))
    total += len(str(embed.get("description") or ""))
    author = embed.get("author")
    if isinstance(author, dict):
        total += len(str(author.get("name") or ""))
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(str(footer.get("text") or ""))
    for field in embed.get("fields") or []:
        if isinstance(field, dict):
            total += len(str(field.get("name") or ""))
            total += len(str(field.get("value") or ""))
    return total


def _merge_alert_item(existing: Dict[str, Any], candidate: Dict[str, Any]) -> Dict[str, Any]:
    existing_generic = _is_generic_all_target(existing.get("target_name"))
    candidate_generic = _is_generic_all_target(candidate.get("target_name"))
    if existing_generic and not candidate_generic and candidate.get("target_name"):
        existing["target_name"] = candidate["target_name"]
        if candidate.get("target_id"):
            existing["target_id"] = candidate["target_id"]
        if candidate.get("target_url"):
            existing["target_url"] = candidate["target_url"]
    elif not existing.get("target_url") and candidate.get("target_url"):
        existing["target_url"] = candidate["target_url"]

    for key in _MERGE_FIELDS:
        if not existing.get(key) and candidate.get(key):
            existing[key] = candidate[key]
    if candidate.get("is_preorder"):
        existing["is_preorder"] = True
    return existing


def collect_alerts(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
) -> Dict[str, List[Dict[str, Any]]]:
    """Deduplicate actionable stock alerts and filter persistent/alertable errors."""
    alerts = diff_result.get("alerts") or {}
    raw_restocks = alerts.get("restocks") or []
    raw_new_in_stock = alerts.get("new_in_stock") or []

    restock_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    restocks: List[Dict[str, Any]] = []
    for item in raw_restocks:
        if not isinstance(item, dict):
            continue
        if item.get("notify") is False:
            continue
        key = _alert_dedupe_key(item)
        if key in restock_map:
            _merge_alert_item(restock_map[key], item)
            continue
        copied = dict(item)
        restock_map[key] = copied
        restocks.append(copied)

    new_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    new_in_stock: List[Dict[str, Any]] = []
    for item in raw_new_in_stock:
        if not isinstance(item, dict):
            continue
        if item.get("notify") is False:
            continue
        key = _alert_dedupe_key(item)
        if key in restock_map:
            _merge_alert_item(restock_map[key], item)
            continue
        if key in new_map:
            _merge_alert_item(new_map[key], item)
            continue
        copied = dict(item)
        new_map[key] = copied
        new_in_stock.append(copied)

    all_errors: List[Dict[str, Any]] = []
    alertable_errors: List[Dict[str, Any]] = []
    for err in diff_result.get("errors") or []:
        if not isinstance(err, dict):
            continue
        all_errors.append(err)
        try:
            consecutive = int(err.get("consecutive_errors", 0))
        except (TypeError, ValueError):
            continue
        if consecutive == error_threshold or (
            consecutive > error_threshold
            and error_repeat_interval > 0
            and (consecutive - error_threshold) % error_repeat_interval == 0
        ):
            alertable_errors.append(err)

    return {
        "restocks": restocks,
        "new_in_stock": new_in_stock,
        "alertable_errors": alertable_errors,
        "all_errors": all_errors,
    }


def _build_stock_headline(
    restocks: List[Dict[str, Any]],
    new_in_stock: List[Dict[str, Any]],
    *,
    sample: bool = False,
) -> str:
    parts: List[str] = []
    if restocks:
        noun = "Restock" if len(restocks) == 1 else "Restocks"
        parts.append(f"{len(restocks)} {noun}")
    if new_in_stock:
        parts.append(f"{len(new_in_stock)} New In-Stock")
    icon = "🟢" if restocks else "🔵"
    counts_text = ", ".join(parts)

    all_items = restocks + new_in_stock
    stores: List[str] = []
    for item in all_items:
        label = _site_display_name(item)
        if label not in stores:
            stores.append(label)
    if len(stores) == 1:
        stores_text = stores[0]
    elif len(stores) == 2:
        stores_text = f"{stores[0]} & {stores[1]}"
    else:
        stores_text = f"{', '.join(stores[:2])} +{len(stores) - 2} more"

    top = all_items[0]
    top_title = _truncate_text(str(top.get("title") or top.get("handle") or "Item").strip(), 80)
    top_price = str(top.get("price") or "").strip()
    top_text = f"{top_title} ({top_price})" if top_price else top_title

    prefix = SAMPLE_PREFIX if sample else ""
    headline = f"{prefix}{icon} **{counts_text}** — {stores_text} | Top: {top_text}"
    return _truncate_text(headline, DISCORD_CONTENT_LIMIT)


def _build_stock_embed(
    item: Dict[str, Any],
    kind: str,
    run_at: Optional[str],
    *,
    sample: bool = False,
) -> Dict[str, Any]:
    is_restock = kind == "restock"
    color = COLOR_RESTOCK if is_restock else COLOR_NEW_STOCK
    badge = "🟢 RESTOCK" if is_restock else "🔵 NEW IN-STOCK"
    target_name = str(item.get("target_name") or _site_display_name(item)).strip()
    target_url = _safe_http_url(item.get("target_url"))
    product_url = _safe_http_url(item.get("url"))
    image_url = _safe_http_url(item.get("image_url"))
    cart_url = _build_shopify_cart_url(product_url, item.get("variant_id"))

    author: Dict[str, Any] = {
        "name": _truncate_text(f"{badge} • {target_name}", DISCORD_AUTHOR_LIMIT)
    }
    if target_url:
        author["url"] = target_url

    title = _truncate_text(str(item.get("title") or item.get("handle") or "Unknown item").strip(), DISCORD_TITLE_LIMIT)
    price = str(item.get("price") or "").strip()
    compare_at_price = str(item.get("compare_at_price") or "").strip()
    previous_price = str(item.get("previous_price") or "").strip()

    if price:
        price_value = f"**{price}**"
        if compare_at_price and compare_at_price != price:
            price_value += f" ~~{compare_at_price}~~"
        elif is_restock and previous_price and previous_price != price:
            price_value += f" (prev {previous_price})"
    else:
        price_value = "Check site"

    is_preorder = bool(item.get("is_preorder"))
    if is_preorder:
        status_value = "Pre-Order (Restocked)" if is_restock else "Pre-Order (New)"
    else:
        status_value = "In Stock (Restocked)" if is_restock else "In Stock (New)"

    fields: List[Dict[str, Any]] = [
        {"name": "Price", "value": _truncate_text(price_value, DISCORD_FIELD_LIMIT), "inline": True},
        {"name": "Status", "value": status_value, "inline": True},
    ]

    raw_variants = item.get("available_variants") or []
    variants = [str(v).strip() for v in raw_variants if str(v).strip()]
    product_type = str(item.get("product_type") or "").strip()
    if variants:
        shown = variants[:3]
        variant_text = ", ".join(shown)
        if len(variants) > 3:
            variant_text += f" (+{len(variants) - 3} more)"
        fields.append(
            {
                "name": "Variants",
                "value": _truncate_text(variant_text, DISCORD_FIELD_LIMIT),
                "inline": True,
            }
        )
    elif product_type:
        fields.append(
            {
                "name": "Category",
                "value": _truncate_text(product_type, DISCORD_FIELD_LIMIT),
                "inline": True,
            }
        )

    link_parts: List[str] = []
    if product_url:
        link_parts.append(f"🔗 **[Open Product Page]({product_url})**")
    if cart_url:
        link_parts.append(f"🛒 **[Add to Cart]({cart_url})**")
    if target_url:
        link_parts.append(f"📂 [View Collection]({target_url})")

    domain = _format_domain(item)
    footer_text = (
        f"{domain} • Sample preview (live alerts include box-art thumbnail)"
        if sample and not image_url
        else domain
    )

    embed: Dict[str, Any] = {
        "author": author,
        "title": title,
        "color": color,
        "fields": fields,
        "footer": {"text": _truncate_text(footer_text, DISCORD_FOOTER_LIMIT)},
    }
    if product_url:
        embed["url"] = product_url
    if link_parts:
        embed["description"] = _truncate_text("  •  ".join(link_parts), DISCORD_DESCRIPTION_LIMIT)
    if image_url:
        embed["thumbnail"] = {"url": image_url}
    if run_at:
        embed["timestamp"] = str(run_at)
    return embed


def _build_overflow_embed(
    remaining_items: List[Tuple[str, Dict[str, Any]]],
    run_at: Optional[str],
) -> Dict[str, Any]:
    collections: List[str] = []
    seen_urls = set()
    for _, item in remaining_items:
        target_name = str(item.get("target_name") or _site_display_name(item)).strip()
        target_url = _safe_http_url(item.get("target_url"))
        key = target_url or target_name
        if key in seen_urls:
            continue
        seen_urls.add(key)
        if target_url:
            collections.append(f"• [{target_name}]({target_url})")
        else:
            collections.append(f"• {target_name}")

    lines = [
        f"{len(remaining_items)} additional item(s) became available in this check.",
        "",
        "Open collection pages to browse all drops:",
        *collections,
    ]
    embed: Dict[str, Any] = {
        "title": f"...and {len(remaining_items)} more in-stock item(s)",
        "color": COLOR_NEW_STOCK,
        "description": _truncate_text("\n".join(lines), DISCORD_DESCRIPTION_LIMIT),
        "footer": {"text": "TCG Stock Monitor"},
    }
    if run_at:
        embed["timestamp"] = str(run_at)
    return embed


def _chunk_embeds(embeds: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    chunks: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    current_chars = 0

    for embed in embeds:
        embed_chars = _embed_char_count(embed)
        if current and (
            len(current) >= DISCORD_MAX_EMBEDS
            or current_chars + embed_chars > DISCORD_SAFE_EMBED_CHARS
        ):
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(embed)
        current_chars += embed_chars

    if current:
        chunks.append(current)
    return chunks


def build_stock_discord_messages(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
    *,
    sample: bool = False,
    max_cards: int = MAX_STOCK_CARDS,
) -> List[Dict[str, Any]]:
    """Build one or more Discord webhook payloads with rich per-item buying cards."""
    collected = collect_alerts(
        diff_result,
        error_threshold=error_threshold,
        error_repeat_interval=error_repeat_interval,
    )
    restocks = collected["restocks"]
    new_in_stock = collected["new_in_stock"]
    if not restocks and not new_in_stock:
        return []

    run_at = diff_result.get("run_at")
    tagged: List[Tuple[str, Dict[str, Any]]] = [
        *[("restock", item) for item in restocks],
        *[("new", item) for item in new_in_stock],
    ]

    limit = max(1, int(max_cards))
    embeds: List[Dict[str, Any]] = []
    if len(tagged) > limit:
        shown_count = max(0, limit - 1)
        for kind, item in tagged[:shown_count]:
            embeds.append(_build_stock_embed(item, kind, run_at, sample=sample))
        embeds.append(_build_overflow_embed(tagged[shown_count:], run_at))
    else:
        for kind, item in tagged:
            embeds.append(_build_stock_embed(item, kind, run_at, sample=sample))

    chunks = _chunk_embeds(embeds)
    headline = _build_stock_headline(restocks, new_in_stock, sample=sample)
    total_chunks = len(chunks)
    payloads: List[Dict[str, Any]] = []

    for idx, chunk in enumerate(chunks, start=1):
        if idx == 1:
            content = headline if total_chunks == 1 else f"{headline} *(Part 1/{total_chunks})*"
        else:
            prefix = SAMPLE_PREFIX if sample else ""
            content = f"{prefix}TCG Stock Alert — Part {idx}/{total_chunks}"
        payloads.append(
            {
                "content": _truncate_text(content, DISCORD_CONTENT_LIMIT),
                "embeds": chunk,
            }
        )
    return payloads


def build_error_discord_payload(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
    *,
    duration_seconds: Optional[float] = None,
    sample: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build a Discord webhook payload for alertable scraper errors, or None if quiet."""
    collected = collect_alerts(
        diff_result,
        error_threshold=error_threshold,
        error_repeat_interval=error_repeat_interval,
    )
    alertable_errors = collected["alertable_errors"]
    if not alertable_errors:
        return None

    summary = diff_result.get("summary") or {}
    total_targets = int(summary.get("total_targets") or len(diff_result.get("targets") or {}) or len(alertable_errors))
    succeeded = int(summary.get("succeeded") or max(0, total_targets - len(collected["all_errors"])))
    failed_count = int(summary.get("errored") or len(collected["all_errors"]))

    prefix = SAMPLE_PREFIX if sample else ""
    content = f"{prefix}🚨 **TCG Monitor Error** — {failed_count}/{total_targets} target(s) failed"

    desc_parts = [f"{succeeded}/{total_targets} targets succeeded", f"{failed_count} failed"]
    if duration_seconds is not None:
        desc_parts.append(f"{duration_seconds:.1f}s")

    err_lines: List[str] = []
    for err in alertable_errors:
        name = str(err.get("target_name") or err.get("target_id") or "Unknown").strip()
        target_url = _safe_http_url(err.get("target_url"))
        label = f"[{name}]({target_url})" if target_url else name
        consecutive = err.get("consecutive_errors", 1)
        reason = _truncate_text(str(err.get("error") or "Unknown error").strip(), 160)
        err_lines.append(f"• {label} ({consecutive}x): {reason}")

    embed: Dict[str, Any] = {
        "title": "TCG Monitor — Scraper Error",
        "color": COLOR_ERROR,
        "description": " • ".join(desc_parts),
        "fields": [
            {
                "name": f"Failed Targets ({len(alertable_errors)})",
                "value": _format_section_lines(err_lines, DISCORD_FIELD_LIMIT),
                "inline": False,
            }
        ],
        "footer": {"text": "Check CloudWatch Logs for [scrape-diag] details"},
    }
    run_at = diff_result.get("run_at")
    if run_at:
        embed["timestamp"] = str(run_at)

    return {"content": _truncate_text(content, DISCORD_CONTENT_LIMIT), "embeds": [embed]}


def build_heartbeat_discord_payload(
    diff_result: Dict[str, Any],
    *,
    duration_seconds: Optional[float] = None,
    sample: bool = False,
) -> Dict[str, Any]:
    """Build a compact neutral Discord heartbeat payload confirming a completed check."""
    summary = diff_result.get("summary") or {}
    targets = diff_result.get("targets") or {}
    all_errors = diff_result.get("errors") or []

    total_targets = int(summary.get("total_targets") or len(targets))
    succeeded = int(summary.get("succeeded") or 0)
    initialized = int(summary.get("initialized") or 0)
    errored = int(summary.get("errored") or len(all_errors))

    prefix = SAMPLE_PREFIX if sample else ""
    if all_errors:
        content = (
            f"{prefix}⚠️ **TCG Monitor OK ({errored} ongoing error(s))** — "
            f"{succeeded}/{total_targets} targets checked, no stock changes"
        )
        title = "Hourly Check Complete — Partial Errors"
    elif initialized > 0:
        content = (
            f"{prefix}🌱 **TCG Monitor Initialized** — seeded {initialized} baseline(s)"
        )
        title = "Baseline Initialized"
    else:
        content = (
            f"{prefix}✅ **TCG Monitor OK** — {succeeded}/{total_targets} targets checked, no stock changes"
        )
        title = "Hourly Check Complete — No Stock Changes"

    desc_parts = [f"{succeeded}/{total_targets} succeeded"]
    if initialized > 0:
        desc_parts.append(f"{initialized} initialized")
    if errored > 0:
        desc_parts.append(f"{errored} failed")
    if duration_seconds is not None:
        desc_parts.append(f"{duration_seconds:.1f}s")

    target_lines: List[str] = []
    if isinstance(targets, dict):
        for tid, info in targets.items():
            if not isinstance(info, dict):
                continue
            name = str(info.get("target_name") or tid).strip()
            if info.get("ok") is False:
                consecutive = info.get("consecutive_errors", 1)
                reason = _truncate_text(str(info.get("error") or "error").strip(), 80)
                target_lines.append(f"⚠️ {name}: {reason} ({consecutive}x)")
            else:
                scanned = int(info.get("scraped_count") or 0)
                counts = info.get("counts") or {}
                in_stock = int(counts.get("in_stock") or 0)
                out_of_stock = int(counts.get("out_of_stock") or 0)
                if info.get("initialized"):
                    target_lines.append(
                        f"🌱 {name}: seeded {scanned} ({in_stock} in stock, {out_of_stock} sold out)"
                    )
                else:
                    target_lines.append(
                        f"✅ {name}: {scanned} scanned ({in_stock} in stock, {out_of_stock} sold out)"
                    )

    fields: List[Dict[str, Any]] = []
    if target_lines:
        fields.append(
            {
                "name": "Targets Checked",
                "value": _format_section_lines(target_lines, DISCORD_FIELD_LIMIT),
                "inline": False,
            }
        )

    embed: Dict[str, Any] = {
        "title": title,
        "color": COLOR_HEARTBEAT,
        "description": " • ".join(desc_parts),
        "fields": fields,
        "footer": {"text": "Hourly heartbeat enabled (discord_notify_on_no_change = true)"},
    }
    run_at = diff_result.get("run_at")
    if run_at:
        embed["timestamp"] = str(run_at)

    return {"content": _truncate_text(content, DISCORD_CONTENT_LIMIT), "embeds": [embed]}


def build_crash_discord_payload(
    error_message: str,
    run_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a red Discord alert payload for an unhandled crash during a monitor run."""
    embed: Dict[str, Any] = {
        "title": "TCG Monitor — Unhandled Crash",
        "color": COLOR_ERROR,
        "description": _truncate_text(
            f"```\n{str(error_message or 'Unknown exception').strip()}\n```",
            DISCORD_DESCRIPTION_LIMIT,
        ),
        "footer": {"text": "Check CloudWatch Logs for full traceback"},
    }
    if run_at:
        embed["timestamp"] = str(run_at)
    return {
        "content": "💥 **TCG Monitor Crashed** — unhandled exception during run",
        "embeds": [embed],
    }


def _lookup_sample_target(
    config: Optional[Dict[str, Any]],
    preferred_id: str,
    fallback_name: str,
    fallback_url: str,
    fallback_site: str,
) -> Dict[str, str]:
    targets = (config or {}).get("targets") or []
    for entry in targets:
        if isinstance(entry, dict) and str(entry.get("id") or "") == preferred_id:
            return {
                "target_id": preferred_id,
                "target_name": str(entry.get("name") or fallback_name),
                "target_url": str(entry.get("url") or fallback_url),
                "site": str(entry.get("site") or fallback_site),
            }
    return {
        "target_id": preferred_id,
        "target_name": fallback_name,
        "target_url": fallback_url,
        "site": fallback_site,
    }


def build_sample_discord_messages(
    kind: str = "stock",
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Build realistic [SAMPLE] Discord payloads using real collection URLs from config."""
    mode = (kind or "stock").strip().lower()
    if mode not in ("stock", "heartbeat", "error", "all"):
        raise ValueError(
            f"Unsupported sample alert kind: {kind!r} (expected 'stock', 'heartbeat', 'error', or 'all')"
        )

    run_at = "2026-12-23T16:45:00Z"
    hv_box = _lookup_sample_target(
        config,
        "mtg_booster_boxes",
        "Hobbiesville — MTG Booster Boxes",
        "https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes?sort_by=created-descending",
        "hobbiesville",
    )
    lg_poke = _lookup_sample_target(
        config,
        "pokemon_online",
        "Layton Gaming — Pokémon Online",
        "https://laytongaming.com/collections/pokemon-online?sort_by=created-descending",
        "laytongaming",
    )

    stock_payloads: List[Dict[str, Any]] = []
    ops_payloads: List[Dict[str, Any]] = []

    if mode in ("stock", "all"):
        sample_stock_diff = {
            "run_at": run_at,
            "alerts": {
                "restocks": [
                    {
                        **hv_box,
                        "handle": "sample-mtg-booster-box",
                        "title": "Magic: The Gathering Foundations Collector Booster Box",
                        "url": hv_box["target_url"],
                        "price": "$289.99",
                        "previous_price": "$269.99",
                        "variant_id": "41234567890123",
                        "available_variants": ["Booster Box", "Case of 6"],
                        "availability": "in_stock",
                    }
                ],
                "new_in_stock": [
                    {
                        **lg_poke,
                        "handle": "sample-pokemon-booster-box",
                        "title": "Pokemon TCG Prismatic Evolutions Booster Box",
                        "url": lg_poke["target_url"],
                        "price": "$149.99",
                        "compare_at_price": "$169.99",
                        "is_preorder": True,
                        "availability": "in_stock",
                    }
                ],
                "new_other": [],
            },
            "errors": [],
        }
        stock_payloads = build_stock_discord_messages(sample_stock_diff, sample=True)

    if mode in ("heartbeat", "all"):
        sample_targets_cfg = (config or {}).get("targets") or [
            {"id": "mtg_all", "name": "Hobbiesville — MTG (All)"},
            {"id": "mtg_booster_boxes", "name": "Hobbiesville — MTG Booster Boxes"},
            {"id": "mtg_collection_boxes", "name": "Hobbiesville — MTG Collection Boxes"},
            {"id": "magic_online", "name": "Layton Gaming — Magic Online"},
            {"id": "pokemon_online", "name": "Layton Gaming — Pokémon Online"},
        ]
        sample_targets: Dict[str, Any] = {}
        sample_counts = [
            (30, 12, 18),
            (30, 8, 22),
            (30, 15, 15),
            (24, 10, 14),
            (24, 6, 18),
        ]
        for idx, t_cfg in enumerate(sample_targets_cfg):
            if not isinstance(t_cfg, dict):
                continue
            tid = str(t_cfg.get("id") or f"target_{idx}")
            scanned, in_stock, sold_out = sample_counts[idx % len(sample_counts)]
            sample_targets[tid] = {
                "target_name": str(t_cfg.get("name") or tid),
                "ok": True,
                "initialized": False,
                "scraped_count": scanned,
                "counts": {"in_stock": in_stock, "out_of_stock": sold_out, "unknown": 0},
            }
        sample_hb_diff = {
            "run_at": run_at,
            "summary": {
                "total_targets": len(sample_targets),
                "succeeded": len(sample_targets),
                "errored": 0,
                "initialized": 0,
                "restock_count": 0,
                "new_in_stock_count": 0,
            },
            "targets": sample_targets,
            "errors": [],
        }
        ops_payloads.append(
            build_heartbeat_discord_payload(sample_hb_diff, duration_seconds=21.4, sample=True)
        )

    if mode in ("error", "all"):
        sample_err_diff = {
            "run_at": run_at,
            "summary": {
                "total_targets": 5,
                "succeeded": 4,
                "errored": 1,
            },
            "errors": [
                {
                    "target_id": lg_poke["target_id"],
                    "target_name": lg_poke["target_name"],
                    "target_url": lg_poke["target_url"],
                    "consecutive_errors": 1,
                    "error": "Timeout after 2 attempt(s)",
                }
            ],
        }
        err_payload = build_error_discord_payload(
            sample_err_diff,
            error_threshold=1,
            duration_seconds=48.2,
            sample=True,
        )
        if err_payload is not None:
            ops_payloads.append(err_payload)

    return {"stock": stock_payloads, "ops": ops_payloads}


def build_discord_payload(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
) -> Optional[Dict[str, Any]]:
    """Build a single Discord webhook payload (stock first, else error, else None)."""
    stock_payloads = build_stock_discord_messages(
        diff_result,
        error_threshold=error_threshold,
        error_repeat_interval=error_repeat_interval,
    )
    if stock_payloads:
        return stock_payloads[0]
    return build_error_discord_payload(
        diff_result,
        error_threshold=error_threshold,
        error_repeat_interval=error_repeat_interval,
    )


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


def send_discord_messages(
    webhook_url: str,
    payloads: List[Dict[str, Any]],
    send_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    timeout: int = 10,
    pause_seconds: float = 0.35,
) -> Dict[str, Any]:
    """Send one or more Discord webhook payloads sequentially with a brief inter-chunk pause."""
    if not payloads:
        return {"sent": False, "messages_sent": 0, "total_messages": 0, "statuses": []}

    active_send = (
        send_fn
        if send_fn is not None
        else lambda url, body: send_discord_webhook(url, body, timeout=timeout)
    )
    statuses: List[Any] = []
    errors: List[str] = []
    messages_sent = 0

    for idx, payload in enumerate(payloads):
        if idx > 0 and pause_seconds > 0:
            time.sleep(pause_seconds)
        try:
            res = active_send(webhook_url, payload)
        except Exception as exc:
            res = {"sent": False, "error": str(exc)}
        statuses.append(res.get("status"))
        if res.get("sent"):
            messages_sent += 1
        else:
            errors.append(str(res.get("error") or f"HTTP {res.get('status')}"))

    outcome: Dict[str, Any] = {
        "sent": messages_sent == len(payloads),
        "messages_sent": messages_sent,
        "total_messages": len(payloads),
        "statuses": statuses,
    }
    if errors:
        outcome["error"] = "; ".join(errors)
    return outcome
