"""Headless Playwright scraper for TCG stock targets."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import http.cookiejar
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple
import urllib.error
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import urllib.request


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
DEFAULT_LOCALE = "en-US"
DEFAULT_TIMEOUT_MS = 30_000
DEFAULT_FETCH_TIMEOUT_MS = 20_000
DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 60
DEFAULT_TEARDOWN_TIMEOUT_SECONDS = 5
SHOPIFY_HTTP_SITES = frozenset({"hobbiesville", "laytongaming"})
_PREORDER_RE = re.compile(r"pre[-\s]?order", re.IGNORECASE)
_COLLECTION_HANDLE_RE = re.compile(r"/collections/([^/?#]+)", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def _apply_url_currency(url: str, currency: Optional[str]) -> str:
    """Return url with the currency query parameter set, or unchanged if empty."""
    code = str(currency or "").strip().upper()
    if not code:
        return url
    parts = urlsplit(url)
    params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() != "currency"
    ]
    params.append(("currency", code))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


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
  const maxPages = Math.max(1, Number(cfg.max_pages || 40));
  const limit = Number(cfg.limit || 0);
  const currencyPrefix = String(cfg.currency_prefix || "$");
  const rawCurrency = cfg.currency === undefined || cfg.currency === null ? "USD" : cfg.currency;
  const targetCurrency = String(rawCurrency).trim().toUpperCase();
  const currencyQuery = targetCurrency ? `&currency=${encodeURIComponent(targetCurrency)}` : "";
  const pathMatch = window.location.pathname.match(/\\/collections\\/([^/?#]+)/i);
  if (!pathMatch) {
    throw new Error("Could not parse collection handle from " + window.location.pathname);
  }
  const collectionHandle = pathMatch[1];

  const fetchTimeoutMs = Math.max(1000, Number(cfg.fetch_timeout_ms || 20000));
  const fetchWithTimeout = async (url, timeoutMs = fetchTimeoutMs) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { credentials: "same-origin", signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
  };

  if (targetCurrency) {
    let activeCurrency = String(
      (window.Shopify && window.Shopify.currency && window.Shopify.currency.active) || ""
    ).trim().toUpperCase();
    if (!activeCurrency || activeCurrency !== targetCurrency) {
      const cartResp = await fetchWithTimeout(`/cart.js?currency=${encodeURIComponent(targetCurrency)}`);
      if (cartResp.ok) {
        const cartData = await cartResp.json();
        activeCurrency = String((cartData && cartData.currency) || "").trim().toUpperCase();
      }
    }
    if (activeCurrency && activeCurrency !== targetCurrency) {
      throw new Error(`Expected currency ${targetCurrency}, got ${activeCurrency}`);
    }
  }

  const seen = new Set();
  const products = [];
  for (let pageNum = 1; pageNum <= maxPages; pageNum++) {
    const url = `/collections/${collectionHandle}/products.json?limit=250&page=${pageNum}${currencyQuery}`;
    const resp = await fetchWithTimeout(url);
    if (!resp.ok) {
      throw new Error(`Shopify products.json ${url} returned HTTP ${resp.status}`);
    }
    const pjData = await resp.json();
    const batch = Array.isArray(pjData.products) ? pjData.products : [];
    if (batch.length === 0) break;
    for (const p of batch) {
      const handle = String((p && p.handle) || "").trim().toLowerCase();
      if (!handle || seen.has(handle)) continue;
      seen.add(handle);
      products.push(p);
    }
    if (batch.length < 250) break;
  }

  products.sort(
    (a, b) => new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
  );
  const selected = limit > 0 ? products.slice(0, limit) : products;

  const normalizeImageUrl = (raw) => {
    if (!raw) return "";
    let url = "";
    if (typeof raw === "string") {
      url = raw.trim();
    } else if (typeof raw === "object" && typeof raw.src === "string") {
      url = raw.src.trim();
    }
    if (!url || url.toLowerCase().startsWith("data:")) return "";
    if (url.startsWith("//")) return "https:" + url;
    if (url.startsWith("/")) return window.location.origin + url;
    return url;
  };

  const hasPreorderText = (value) => {
    if (!value) return false;
    const text = Array.isArray(value) ? value.join(" ") : String(value);
    return /pre[-\\s]?order/i.test(text);
  };

  const formatMoney = (rawPrice) => {
    if (rawPrice === null || rawPrice === undefined || rawPrice === "") return "";
    const num = Number(rawPrice);
    if (!Number.isFinite(num)) return "";
    return `${currencyPrefix}${num.toFixed(2)}`;
  };

  const formatVariantPrice = (variants) => {
    const availableVariants = variants.filter((v) => v && v.available === true);
    const pool = availableVariants.length > 0 ? availableVariants : variants;
    const nums = pool
      .map((v) => {
        if (!v || v.price === null || v.price === undefined || v.price === "") return NaN;
        return Number(v.price);
      })
      .filter((n) => Number.isFinite(n));
    if (nums.length === 0) return "";
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const formatted = `${currencyPrefix}${min.toFixed(2)}`;
    return max > min ? `from ${formatted}` : formatted;
  };

  const pickChosenVariant = (variants, availableVariants) => {
    const pool = availableVariants.length > 0 ? availableVariants : variants;
    if (pool.length === 0) return null;
    let best = pool[0];
    let bestPrice = best && best.price !== null && best.price !== undefined && best.price !== "" ? Number(best.price) : Infinity;
    for (const v of pool.slice(1)) {
      const vp = v && v.price !== null && v.price !== undefined && v.price !== "" ? Number(v.price) : Infinity;
      if (Number.isFinite(vp) && vp < bestPrice) {
        best = v;
        bestPrice = vp;
      }
    }
    return best;
  };

  return selected.map((p) => {
    const variants = Array.isArray(p.variants) ? p.variants : [];
    const availableVariantsList = variants.filter((v) => v && v.available === true);
    const isAvailable = availableVariantsList.length > 0;
    const chosenVariant = pickChosenVariant(variants, availableVariantsList);

    const rawPrice = chosenVariant ? chosenVariant.price : p.price;
    const rawCompare = chosenVariant ? chosenVariant.compare_at_price : p.compare_at_price;
    const priceNum = rawPrice === null || rawPrice === undefined || rawPrice === "" ? NaN : Number(rawPrice);
    const compareNum = rawCompare === null || rawCompare === undefined || rawCompare === "" ? NaN : Number(rawCompare);
    const compareAtPrice =
      Number.isFinite(compareNum) && Number.isFinite(priceNum) && compareNum > priceNum
        ? formatMoney(compareNum)
        : "";

    const imageUrl =
      normalizeImageUrl(p.featured_image) ||
      normalizeImageUrl(Array.isArray(p.images) ? p.images[0] : "") ||
      normalizeImageUrl(chosenVariant && chosenVariant.featured_image);

    const variantId =
      isAvailable && chosenVariant && chosenVariant.id ? String(chosenVariant.id) : "";

    const variantTitles = [];
    const seenVariantTitles = new Set();
    for (const v of availableVariantsList) {
      const vt = String((v && v.title) || "").replace(/\\s+/g, " ").trim();
      if (!vt || vt.toLowerCase() === "default title") continue;
      const key = vt.toLowerCase();
      if (!seenVariantTitles.has(key)) {
        seenVariantTitles.add(key);
        variantTitles.push(vt);
        if (variantTitles.length >= 5) break;
      }
    }

    const title = String(p.title || p.handle || "").replace(/\\s+/g, " ").trim();
    const productType = String(p.product_type || "").replace(/\\s+/g, " ").trim();
    const rawTags = Array.isArray(p.tags)
      ? p.tags
      : typeof p.tags === "string"
        ? p.tags.split(",")
        : [];
    const tags = rawTags.map((t) => String(t || "").trim()).filter(Boolean);
    const isPreorder =
      hasPreorderText(title) || hasPreorderText(productType) || hasPreorderText(tags);

    return {
      title,
      url: `/collections/${collectionHandle}/products/${p.handle}`,
      price: formatVariantPrice(variants),
      compare_at_price: compareAtPrice,
      image_url: imageUrl,
      variant_id: variantId,
      available_variants: variantTitles,
      product_type: productType,
      tags,
      is_preorder: isPreorder,
      availability: isAvailable ? "In Stock" : "Sold Out",
    };
  });
}
"""

