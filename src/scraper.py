"""Headless Playwright scraper for TCG stock targets."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

MACOS_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)

MACOS_CHROME_PATH = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

CHROMIUM_LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    # Required for Chromium inside the AWS Lambda sandbox.
    "--single-process",
    "--no-zygote",
]

DEFAULT_VIEWPORT = {"width": 1440, "height": 900}
DEFAULT_TIMEOUT_MS = 30_000


_DIAG_JS = """
(cfg) => {
  const cardSelector =
    cfg.seo_link_selector || cfg.wait_selector || cfg.item_selector || "a[href*='/products/']";
  const ignoreSelectors = Array.isArray(cfg.ignore_selectors)
    ? cfg.ignore_selectors
    : [];

  const isIgnored = (el) => ignoreSelectors.some((sel) => el.closest(sel));
  const all = Array.from(document.querySelectorAll(cardSelector));
  const visible = all.filter((el) => {
    if (isIgnored(el)) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 50 && rect.height > 50 && rect.left >= 0;
  });
  const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";
  return {
    selector_total: all.length,
    selector_visible: visible.length,
    body_snippet: bodyText.replace(/\\s+/g, " ").trim().slice(0, 240),
  };
}
"""


_HOBBIESVILLE_JS = """
async (cfg) => {
  const limit = Number(cfg.limit || 30);
  const seoSelector =
    cfg.seo_link_selector ||
    ".shopify-collection-seo-results__list a.shopify-collection-seo-results__link";
  const pathMatch = window.location.pathname.match(/\\/collections\\/([^/?#]+)/i);
  if (!pathMatch) {
    throw new Error("Could not parse collection handle from " + window.location.pathname);
  }
  const collectionHandle = pathMatch[1];

  const parseSeoItems = (doc) =>
    Array.from(doc.querySelectorAll(seoSelector))
      .map((a) => {
        const href = (a.getAttribute("href") || "").trim();
        const m = href.match(/\\/products\\/([^/?#]+)/i);
        return {
          handle: m ? decodeURIComponent(m[1]).toLowerCase() : "",
          url: href,
          title: (a.textContent || "").replace(/\\s+/g, " ").trim(),
        };
      })
      .filter((x) => x.handle);

  const ordered = [];
  const seen = new Set();
  const maxPages = Math.max(1, Math.ceil(limit / 16));
  const currentSort = new URLSearchParams(window.location.search).get("sort_by");

  for (let pageNum = 1; pageNum <= maxPages && ordered.length < limit; pageNum++) {
    let doc;
    if (pageNum === 1 && currentSort === "created-descending") {
      doc = document;
    } else {
      const sortUrl = `/collections/${collectionHandle}?sort_by=created-descending&page=${pageNum}`;
      const resp = await fetch(sortUrl, { credentials: "same-origin" });
      if (!resp.ok) {
        throw new Error(`Shopify collection HTML ${sortUrl} returned HTTP ${resp.status}`);
      }
      const html = await resp.text();
      doc = new DOMParser().parseFromString(html, "text/html");
    }

    const items = parseSeoItems(doc);
    if (items.length === 0) break;
    for (const item of items) {
      if (!seen.has(item.handle)) {
        seen.add(item.handle);
        ordered.push(item);
        if (ordered.length >= limit) break;
      }
    }
    if (items.length < 16) break;
  }

  const pjResp = await fetch(`/collections/${collectionHandle}/products.json?limit=250&page=1`, {
    credentials: "same-origin",
  });
  if (!pjResp.ok) {
    throw new Error(`Shopify products.json returned HTTP ${pjResp.status}`);
  }
  const pjData = await pjResp.json();
  const products = Array.isArray(pjData.products) ? pjData.products : [];
  const byHandle = new Map(
    products.map((p) => [String(p.handle || "").toLowerCase(), p])
  );

  if (ordered.length === 0 && products.length > 0) {
    const sorted = [...products].sort(
      (a, b) => new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
    );
    for (const p of sorted.slice(0, limit)) {
      const h = String(p.handle || "").toLowerCase();
      if (h && !seen.has(h)) {
        seen.add(h);
        ordered.push({
          handle: h,
          url: `/collections/${collectionHandle}/products/${p.handle}`,
          title: String(p.title || "").trim(),
        });
      }
    }
  }

  const formatMoney = (rawPrice, inCents = false) => {
    if (rawPrice === null || rawPrice === undefined || rawPrice === "") return "";
    const num = Number(rawPrice);
    if (!Number.isFinite(num)) return String(rawPrice);
    const dollars = inCents ? num / 100 : num;
    return `CA$${dollars.toFixed(2)}`;
  };

  const results = [];
  for (const entry of ordered) {
    let p = byHandle.get(entry.handle);
    let fromJsEndpoint = false;
    if (!p) {
      const jsResp = await fetch(`/products/${encodeURIComponent(entry.handle)}.js`, {
        credentials: "same-origin",
      });
      if (jsResp.ok) {
        p = await jsResp.json();
        fromJsEndpoint = true;
      }
    }
    if (!p) continue;

    const variants = Array.isArray(p.variants) ? p.variants : [];
    const isAvailable =
      fromJsEndpoint && typeof p.available === "boolean"
        ? p.available
        : variants.some((v) => v && v.available === true);

    const chosenVariant = variants.find((v) => v && v.available === true) || variants[0] || null;
    const rawPrice = chosenVariant ? chosenVariant.price : p.price;
    const price = formatMoney(rawPrice, fromJsEndpoint);

    results.push({
      title: String(p.title || entry.title || entry.handle).replace(/\\s+/g, " ").trim(),
      url: entry.url || `/collections/${collectionHandle}/products/${entry.handle}`,
      price,
      availability: isAvailable ? "In Stock" : "Sold Out",
    });
  }
  return results;
}
"""

_LAYTONGAMING_JS = """
(cfg) => {
  const itemSelector =
    cfg.item_selector || "#Collection ul.grid--view-items > li.grid__item--collection-template";
  const linkSelector = cfg.link_selector || "a.grid-view-item__link";
  const titleSelector = cfg.title_selector || ".grid-view-item__title";
  const priceSelector = cfg.price_selector || "dl.price";

  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  return Array.from(document.querySelectorAll(itemSelector)).map((item) => {
    const link = item.querySelector(linkSelector);
    const url = link ? (link.getAttribute("href") || link.href || "").trim() : "";

    const titleEl = item.querySelector(titleSelector) || link;
    const title = titleEl ? (titleEl.textContent || "").replace(/\\s+/g, " ").trim() : "";

    const priceEl = item.querySelector(priceSelector);
    let price = "";
    if (priceEl) {
      const isOnSale = priceEl.classList.contains("price--on-sale");
      const priceValueEl = isOnSale
        ? (priceEl.querySelector(".price__sale .price-item--sale")
            || priceEl.querySelector(".price-item--sale")
            || priceEl.querySelector(".price__regular .price-item--regular"))
        : (priceEl.querySelector(".price__regular .price-item--regular")
            || priceEl.querySelector(".price-item--regular")
            || priceEl.querySelector(".price__sale .price-item--sale"));
      const rawPriceText = priceValueEl ? priceValueEl.textContent : priceEl.textContent;
      price = (rawPriceText || "").replace(/\\s+/g, " ").trim();
    }

    const soldOutBadge = item.querySelector(".price__badge--sold-out");
    const isSoldOut =
      (priceEl && priceEl.classList.contains("price--sold-out")) ||
      isVisible(soldOutBadge);

    return {
      title,
      url,
      price,
      availability: isSoldOut ? "Sold Out" : "In Stock",
    };
  }).filter((row) => row.url);
}
"""


def extract_hobbiesville(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract newest Hobbiesville items via first-party Shopify HTML + products.json."""
    items = page.evaluate(_HOBBIESVILLE_JS, site_cfg)
    return list(items) if isinstance(items, list) else []


def extract_laytongaming(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Wait for Layton Gaming Shopify collection grid items and extract rows."""
    item_selector = str(
        site_cfg.get("item_selector")
        or "#Collection ul.grid--view-items > li.grid__item--collection-template"
    )
    page.wait_for_selector(item_selector, timeout=DEFAULT_TIMEOUT_MS)
    items = page.evaluate(_LAYTONGAMING_JS, site_cfg)
    return list(items) if isinstance(items, list) else []


SITE_EXTRACTORS: Dict[str, Callable[[Any, Dict[str, Any]], List[Dict[str, Any]]]] = {
    "hobbiesville": extract_hobbiesville,
    "laytongaming": extract_laytongaming,
}


def _default_user_agent(platform: Optional[str] = None) -> str:
    plat = platform if platform is not None else sys.platform
    return MACOS_USER_AGENT if plat == "darwin" else DEFAULT_USER_AGENT


def _chromium_launch_args(
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[str]:
    plat = platform if platform is not None else sys.platform
    environ = env if env is not None else os.environ

    if plat == "darwin":
        return ["--disable-gpu"]

    args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
    ]
    in_lambda = bool(environ.get("AWS_LAMBDA_FUNCTION_NAME") or environ.get("AWS_EXECUTION_ENV"))
    single_process = str(environ.get("CHROMIUM_SINGLE_PROCESS", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if in_lambda or single_process:
        args.extend(["--single-process", "--no-zygote"])
    return args


def _launch_chromium(
    chromium: Any,
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    mac_chrome_path: Path = MACOS_CHROME_PATH,
) -> Any:
    plat = platform if platform is not None else sys.platform
    environ = env if env is not None else os.environ
    headless = str(environ.get("HEADLESS", "true")).strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    args = _chromium_launch_args(platform=plat, env=environ)
    executable_path = str(environ.get("CHROME_EXECUTABLE_PATH", "")).strip()
    if executable_path:
        return chromium.launch(headless=headless, args=args, executable_path=executable_path)

    try:
        return chromium.launch(headless=headless, args=args)
    except Exception as exc:
        if plat == "darwin" and "Executable doesn't exist" in str(exc) and mac_chrome_path.exists():
            return chromium.launch(
                headless=headless,
                args=args,
                executable_path=str(mac_chrome_path),
            )
        raise


@contextmanager
def _default_browser_launcher() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright.chromium)
        try:
            yield browser
        finally:
            browser.close()


def _collect_page_diagnostics(
    page: Any,
    site_cfg: Dict[str, Any],
    http_status: Optional[int],
    http_errors: List[Dict[str, Any]],
    failed_requests: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Safely collect diagnostic info from a Playwright page on failure."""
    diag: Dict[str, Any] = {
        "http_status": http_status,
        "final_url": None,
        "title": None,
        "selector_total": None,
        "selector_visible": None,
        "body_snippet": None,
        "http_errors": http_errors[:8],
        "failed_requests": failed_requests[:8],
    }
    try:
        diag["final_url"] = getattr(page, "url", None)
    except Exception:
        pass
    try:
        diag["title"] = page.title()
    except Exception:
        pass
    try:
        dom_info = page.evaluate(_DIAG_JS, site_cfg)
        if isinstance(dom_info, dict):
            diag["selector_total"] = dom_info.get("selector_total")
            diag["selector_visible"] = dom_info.get("selector_visible")
            diag["body_snippet"] = dom_info.get("body_snippet")
    except Exception:
        pass
    return diag


def _scrape_single_target(
    context: Any,
    target_cfg: Dict[str, Any],
    site_cfg: Dict[str, Any],
    extractor: Callable[[Any, Dict[str, Any]], List[Dict[str, Any]]],
    max_retries: int,
    retry_wait_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    target_id: str = "",
) -> Dict[str, Any]:
    url = str(target_cfg.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "Missing target URL"}

    label = target_id or str(target_cfg.get("id") or "unknown")
    last_error = "Unknown scrape error"
    attempts = max(0, int(max_retries)) + 1

    for attempt in range(attempts):
        page = None
        http_status: Optional[int] = None
        http_errors: List[Dict[str, Any]] = []
        failed_requests: List[Dict[str, Any]] = []
        try:
            page = context.new_page()
            if hasattr(page, "on"):
                def _on_response(resp: Any, _errs: List[Dict[str, Any]] = http_errors) -> None:
                    try:
                        status = getattr(resp, "status", 0)
                        if status >= 400 and len(_errs) < 8:
                            _errs.append({"status": status, "url": str(getattr(resp, "url", ""))[:180]})
                    except Exception:
                        pass

                def _on_request_failed(req: Any, _fails: List[Dict[str, Any]] = failed_requests) -> None:
                    try:
                        if len(_fails) < 8:
                            failure = getattr(req, "failure", None)
                            _fails.append(
                                {
                                    "url": str(getattr(req, "url", ""))[:180],
                                    "failure": str(failure)[:120] if failure is not None else "",
                                }
                            )
                    except Exception:
                        pass

                page.on("response", _on_response)
                page.on("requestfailed", _on_request_failed)

            resp = page.goto(url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            http_status = getattr(resp, "status", None) if resp is not None else None
            items = extractor(page, site_cfg)
            if not items:
                last_error = "Scrape returned 0 items"
                diag = _collect_page_diagnostics(page, site_cfg, http_status, http_errors, failed_requests)
                diag["error"] = last_error
                print(
                    f"[scrape-diag] {label} attempt={attempt + 1}/{attempts}: "
                    f"{json.dumps(diag, ensure_ascii=False)}"
                )
            else:
                return {"ok": True, "items": items}
        except Exception as exc:
            last_error = str(exc)
            if page is not None:
                diag = _collect_page_diagnostics(page, site_cfg, http_status, http_errors, failed_requests)
                diag["error"] = last_error[:240]
                print(
                    f"[scrape-diag] {label} attempt={attempt + 1}/{attempts}: "
                    f"{json.dumps(diag, ensure_ascii=False)}"
                )
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

        if attempt < attempts - 1 and retry_wait_seconds > 0:
            sleep_fn(retry_wait_seconds)

    return {"ok": False, "error": f"{last_error} (after {attempts} attempt(s))"}


def scrape_all_targets(
    config: Dict[str, Any],
    browser_launcher: Optional[Callable[[], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    extractors: Optional[Dict[str, Callable[[Any, Dict[str, Any]], List[Dict[str, Any]]]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Scrape every configured target with retries and per-target error isolation."""
    sites_cfg: Dict[str, Any] = config.get("sites") or {}
    targets: List[Dict[str, Any]] = config.get("targets") or []
    max_retries = int(config.get("max_retries", 1))
    retry_wait_seconds = float(config.get("retry_wait_seconds", 10))
    extractor_map = extractors if extractors is not None else SITE_EXTRACTORS
    launcher = browser_launcher if browser_launcher is not None else _default_browser_launcher

    results: Dict[str, Dict[str, Any]] = {}

    for target_cfg in targets:
        target_id = str(target_cfg.get("id") or "").strip()
        if not target_id:
            continue
        site_id = str(target_cfg.get("site") or "").strip()
        extractor = extractor_map.get(site_id)
        if extractor is None:
            results[target_id] = {
                "ok": False,
                "error": f"Unknown site extractor: {site_id!r}",
            }
            continue
        site_cfg = sites_cfg.get(site_id) or {}

        # Fresh browser per target so a Chromium crash on one site can never
        # take down the remaining targets.
        started = time.monotonic()
        try:
            with launcher() as browser:
                context = browser.new_context(
                    user_agent=_default_user_agent(),
                    viewport=DEFAULT_VIEWPORT,
                )
                try:
                    result = _scrape_single_target(
                        context=context,
                        target_cfg=target_cfg,
                        site_cfg=site_cfg,
                        extractor=extractor,
                        max_retries=max_retries,
                        retry_wait_seconds=retry_wait_seconds,
                        sleep_fn=sleep_fn,
                        target_id=target_id,
                    )
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        except Exception as exc:
            result = {"ok": False, "error": f"Browser failure: {exc}"}

        results[target_id] = result
        elapsed = time.monotonic() - started
        if result.get("ok"):
            items = result.get("items") or []
            first_title = str(items[0].get("title") or "") if items else ""
            print(f"[scrape] {target_id}: ok, {len(items)} items in {elapsed:.1f}s (sample: {first_title!r})")
        else:
            print(f"[scrape] {target_id}: FAILED in {elapsed:.1f}s: {str(result.get('error'))[:300]}")

    return {"targets": results}