_LAYTONGAMING_JS = """
async (cfg) => {
  const maxPages = Math.max(1, Number(cfg.max_pages || 40));
  const limit = Number(cfg.limit || 0);
  const currencyPrefix = String(cfg.currency_prefix || "$");
  const rawCurrency = cfg.currency === undefined || cfg.currency === null ? "USD" : cfg.currency;
  const targetCurrency = String(rawCurrency).trim().toUpperCase();
  const currencyQuery = targetCurrency ? `&currency=${encodeURIComponent(targetCurrency)}` : "";
  const pageCurrency = String(
    (window.Shopify && window.Shopify.currency && window.Shopify.currency.active) || ""
  ).trim().toUpperCase();
  const pathMatch = (window.location.pathname || "").match(/\\/collections\\/([^/?#]+)/i);

  const normalizeImageUrl = (raw) => {
    if (!raw) return "";
    let url = "";
    if (typeof raw === "string") {
      url = raw.trim();
    } else if (typeof raw === "object" && typeof raw.src === "string") {
      url = raw.src.trim();
    }
    if (!url || url.toLowerCase().startsWith("data:")) return "";
    if (url.startsWith("//")) return "https:" + url;
    if (url.startsWith("/")) return window.location.origin + url;
    return url;
  };

  const hasPreorderText = (value) => {
    if (!value) return false;
    const text = Array.isArray(value) ? value.join(" ") : String(value);
    return /pre[-\\s]?order/i.test(text);
  };

  const formatMoney = (rawPrice) => {
    if (rawPrice === null || rawPrice === undefined || rawPrice === "") return "";
    const num = Number(rawPrice);
    if (!Number.isFinite(num)) return "";
    return `${currencyPrefix}${num.toFixed(2)}`;
  };

  const formatVariantPrice = (variants) => {
    const availableVariants = variants.filter((v) => v && v.available === true);
    const pool = availableVariants.length > 0 ? availableVariants : variants;
    const nums = pool
      .map((v) => {
        if (!v || v.price === null || v.price === undefined || v.price === "") return NaN;
        return Number(v.price);
      })
      .filter((n) => Number.isFinite(n));
    if (nums.length === 0) return "";
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const formatted = `${currencyPrefix}${min.toFixed(2)}`;
    return max > min ? `from ${formatted}` : formatted;
  };

  const pickChosenVariant = (variants, availableVariants) => {
    const pool = availableVariants.length > 0 ? availableVariants : variants;
    if (pool.length === 0) return null;
    let best = pool[0];
    let bestPrice = best && best.price !== null && best.price !== undefined && best.price !== "" ? Number(best.price) : Infinity;
    for (const v of pool.slice(1)) {
      const vp = v && v.price !== null && v.price !== undefined && v.price !== "" ? Number(v.price) : Infinity;
      if (Number.isFinite(vp) && vp < bestPrice) {
        best = v;
        bestPrice = vp;
      }
    }
    return best;
  };

  if (!cfg._dom_only && pathMatch && typeof fetch === "function") {
    const fetchTimeoutMs = Math.max(1000, Number(cfg.fetch_timeout_ms || 20000));
    const fetchWithTimeout = async (url, timeoutMs = fetchTimeoutMs) => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        return await fetch(url, { credentials: "same-origin", signal: controller.signal });
      } finally {
        clearTimeout(timer);
      }
    };

    const collectionHandle = pathMatch[1];
    const seen = new Set();
    const products = [];
    let page1Available = false;

    for (let pageNum = 1; pageNum <= maxPages; pageNum++) {
      const url = `/collections/${collectionHandle}/products.json?limit=250&page=${pageNum}${currencyQuery}`;
      let resp;
      try {
        resp = await fetchWithTimeout(url);
      } catch (err) {
        if (pageNum > 1) {
          throw err;
        }
        break;
      }
      if (!resp || !resp.ok) {
        if (pageNum > 1) {
          throw new Error(`Shopify products.json ${url} returned HTTP ${resp ? resp.status : "error"}`);
        }
        break;
      }
      const pjData = await resp.json();
      const batch = Array.isArray(pjData.products) ? pjData.products : [];
      if (pageNum === 1 && batch.length > 0) {
        page1Available = true;
      }
      if (batch.length === 0) break;
      for (const p of batch) {
        const handle = String((p && p.handle) || "").trim().toLowerCase();
        if (!handle || seen.has(handle)) continue;
        seen.add(handle);
        products.push(p);
      }
      if (batch.length < 250) break;
    }

    if (page1Available && products.length > 0) {
      if (targetCurrency) {
        let activeCurrency = pageCurrency;
        if (!activeCurrency || activeCurrency !== targetCurrency) {
          const cartResp = await fetchWithTimeout(
            `/cart.js?currency=${encodeURIComponent(targetCurrency)}`
          );
          if (cartResp.ok) {
            const cartData = await cartResp.json();
            activeCurrency = String((cartData && cartData.currency) || "").trim().toUpperCase();
          }
        }
        if (activeCurrency && activeCurrency !== targetCurrency) {
          throw new Error(`Expected currency ${targetCurrency}, got ${activeCurrency}`);
        }
      }
      products.sort(
        (a, b) => new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
      );
      const selected = limit > 0 ? products.slice(0, limit) : products;
      return selected.map((p) => {
        const variants = Array.isArray(p.variants) ? p.variants : [];
        const availableVariantsList = variants.filter((v) => v && v.available === true);
        const isAvailable = availableVariantsList.length > 0;
        const chosenVariant = pickChosenVariant(variants, availableVariantsList);

        const rawPrice = chosenVariant ? chosenVariant.price : p.price;
        const rawCompare = chosenVariant ? chosenVariant.compare_at_price : p.compare_at_price;
        const priceNum = rawPrice === null || rawPrice === undefined || rawPrice === "" ? NaN : Number(rawPrice);
        const compareNum = rawCompare === null || rawCompare === undefined || rawCompare === "" ? NaN : Number(rawCompare);
        const compareAtPrice =
          Number.isFinite(compareNum) && Number.isFinite(priceNum) && compareNum > priceNum
            ? formatMoney(compareNum)
            : "";

        const imageUrl =
          normalizeImageUrl(p.featured_image) ||
          normalizeImageUrl(Array.isArray(p.images) ? p.images[0] : "") ||
          normalizeImageUrl(chosenVariant && chosenVariant.featured_image);

        const variantId =
          isAvailable && chosenVariant && chosenVariant.id ? String(chosenVariant.id) : "";

        const variantTitles = [];
        const seenVariantTitles = new Set();
        for (const v of availableVariantsList) {
          const vt = String((v && v.title) || "").replace(/\\s+/g, " ").trim();
          if (!vt || vt.toLowerCase() === "default title") continue;
          const key = vt.toLowerCase();
          if (!seenVariantTitles.has(key)) {
            seenVariantTitles.add(key);
            variantTitles.push(vt);
            if (variantTitles.length >= 5) break;
          }
        }

        const title = String(p.title || p.handle || "").replace(/\\s+/g, " ").trim();
        const productType = String(p.product_type || "").replace(/\\s+/g, " ").trim();
        const rawTags = Array.isArray(p.tags)
          ? p.tags
          : typeof p.tags === "string"
            ? p.tags.split(",")
            : [];
        const tags = rawTags.map((t) => String(t || "").trim()).filter(Boolean);
        const isPreorder =
          hasPreorderText(title) || hasPreorderText(productType) || hasPreorderText(tags);

        return {
          title,
          url: `/collections/${collectionHandle}/products/${p.handle}`,
          price: formatVariantPrice(variants),
          compare_at_price: compareAtPrice,
          image_url: imageUrl,
          variant_id: variantId,
          available_variants: variantTitles,
          product_type: productType,
          tags,
          is_preorder: isPreorder,
          availability: isAvailable ? "In Stock" : "Sold Out",
        };
      });
    }
  }

  if (cfg._json_only) {
    return null;
  }

  if (targetCurrency && pageCurrency && pageCurrency !== targetCurrency) {
    throw new Error(`Expected currency ${targetCurrency}, got ${pageCurrency}`);
  }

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

  const cleanText = (el) => (el ? (el.textContent || "").replace(/\\s+/g, " ").trim() : "");
  const moneyMatch = (text) => {
    const m = String(text || "").match(/(?:CA|US)?\\$\\s?\\d[\\d,]*(?:\\.\\d{2})?/i);
    return m ? m[0].replace(/\\s+/g, "") : "";
  };

  return Array.from(document.querySelectorAll(itemSelector)).map((item) => {
    const link = item.querySelector(linkSelector);
    const url = link ? (link.getAttribute("href") || link.href || "").trim() : "";

    const titleEl = item.querySelector(titleSelector) || link;
    const title = cleanText(titleEl);

    const priceEl = item.querySelector(priceSelector);
    let price = "";
    let compareAtPrice = "";
    if (priceEl) {
      const isOnSale = priceEl.classList.contains("price--on-sale");
      const priceValueEl = isOnSale
        ? (priceEl.querySelector(".price__sale .price-item--sale")
            || priceEl.querySelector(".price-item--sale")
            || priceEl.querySelector(".price__regular .price-item--regular"))
        : (priceEl.querySelector(".price__regular .price-item--regular")
            || priceEl.querySelector(".price-item--regular")
            || priceEl.querySelector(".price__sale .price-item--sale"));
      const rawPriceText = cleanText(priceValueEl || priceEl);
      price = moneyMatch(rawPriceText) || rawPriceText;

      if (isOnSale) {
        const regEl =
          priceEl.querySelector(".price__sale .price-item--regular") ||
          priceEl.querySelector(".price-item--regular");
        const regText = cleanText(regEl);
        const cleanReg = moneyMatch(regText) || regText;
        if (cleanReg && cleanReg !== price) {
          compareAtPrice = cleanReg;
        }
      }
    }

    const imgEl = item.querySelector("img");
    let rawImg = "";
    if (imgEl) {
      const dataSrc = (imgEl.getAttribute("data-src") || "").trim();
      if (dataSrc) {
        rawImg = dataSrc.replace(/\\{width\\}/gi, "480");
      } else {
        rawImg = (imgEl.currentSrc || imgEl.getAttribute("src") || "").trim();
      }
    }
    const imageUrl = normalizeImageUrl(rawImg);

    let variantId = "";
    const variantAttr =
      (item.getAttribute("data-variant-id") || (link && link.getAttribute("data-variant-id")) || "").trim();
    if (/^\\d+$/.test(variantAttr)) {
      variantId = variantAttr;
    } else if (url) {
      const vm = url.match(/[?&]variant=(\\d+)/i);
      if (vm) variantId = vm[1];
    }

    const isPreorder = hasPreorderText(title);

    const soldOutBadge = item.querySelector(".price__badge--sold-out");
    const isSoldOut =
      (priceEl && priceEl.classList.contains("price--sold-out")) ||
      isVisible(soldOutBadge);

    return {
      title,
      url,
      price,
      compare_at_price: compareAtPrice,
      image_url: imageUrl,
      variant_id: variantId,
      is_preorder: isPreorder,
      availability: isSoldOut ? "Sold Out" : "In Stock",
    };
  }).filter((row) => row.url);
}
"""


def extract_hobbiesville(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract the full Hobbiesville collection via paginated Shopify products.json."""
    items = page.evaluate(_HOBBIESVILLE_JS, site_cfg)
    return list(items) if isinstance(items, list) else []


def extract_laytongaming(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract Layton Gaming via products.json first, falling back to DOM grid selector only if needed."""
    json_cfg = {**site_cfg, "_json_only": True}
    items = page.evaluate(_LAYTONGAMING_JS, json_cfg)
    if isinstance(items, list) and items:
        return list(items)

    item_selector = str(
        site_cfg.get("item_selector")
        or "#Collection ul.grid--view-items > li.grid__item--collection-template"
    )
    page.wait_for_selector(item_selector, timeout=DEFAULT_TIMEOUT_MS)
    dom_cfg = {**site_cfg, "_dom_only": True}
    fallback_items = page.evaluate(_LAYTONGAMING_JS, dom_cfg)
    return list(fallback_items) if isinstance(fallback_items, list) else []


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
        return chromium.launch(
            headless=headless,
            args=args,
            executable_path=executable_path,
            timeout=DEFAULT_TIMEOUT_MS,
        )

    try:
        return chromium.launch(headless=headless, args=args, timeout=DEFAULT_TIMEOUT_MS)
    except Exception as exc:
        if plat == "darwin" and "Executable doesn't exist" in str(exc) and mac_chrome_path.exists():
            return chromium.launch(
                headless=headless,
                args=args,
                executable_path=str(mac_chrome_path),
                timeout=DEFAULT_TIMEOUT_MS,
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


class _TeardownTimeout(Exception):
    """Raised via SIGALRM when browser teardown stalls after result persistence."""


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomically write JSON via temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class _StageTracker:
    """Tracks per-stage progress and persists it for parent watchdog diagnostics."""

    def __init__(self, stage_file: Optional[str] = None) -> None:
        self.stage_path = Path(stage_file) if stage_file else None
        self.started = time.monotonic()
        self.current_stage = "init"
        self.history: List[Dict[str, Any]] = []

    def mark(self, stage: str) -> None:
        self.current_stage = stage
        elapsed_s = round(time.monotonic() - self.started, 2)
        self.history.append({"stage": stage, "elapsed_s": elapsed_s})
        if self.stage_path is None:
            return
        try:
            _atomic_write_json(
                self.stage_path,
                {
                    "stage": stage,
                    "elapsed_s": elapsed_s,
                    "history": self.history,
                },
            )
        except OSError:
            pass


def _read_stage_info(stage_path: str) -> Dict[str, Any]:
    """Safely read stage metadata written by a worker subprocess."""
    try:
        if stage_path and os.path.exists(stage_path):
            raw = Path(stage_path).read_text(encoding="utf-8").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _read_result_file(result_path: str) -> Optional[Dict[str, Any]]:
    """Safely read a persisted JSON worker result dict containing 'ok'."""
    try:
        if result_path and os.path.exists(result_path):
            raw = Path(result_path).read_text(encoding="utf-8").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and "ok" in parsed:
                    return parsed
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _scrape_single_target(
    context: Any,
    target_cfg: Dict[str, Any],
    site_cfg: Dict[str, Any],
    extractor: Callable[[Any, Dict[str, Any]], List[Dict[str, Any]]],
    max_retries: int,
    retry_wait_seconds: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    target_id: str = "",
    on_stage: Optional[Callable[[str], None]] = None,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    url = str(target_cfg.get("url") or "").strip()
    if not url:
        fail_res: Dict[str, Any] = {"ok": False, "error": "Missing target URL"}
        if on_result is not None:
            on_result(fail_res)
        return fail_res

    label = target_id or str(target_cfg.get("id") or "unknown")
    last_error = "Unknown scrape error"
    attempts = max(0, int(max_retries)) + 1

    for attempt in range(attempts):
        page = None
        http_status: Optional[int] = None
        http_errors: List[Dict[str, Any]] = []
        failed_requests: List[Dict[str, Any]] = []
        try:
            if on_stage is not None:
                on_stage("new_page")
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

            nav_url = _apply_url_currency(url, site_cfg.get("currency"))
            if on_stage is not None:
                on_stage("goto")
            resp = page.goto(nav_url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            http_status = getattr(resp, "status", None) if resp is not None else None
            if on_stage is not None:
                on_stage("extract")
            items = extractor(page, site_cfg)
            target_filters = target_cfg.get("filters")
            if items and isinstance(target_filters, dict) and target_filters:
                items = _filter_scraped_items(items, target_filters)
                if not items:
                    last_error = "Scrape returned 0 items after filtering"
                    diag = _collect_page_diagnostics(page, site_cfg, http_status, http_errors, failed_requests)
                    diag["error"] = last_error
                    print(
                        f"[scrape-diag] {label} attempt={attempt + 1}/{attempts}: "
                        f"{json.dumps(diag, ensure_ascii=False)}"
                    )
                else:
                    ok_res: Dict[str, Any] = {"ok": True, "items": items}
                    if on_result is not None:
                        on_result(ok_res)
                    return ok_res
            elif not items:
                last_error = "Scrape returned 0 items"
                diag = _collect_page_diagnostics(page, site_cfg, http_status, http_errors, failed_requests)
                diag["error"] = last_error
                print(
                    f"[scrape-diag] {label} attempt={attempt + 1}/{attempts}: "
                    f"{json.dumps(diag, ensure_ascii=False)}"
                )
            else:
                ok_res = {"ok": True, "items": items}
                if on_result is not None:
                    on_result(ok_res)
                return ok_res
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
                if on_stage is not None:
                    on_stage("close_page")
                try:
                    page.close()
                except _TeardownTimeout:
                    raise
                except Exception:
                    pass

        if attempt < attempts - 1 and retry_wait_seconds > 0:
            sleep_fn(retry_wait_seconds)

    fail_res = {"ok": False, "error": f"{last_error} (after {attempts} attempt(s))"}
    if on_result is not None:
        on_result(fail_res)
    return fail_res


def _run_target_attempt_subprocess(
    target_cfg: Dict[str, Any],
    site_cfg: Dict[str, Any],
    timeout_seconds: float,
    python_bin: Optional[str] = None,
    worker_args: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run one scrape attempt in an isolated child process killed if it exceeds timeout_seconds."""
    tmp = tempfile.NamedTemporaryFile(prefix="tcg-scrape-", suffix=".json", delete=False)
    result_path = tmp.name
    tmp.close()
    stage_tmp = tempfile.NamedTemporaryFile(prefix="tcg-scrape-stage-", suffix=".json", delete=False)
    stage_path = stage_tmp.name
    stage_tmp.close()

    label = str(target_cfg.get("id") or "unknown")
    cmd = [python_bin or sys.executable]
    if worker_args is not None:
        cmd.extend(worker_args)
    else:
        cmd.extend(
            [
                "-m",
                "src.scraper",
                "--single-target-worker",
                "--result-file",
                result_path,
                "--stage-file",
                stage_path,
            ]
        )

    env = {
        **os.environ,
        "TCG_SCRAPE_RESULT_FILE": result_path,
        "TCG_SCRAPE_STAGE_FILE": stage_path,
    }
    payload = json.dumps({"target_cfg": target_cfg, "site_cfg": site_cfg}).encode("utf-8")
    proc: Optional[subprocess.Popen[bytes]] = None
    parsed_result: Optional[Dict[str, Any]] = None
    stage_info: Dict[str, Any] = {}
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        proc.communicate(input=payload, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        stage_info = _read_stage_info(stage_path)
        stage_name = str(stage_info.get("stage") or "").strip()
        persisted = _read_result_file(result_path)
        if persisted is not None and persisted.get("ok") is True:
            print(
                f"[scrape-warn] {label}: worker timed out after {int(timeout_seconds)}s "
                f"during teardown (stage={stage_name or 'unknown'}) after persisting result; using saved result"
            )
            return persisted
        diag = {
            "error": f"Target scrape timed out after {int(timeout_seconds)}s",
            "stage": stage_name or "unknown",
            "stage_history": stage_info.get("history") or [],
        }
        print(f"[scrape-diag] {label} watchdog_timeout={int(timeout_seconds)}s: {json.dumps(diag, ensure_ascii=False)}")
        if stage_name:
            return {
                "ok": False,
                "error": f"Target scrape timed out after {int(timeout_seconds)}s (stuck at stage: {stage_name})",
            }
        return {"ok": False, "error": f"Target scrape timed out after {int(timeout_seconds)}s"}
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        return {"ok": False, "error": f"Scraper worker error: {exc}"}
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        parsed_result = _read_result_file(result_path)
        for path in (result_path, stage_path):
            try:
                os.unlink(path)
            except OSError:
                pass

    if parsed_result is not None:
        return parsed_result

    rc = proc.returncode if proc is not None else -1
    return {"ok": False, "error": f"Scraper worker failed (exit {rc})"}


def _run_single_target_worker_cli(
    result_file: str,
    stage_file: str = "",
    teardown_timeout_seconds: float = DEFAULT_TEARDOWN_TIMEOUT_SECONDS,
) -> int:
    """Internal subprocess worker that runs a single scrape attempt and writes JSON result."""
    tracker = _StageTracker(stage_file or None)
    tracker.mark("read_input")
    raw_input = sys.stdin.read()
    data = json.loads(raw_input) if raw_input.strip() else {}
    target_cfg = data.get("target_cfg") if isinstance(data, dict) else {}
    site_cfg = data.get("site_cfg") if isinstance(data, dict) else {}
    out_path = Path(result_file)

    persisted = False
    persisted_result: Optional[Dict[str, Any]] = None
    has_sigalrm = hasattr(signal, "SIGALRM") and teardown_timeout_seconds > 0
    prev_handler: Any = None
    alarm_armed = False

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise _TeardownTimeout(f"Browser teardown exceeded {teardown_timeout_seconds}s")

    def _arm_teardown_alarm() -> None:
        nonlocal alarm_armed
        if has_sigalrm and not alarm_armed:
            signal.alarm(max(1, int(round(teardown_timeout_seconds))))
            alarm_armed = True

    def _persist(payload: Dict[str, Any]) -> None:
        nonlocal persisted, persisted_result
        _atomic_write_json(out_path, payload)
        persisted = True
        persisted_result = payload
        _arm_teardown_alarm()

    if has_sigalrm:
        prev_handler = signal.signal(signal.SIGALRM, _on_alarm)

    target_id = str(target_cfg.get("id") or "").strip() if isinstance(target_cfg, dict) else ""
    result: Dict[str, Any] = {"ok": False, "error": "Unknown worker error"}
    try:
        if not isinstance(target_cfg, dict) or not isinstance(site_cfg, dict):
            result = {"ok": False, "error": "Invalid worker payload"}
        else:
            site_id = str(target_cfg.get("site") or "").strip()
            extractor = SITE_EXTRACTORS.get(site_id)
            if extractor is None:
                result = {"ok": False, "error": f"Unknown site extractor: {site_id!r}"}
            else:
                effective_site_cfg = dict(site_cfg)
                effective_site_cfg.setdefault("fetch_timeout_ms", DEFAULT_FETCH_TIMEOUT_MS)
                locale = str(effective_site_cfg.get("locale") or DEFAULT_LOCALE).strip() or DEFAULT_LOCALE
                teardown_timed_out = False
                browser_cm: Any = None
                try:
                    tracker.mark("launch_browser")
                    browser_cm = _default_browser_launcher()
                    browser = browser_cm.__enter__()
                    try:
                        tracker.mark("new_context")
                        context = browser.new_context(
                            user_agent=_default_user_agent(),
                            viewport=DEFAULT_VIEWPORT,
                            locale=locale,
                        )
                        if hasattr(context, "set_default_timeout"):
                            context.set_default_timeout(DEFAULT_TIMEOUT_MS)
                        try:
                            result = _scrape_single_target(
                                context=context,
                                target_cfg=target_cfg,
                                site_cfg=effective_site_cfg,
                                extractor=extractor,
                                max_retries=0,
                                retry_wait_seconds=0,
                                target_id=target_id,
                                on_stage=tracker.mark,
                                on_result=_persist,
                            )
                        finally:
                            tracker.mark("close_context")
                            try:
                                context.close()
                            except _TeardownTimeout:
                                teardown_timed_out = True
                                raise
                            except Exception:
                                pass
                    except _TeardownTimeout:
                        teardown_timed_out = True
                        raise
                    finally:
                        if not teardown_timed_out:
                            tracker.mark("close_browser")
                            browser_cm.__exit__(None, None, None)
                except _TeardownTimeout:
                    tracker.mark("teardown_timeout")
                    print(
                        f"[scrape-warn] {target_id or 'unknown'}: browser teardown timed out "
                        f"at stage={tracker.current_stage}; returning persisted result"
                    )
                    if persisted_result is not None:
                        result = persisted_result
                except Exception as exc:
                    result = {"ok": False, "error": f"Browser failure: {exc}"}
    finally:
        if has_sigalrm:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, prev_handler)

    if not persisted:
        _atomic_write_json(out_path, result)
    tracker.mark("done")
    return 0


def _normalize_shopify_image_url(raw: Any, origin: str) -> str:
    if not raw:
        return ""
    url = ""
    if isinstance(raw, str):
        url = raw.strip()
    elif isinstance(raw, dict) and isinstance(raw.get("src"), str):
        url = raw["src"].strip()
    if not url or url.lower().startswith("data:"):
        return ""
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith("/"):
        return f"{origin}{url}"
    return url


def _has_preorder_text(value: Any) -> bool:
    if not value:
        return False
    text = " ".join(str(part) for part in value) if isinstance(value, list) else str(value)
    return bool(_PREORDER_RE.search(text))


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _format_shopify_money(raw_price: Any, currency_prefix: str) -> str:
    num = _parse_float(raw_price)
    if num is None:
        return ""
    return f"{currency_prefix}{num:.2f}"


def _format_shopify_variant_price(variants: List[Dict[str, Any]], currency_prefix: str) -> str:
    available_variants = [v for v in variants if isinstance(v, dict) and v.get("available") is True]
    pool = available_variants if available_variants else variants
    nums: List[float] = []
    for variant in pool:
        if not isinstance(variant, dict):
            continue
        parsed = _parse_float(variant.get("price"))
        if parsed is not None:
            nums.append(parsed)
    if not nums:
        return ""
    min_price = min(nums)
    max_price = max(nums)
    formatted = f"{currency_prefix}{min_price:.2f}"
    return f"from {formatted}" if max_price > min_price else formatted


def _pick_shopify_chosen_variant(
    variants: List[Dict[str, Any]],
    available_variants: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    pool = available_variants if available_variants else [v for v in variants if isinstance(v, dict)]
    if not pool:
        return None
    best = pool[0]
    best_price_raw = _parse_float(best.get("price"))
    best_price = best_price_raw if best_price_raw is not None else math.inf
    for candidate in pool[1:]:
        cand_price = _parse_float(candidate.get("price"))
        if cand_price is not None and cand_price < best_price:
            best = candidate
            best_price = cand_price
    return best


def _parse_shopify_created_at(raw: Any) -> float:
    if not raw or not isinstance(raw, str):
        return 0.0
    text = raw.strip()
    if not text:
        return 0.0
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _normalize_shopify_tags(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        parts = raw
    elif isinstance(raw, str):
        parts = raw.split(",")
    else:
        parts = [raw]
    return [str(part).strip() for part in parts if str(part or "").strip()]


def _filter_scraped_items(
    items: List[Dict[str, Any]],
    filters: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Filter scraped items using declarative include/exclude keyword and product_type rules."""
    if not filters or not isinstance(filters, dict):
        return list(items)

    include_keywords = [
        str(k).strip().lower()
        for k in (filters.get("include_keywords") or [])
        if str(k or "").strip()
    ]
    exclude_keywords = [
        str(k).strip().lower()
        for k in (filters.get("exclude_keywords") or [])
        if str(k or "").strip()
    ]
    include_types = {
        str(t).strip().lower()
        for t in (filters.get("include_product_types") or [])
        if str(t or "").strip()
    }
    exclude_types = {
        str(t).strip().lower()
        for t in (filters.get("exclude_product_types") or [])
        if str(t or "").strip()
    }

    kept: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ptype = str(item.get("product_type") or "").strip().lower()
        if ptype and ptype in exclude_types:
            continue

        tags = item.get("tags") or []
        tags_str = " ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags)
        haystack = f"{item.get('title') or ''} {item.get('url') or ''} {tags_str} {ptype}".lower()

        if any(ek in haystack for ek in exclude_keywords):
            continue
        if include_types and ptype not in include_types:
            continue
        if include_keywords and not any(ik in haystack for ik in include_keywords):
            continue
        kept.append(item)
    return kept


def _parse_retry_after_seconds(headers: Any, default_delay: float) -> float:
    raw = ""
    if headers is not None and hasattr(headers, "get"):
        raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
    if raw:
        try:
            parsed = float(raw)
            if math.isfinite(parsed):
                return max(1.0, min(5.0, parsed))
        except ValueError:
            pass
    return max(2.0, default_delay)


def _transform_shopify_products(
    products: List[Dict[str, Any]],
    *,
    collection_handle: str,
    origin: str,
    currency_prefix: str,
    limit: int = 0,
    filters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    sorted_products = sorted(
        products,
        key=lambda p: _parse_shopify_created_at(p.get("created_at")),
        reverse=True,
    )

    items: List[Dict[str, Any]] = []
    for product in sorted_products:
        raw_variants = product.get("variants")
        variants = [v for v in raw_variants if isinstance(v, dict)] if isinstance(raw_variants, list) else []
        available_variants = [v for v in variants if v.get("available") is True]
        is_available = bool(available_variants)
        chosen_variant = _pick_shopify_chosen_variant(variants, available_variants)

        raw_price = chosen_variant.get("price") if chosen_variant else product.get("price")
        raw_compare = (
            chosen_variant.get("compare_at_price") if chosen_variant else product.get("compare_at_price")
        )
        price_num = _parse_float(raw_price)
        compare_num = _parse_float(raw_compare)
        compare_at_price = (
            _format_shopify_money(compare_num, currency_prefix)
            if compare_num is not None and price_num is not None and compare_num > price_num
            else ""
        )

        images = product.get("images")
        first_image = images[0] if isinstance(images, list) and images else ""
        image_url = (
            _normalize_shopify_image_url(product.get("featured_image"), origin)
            or _normalize_shopify_image_url(first_image, origin)
            or _normalize_shopify_image_url(
                chosen_variant.get("featured_image") if chosen_variant else "", origin
            )
        )

        variant_id = (
            str(chosen_variant.get("id"))
            if is_available and chosen_variant and chosen_variant.get("id")
            else ""
        )

        variant_titles: List[str] = []
        seen_variant_titles = set()
        for variant in available_variants:
            vt = _WHITESPACE_RE.sub(" ", str(variant.get("title") or "")).strip()
            if not vt or vt.lower() == "default title":
                continue
            key = vt.lower()
            if key not in seen_variant_titles:
                seen_variant_titles.add(key)
                variant_titles.append(vt)
                if len(variant_titles) >= 5:
                    break

        handle = str(product.get("handle") or "").strip()
        title = _WHITESPACE_RE.sub(" ", str(product.get("title") or handle)).strip()
        product_type = _WHITESPACE_RE.sub(" ", str(product.get("product_type") or "")).strip()
        tags = _normalize_shopify_tags(product.get("tags"))
        is_preorder = (
            _has_preorder_text(title)
            or _has_preorder_text(product_type)
            or _has_preorder_text(tags)
        )

        items.append(
            {
                "title": title,
                "url": f"/collections/{collection_handle}/products/{handle}",
                "price": _format_shopify_variant_price(variants, currency_prefix),
                "compare_at_price": compare_at_price,
                "image_url": image_url,
                "variant_id": variant_id,
                "available_variants": variant_titles,
                "product_type": product_type,
                "tags": tags,
                "is_preorder": is_preorder,
                "availability": "In Stock" if is_available else "Sold Out",
            }
        )

    if filters:
        items = _filter_scraped_items(items, filters)
    if limit > 0:
        items = items[:limit]
    return items


def _scrape_shopify_http_target(
    target_cfg: Dict[str, Any],
    site_cfg: Dict[str, Any],
    *,
    opener: Any = None,
    cookie_jar: Optional[http.cookiejar.CookieJar] = None,
    skip_cart_init: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Fetch full Shopify collection catalog via stdlib HTTP products.json fast-path."""
    url = str(target_cfg.get("url") or "").strip()
    if not url:
        return {"ok": False, "fallback": False, "error": "Missing target URL"}

    split = urlsplit(url)
    if split.scheme not in ("http", "https") or not split.netloc:
        return {"ok": False, "fallback": True, "error": f"Invalid target URL for HTTP fast-path: {url!r}"}

    path_match = _COLLECTION_HANDLE_RE.search(split.path or "")
    if not path_match:
        return {
            "ok": False,
            "fallback": True,
            "error": f"Could not parse collection handle from {split.path!r}",
        }

    origin = f"{split.scheme}://{split.netloc}"
    collection_handle = path_match.group(1)
    max_pages = max(1, int(site_cfg.get("max_pages") or 40))
    limit = int(site_cfg.get("limit") or 0)
    currency_prefix = str(site_cfg.get("currency_prefix") or "$")
    raw_currency = site_cfg.get("currency")
    target_currency = (
        "USD" if raw_currency is None else str(raw_currency).strip().upper()
    )
    currency_query = f"&currency={quote(target_currency, safe='')}" if target_currency else ""
    fetch_timeout_s = max(
        1.0, float(site_cfg.get("fetch_timeout_ms") or DEFAULT_FETCH_TIMEOUT_MS) / 1000.0
    )
    request_delay = max(0.0, float(site_cfg.get("request_delay_seconds") or 0.0))

    jar = cookie_jar if cookie_jar is not None else http.cookiejar.CookieJar()
    http_opener = (
        opener
        if opener is not None
        else urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    )

    headers = {
        "User-Agent": _default_user_agent(),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def _cookie_currency() -> str:
        for cookie in jar:
            if cookie.name == "cart_currency" and cookie.value:
                return str(cookie.value).strip().upper()
        return ""

    def _get_json(full_url: str) -> Tuple[Any, Dict[str, str]]:
        for retry_idx in range(2):
            req = urllib.request.Request(full_url, headers=headers, method="GET")
            try:
                with http_opener.open(req, timeout=fetch_timeout_s) as resp:
                    status = getattr(resp, "status", 200)
                    if status >= 400:
                        raise urllib.error.HTTPError(
                            full_url, status, f"HTTP {status}", getattr(resp, "headers", None), None  # type: ignore[arg-type]
                        )
                    body = resp.read().decode("utf-8")
                    resp_headers = dict(resp.headers.items()) if getattr(resp, "headers", None) else {}
                return json.loads(body), resp_headers
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and retry_idx == 0:
                    wait_s = _parse_retry_after_seconds(getattr(exc, "headers", None), request_delay)
                    sleep_fn(wait_s)
                    continue
                raise
        raise RuntimeError(f"Failed to fetch {full_url}")

    cart_initialized = skip_cart_init
    if target_currency and not skip_cart_init:
        cart_url = f"{origin}/cart.js?currency={quote(target_currency, safe='')}"
        try:
            cart_data, _ = _get_json(cart_url)
        except Exception as exc:
            return {"ok": False, "fallback": True, "error": f"Shopify cart.js failed: {exc}"}
        active_currency = ""
        if isinstance(cart_data, dict):
            active_currency = str(cart_data.get("currency") or "").strip().upper()
        if not active_currency:
            active_currency = _cookie_currency()
        if active_currency and active_currency != target_currency:
            return {
                "ok": False,
                "fallback": False,
                "error": f"Expected currency {target_currency}, got {active_currency}",
            }
        cart_initialized = True
        if request_delay > 0:
            sleep_fn(request_delay)

    seen = set()
    products: List[Dict[str, Any]] = []
    for page_num in range(1, max_pages + 1):
        if page_num > 1 and request_delay > 0:
            sleep_fn(request_delay)
        page_url = (
            f"{origin}/collections/{collection_handle}/products.json"
            f"?limit=250&page={page_num}{currency_query}"
        )
        try:
            pj_data, _ = _get_json(page_url)
        except Exception as exc:
            if page_num == 1:
                return {
                    "ok": False,
                    "fallback": True,
                    "cart_initialized": cart_initialized,
                    "error": f"Shopify products.json page 1 failed: {exc}",
                }
            return {
                "ok": False,
                "fallback": False,
                "cart_initialized": cart_initialized,
                "error": f"Shopify products.json page {page_num} failed: {exc}",
            }

        if target_currency:
            cookie_curr = _cookie_currency()
            if cookie_curr and cookie_curr != target_currency:
                return {
                    "ok": False,
                    "fallback": False,
                    "cart_initialized": cart_initialized,
                    "error": f"Expected currency {target_currency}, got {cookie_curr}",
                }

        if not isinstance(pj_data, dict) or not isinstance(pj_data.get("products"), list):
            if page_num == 1:
                return {
                    "ok": False,
                    "fallback": True,
                    "cart_initialized": cart_initialized,
                    "error": "Shopify products.json page 1 returned invalid JSON schema",
                }
            return {
                "ok": False,
                "fallback": False,
                "cart_initialized": cart_initialized,
                "error": f"Shopify products.json page {page_num} returned invalid JSON schema",
            }

        batch = pj_data["products"]
        if not batch:
            break
        for product in batch:
            if not isinstance(product, dict):
                continue
            handle_key = str(product.get("handle") or "").strip().lower()
            if not handle_key or handle_key in seen:
                continue
            seen.add(handle_key)
            products.append(product)
        if len(batch) < 250:
            break

    if not products:
        return {
            "ok": False,
            "fallback": True,
            "cart_initialized": cart_initialized,
            "error": "Direct HTTP Shopify products.json returned 0 items",
        }

    items = _transform_shopify_products(
        products,
        collection_handle=collection_handle,
        origin=origin,
        currency_prefix=currency_prefix,
        limit=limit,
        filters=target_cfg.get("filters"),
    )
    if not items:
        return {
            "ok": False,
            "fallback": False,
            "cart_initialized": cart_initialized,
            "error": "Direct HTTP Shopify products.json returned 0 items after filtering",
        }
    return {
        "ok": True,
        "items": items,
        "transport": "http",
        "cart_initialized": cart_initialized,
    }


def scrape_all_targets(
    config: Dict[str, Any],
    browser_launcher: Optional[Callable[[], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    extractors: Optional[Dict[str, Callable[[Any, Dict[str, Any]], List[Dict[str, Any]]]]] = None,
    attempt_runner: Optional[Callable[[Dict[str, Any], Dict[str, Any], float], Dict[str, Any]]] = None,
    http_fetcher: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Scrape every configured target via HTTP fast-path (when enabled) or Playwright fallback."""
    sites_cfg: Dict[str, Any] = config.get("sites") or {}
    targets: List[Dict[str, Any]] = config.get("targets") or []
    max_retries = max(0, int(config.get("max_retries", 1)))
    retry_wait_seconds = float(config.get("retry_wait_seconds", 10))
    attempt_timeout_seconds = float(
        config.get("target_attempt_timeout_seconds", DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
    )
    extractor_map = extractors if extractors is not None else SITE_EXTRACTORS
    use_in_process = (browser_launcher is not None or extractors is not None) and attempt_runner is None
    default_http_enabled = browser_launcher is None and extractors is None and attempt_runner is None
    launcher = browser_launcher if browser_launcher is not None else _default_browser_launcher
    active_runner = attempt_runner if attempt_runner is not None else _run_target_attempt_subprocess

    http_sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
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
        site_cfg = dict(sites_cfg.get(site_id) or {})
        site_cfg.setdefault("fetch_timeout_ms", DEFAULT_FETCH_TIMEOUT_MS)
        locale = str(site_cfg.get("locale") or DEFAULT_LOCALE).strip() or DEFAULT_LOCALE
        request_delay = max(0.0, float(site_cfg.get("request_delay_seconds") or 0.0))

        started = time.monotonic()
        attempts = max_retries + 1
        site_allows_http = site_cfg.get("http_fast_path") is not False
        try_http = site_allows_http and (
            http_fetcher is not None or (default_http_enabled and site_id in SHOPIFY_HTTP_SITES)
        )

        need_playwright = not try_http
        transport = "playwright"
        result: Dict[str, Any] = {"ok": False, "error": "Unknown scrape error"}

        if try_http:
            last_http_error = "Unknown HTTP scrape error"
            target_url = str(target_cfg.get("url") or "").strip()
            split_url = urlsplit(target_url)
            origin = f"{split_url.scheme}://{split_url.netloc}" if split_url.scheme and split_url.netloc else ""
            session_key = (site_id, origin)
            session: Optional[Dict[str, Any]] = None
            if http_fetcher is None:
                session = http_sessions.get(session_key)
                if session is None:
                    jar = http.cookiejar.CookieJar()
                    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                    session = {
                        "jar": jar,
                        "opener": opener,
                        "cart_initialized": False,
                        "request_count": 0,
                    }
                    http_sessions[session_key] = session

            for attempt in range(attempts):
                if http_fetcher is not None:
                    http_res = http_fetcher(target_cfg, site_cfg)
                else:
                    assert session is not None
                    if session["request_count"] > 0 and request_delay > 0:
                        sleep_fn(request_delay)
                    http_res = _scrape_shopify_http_target(
                        target_cfg,
                        site_cfg,
                        opener=session["opener"],
                        cookie_jar=session["jar"],
                        skip_cart_init=bool(session["cart_initialized"]),
                        sleep_fn=sleep_fn,
                    )
                    session["request_count"] += 1
                    if http_res.get("cart_initialized"):
                        session["cart_initialized"] = True
                if http_res.get("ok"):
                    result = {"ok": True, "items": http_res.get("items") or []}
                    transport = str(http_res.get("transport") or "http")
                    need_playwright = False
                    break
                last_http_error = str(http_res.get("error") or "Unknown HTTP scrape error")
                if http_res.get("fallback"):
                    print(f"[scrape-http] {target_id}: {last_http_error}; falling back to Playwright")
                    need_playwright = True
                    transport = "playwright-fallback"
                    break
                if attempt < attempts - 1 and retry_wait_seconds > 0:
                    sleep_fn(retry_wait_seconds)
            else:
                result = {"ok": False, "error": f"{last_http_error} (after {attempts} attempt(s))"}
                need_playwright = False

        if need_playwright:
            if use_in_process:
                # Fresh browser per target so a Chromium crash on one site can never
                # take down the remaining targets.
                try:
                    with launcher() as browser:
                        context = browser.new_context(
                            user_agent=_default_user_agent(),
                            viewport=DEFAULT_VIEWPORT,
                            locale=locale,
                        )
                        if hasattr(context, "set_default_timeout"):
                            context.set_default_timeout(DEFAULT_TIMEOUT_MS)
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
            else:
                last_error = "Unknown scrape error"
                result = {"ok": False, "error": last_error}
                for attempt in range(attempts):
                    attempt_res = active_runner(target_cfg, site_cfg, attempt_timeout_seconds)
                    if attempt_res.get("ok"):
                        result = attempt_res
                        break
                    last_error = str(attempt_res.get("error") or "Unknown scrape error")
                    if attempt < attempts - 1 and retry_wait_seconds > 0:
                        sleep_fn(retry_wait_seconds)
                else:
                    result = {"ok": False, "error": f"{last_error} (after {attempts} attempt(s))"}

        results[target_id] = result
        elapsed = time.monotonic() - started
        if result.get("ok"):
            items = result.get("items") or []
            first_title = str(items[0].get("title") or "") if items else ""
            print(
                f"[scrape] {target_id}: ok ({transport}), {len(items)} items in {elapsed:.1f}s "
                f"(sample: {first_title!r})"
            )
        else:
            print(f"[scrape] {target_id}: FAILED in {elapsed:.1f}s: {str(result.get('error'))[:300]}")

    return {"targets": results}


def _main() -> int:
    parser = argparse.ArgumentParser(description="Internal single-target Playwright scraper worker.")
    parser.add_argument("--single-target-worker", action="store_true")
    parser.add_argument("--result-file", default="")
    parser.add_argument("--stage-file", default="")
    args = parser.parse_args()
    if args.single_target_worker:
        if not args.result_file:
            raise SystemExit("--result-file is required with --single-target-worker")
        return _run_single_target_worker_cli(args.result_file, stage_file=args.stage_file)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
