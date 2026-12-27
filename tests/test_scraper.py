"""Unit tests for src/scraper.py using mocked Playwright objects."""
from __future__ import annotations

from contextlib import contextmanager
import http.cookiejar
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, Iterator, List
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import scraper  # noqa: E402


class _FakePage:
    def __init__(self) -> None:
        self.url = ""
        self.visited_urls: List[str] = []
        self.waited_selectors: List[str] = []
        self.waited_functions: List[str] = []
        self.evaluated_scripts: List[str] = []
        self.evaluated_args: List[Any] = []
        self.event_handlers: Dict[str, Any] = {}
        self.closed = False

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> Any:
        self.url = url
        self.visited_urls.append(url)
        return type("Resp", (), {"status": 200})()

    def title(self) -> str:
        return "Fake Page Title"

    def on(self, event: str, handler: Any) -> None:
        self.event_handlers[event] = handler

    def wait_for_selector(self, selector: str, timeout: int = 30000) -> None:
        self.waited_selectors.append(selector)

    def wait_for_function(self, script: str, arg: Any = None, timeout: int = 30000) -> None:
        self.waited_functions.append(script)

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluated_scripts.append(script)
        self.evaluated_args.append(arg)
        if script == scraper._DIAG_JS:
            return {"selector_total": 3, "selector_visible": 0, "body_snippet": "Just a moment..."}
        return [{"title": "Sample", "url": "/products/sample", "price": "$10.00", "availability": "In Stock"}]

    def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self) -> None:
        self.pages: List[_FakePage] = []
        self.closed = False

    def new_page(self) -> _FakePage:
        page = _FakePage()
        self.pages.append(page)
        return page

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self) -> None:
        self.contexts: List[_FakeContext] = []
        self.context_options: List[Dict[str, Any]] = []

    def new_context(
        self,
        user_agent: str = "",
        viewport: Any = None,
        locale: str = "",
    ) -> _FakeContext:
        ctx = _FakeContext()
        self.contexts.append(ctx)
        self.context_options.append(
            {"user_agent": user_agent, "viewport": viewport, "locale": locale}
        )
        return ctx


class ScraperTests(unittest.TestCase):
    def _launcher(self, browser: _FakeBrowser):
        @contextmanager
        def _cm() -> Iterator[_FakeBrowser]:
            yield browser

        return _cm

    def test_retries_on_exception_and_empty_items_and_isolates_errors(self) -> None:
        browser = _FakeBrowser()
        sleeps: List[float] = []
        calls = {"flaky": 0, "empty": 0, "broken": 0}

        def flaky_extractor(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
            calls["flaky"] += 1
            if calls["flaky"] == 1:
                raise RuntimeError("transient timeout")
            return [{"title": "Box A", "url": "/products/box-a", "price": "$99.00", "availability": "In Stock"}]

        def empty_extractor(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
            calls["empty"] += 1
            return []

        def broken_extractor(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
            calls["broken"] += 1
            raise RuntimeError("blocked by challenge")

        cfg = {
            "max_retries": 1,
            "retry_wait_seconds": 5,
            "sites": {
                "flaky": {},
                "empty": {},
                "broken": {},
            },
            "targets": [
                {"id": "t_flaky", "site": "flaky", "url": "https://example.com/flaky"},
                {"id": "t_empty", "site": "empty", "url": "https://example.com/empty"},
                {"id": "t_broken", "site": "broken", "url": "https://example.com/broken"},
                {"id": "t_unknown", "site": "nope", "url": "https://example.com/unknown"},
            ],
        }

        res = scraper.scrape_all_targets(
            cfg,
            browser_launcher=self._launcher(browser),
            sleep_fn=sleeps.append,
            extractors={
                "flaky": flaky_extractor,
                "empty": empty_extractor,
                "broken": broken_extractor,
            },
        )
        targets = res["targets"]
        self.assertTrue(targets["t_flaky"]["ok"])
        self.assertEqual(len(targets["t_flaky"]["items"]), 1)
        self.assertEqual(calls["flaky"], 2)

        self.assertFalse(targets["t_empty"]["ok"])
        self.assertIn("0 items", targets["t_empty"]["error"])
        self.assertEqual(calls["empty"], 2)

        self.assertFalse(targets["t_broken"]["ok"])
        self.assertIn("blocked by challenge", targets["t_broken"]["error"])
        self.assertEqual(calls["broken"], 2)

        self.assertFalse(targets["t_unknown"]["ok"])
        self.assertIn("Unknown site extractor", targets["t_unknown"]["error"])

        self.assertEqual(sleeps, [5, 5, 5])
        # One fresh context per scraped target (unknown site is skipped before launch).
        self.assertEqual(len(browser.contexts), 3)
        self.assertTrue(all(ctx.closed for ctx in browser.contexts))
        self.assertTrue(all(p.closed for ctx in browser.contexts for p in ctx.pages))

    def test_browser_crash_is_isolated_per_target(self) -> None:
        launches = {"n": 0}

        @contextmanager
        def crashing_launcher() -> Iterator[_FakeBrowser]:
            launches["n"] += 1
            if launches["n"] == 1:
                raise RuntimeError("Target page, context or browser has been closed")
            yield _FakeBrowser()

        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {"s": {}},
            "targets": [
                {"id": "a", "site": "s", "url": "https://example.com/a"},
                {"id": "b", "site": "s", "url": "https://example.com/b"},
            ],
        }
        ok_extractor = lambda page, site_cfg: [{"title": "X", "url": "/products/x", "availability": "In Stock"}]
        res = scraper.scrape_all_targets(
            cfg, browser_launcher=crashing_launcher, sleep_fn=lambda s: None, extractors={"s": ok_extractor}
        )
        self.assertFalse(res["targets"]["a"]["ok"])
        self.assertIn("Browser failure", res["targets"]["a"]["error"])
        self.assertTrue(res["targets"]["b"]["ok"])

    def test_site_extractor_selectors(self) -> None:
        hv_page = _FakePage()
        items = scraper.extract_hobbiesville(
            hv_page,
            {"seo_link_selector": ".shopify-collection-seo-results__list a.shopify-collection-seo-results__link"},
        )
        self.assertEqual(hv_page.waited_functions, [])
        self.assertEqual(hv_page.waited_selectors, [])
        self.assertEqual(hv_page.evaluated_scripts, [scraper._HOBBIESVILLE_JS])
        self.assertEqual(len(items), 1)

        lg_page = _FakePage()
        items = scraper.extract_laytongaming(
            lg_page, {"item_selector": "#Collection ul.grid--view-items > li.grid__item--collection-template"}
        )
        self.assertEqual(lg_page.waited_selectors, [])
        self.assertTrue(lg_page.evaluated_args[0]["_json_only"])
        self.assertEqual(len(items), 1)
        for js_src in (scraper._HOBBIESVILLE_JS, scraper._LAYTONGAMING_JS):
            for key in ("compare_at_price", "image_url", "variant_id", "is_preorder"):
                self.assertIn(key, js_src)

    def test_laytongaming_js_targets_clean_price_elements(self) -> None:
        self.assertIn(".price__regular .price-item--regular", scraper._LAYTONGAMING_JS)
        self.assertIn(".price__sale .price-item--sale", scraper._LAYTONGAMING_JS)
        self.assertIn("price--on-sale", scraper._LAYTONGAMING_JS)

    def test_shopify_js_paginates_full_products_json(self) -> None:
        for script in (scraper._HOBBIESVILLE_JS, scraper._LAYTONGAMING_JS):
            self.assertIn("products.json?limit=250&page=", script)
            self.assertIn("max_pages", script)

    def test_failure_emits_structured_scrape_diag_log(self) -> None:
        browser = _FakeBrowser()
        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {"hv": {"wait_selector": ".store-pass-product"}},
            "targets": [{"id": "mtg_all", "site": "hv", "url": "https://www.hobbiesville.com/mtg"}],
        }

        def failing_extractor(page: Any, site_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
            raise TimeoutError("wait_for_function timed out")

        stdout = io.StringIO()
        with patch.object(sys, "stdout", stdout):
            res = scraper.scrape_all_targets(
                cfg,
                browser_launcher=self._launcher(browser),
                sleep_fn=lambda s: None,
                extractors={"hv": failing_extractor},
            )

        self.assertFalse(res["targets"]["mtg_all"]["ok"])
        lines = [line for line in stdout.getvalue().splitlines() if line.startswith("[scrape-diag]")]
        self.assertEqual(len(lines), 1)
        self.assertIn("mtg_all", lines[0])
        payload = json.loads(lines[0].split(": ", 1)[1])
        self.assertEqual(payload["http_status"], 200)
        self.assertEqual(payload["final_url"], "https://www.hobbiesville.com/mtg")
        self.assertEqual(payload["title"], "Fake Page Title")
        self.assertEqual(payload["selector_total"], 3)
        self.assertEqual(payload["selector_visible"], 0)
        self.assertEqual(payload["body_snippet"], "Just a moment...")

    def test_cross_platform_user_agent_and_chromium_args(self) -> None:
        self.assertEqual(scraper._default_user_agent("darwin"), scraper.MACOS_USER_AGENT)
        self.assertEqual(scraper._default_user_agent("linux"), scraper.DEFAULT_USER_AGENT)

        mac_args = scraper._chromium_launch_args(platform="darwin", env={})
        self.assertEqual(mac_args, ["--disable-gpu"])
        self.assertNotIn("--single-process", mac_args)
        self.assertNotIn("--no-zygote", mac_args)
        self.assertNotIn("--no-sandbox", mac_args)

        linux_args = scraper._chromium_launch_args(platform="linux", env={})
        self.assertIn("--no-sandbox", linux_args)
        self.assertNotIn("--single-process", linux_args)
        self.assertNotIn("--no-zygote", linux_args)

        lambda_args = scraper._chromium_launch_args(
            platform="linux", env={"AWS_LAMBDA_FUNCTION_NAME": "tcg-stock-monitor"}
        )
        self.assertIn("--single-process", lambda_args)
        self.assertIn("--no-zygote", lambda_args)

    def test_launch_chromium_macos_fallback_and_executable_override(self) -> None:
        calls: List[Dict[str, Any]] = []

        class _FakeChromium:
            def __init__(self, fail_default: bool = False) -> None:
                self.fail_default = fail_default

            def launch(self, **kwargs: Any) -> str:
                calls.append(kwargs)
                if self.fail_default and "executable_path" not in kwargs:
                    raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium")
                return "browser"

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_chrome = Path(tmpdir) / "Google Chrome"
            fake_chrome.write_text("", encoding="utf-8")

            res = scraper._launch_chromium(
                _FakeChromium(fail_default=True),
                platform="darwin",
                env={},
                mac_chrome_path=fake_chrome,
            )
            self.assertEqual(res, "browser")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["executable_path"], str(fake_chrome))

            calls.clear()
            res2 = scraper._launch_chromium(
                _FakeChromium(fail_default=True),
                platform="linux",
                env={"CHROME_EXECUTABLE_PATH": "/usr/bin/custom-chrome"},
                mac_chrome_path=fake_chrome,
            )
            self.assertEqual(res2, "browser")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["executable_path"], "/usr/bin/custom-chrome")

    def test_shopify_js_uses_abort_controller_fetch_timeout(self) -> None:
        for script in (scraper._HOBBIESVILLE_JS, scraper._LAYTONGAMING_JS):
            self.assertIn("AbortController", script)
            self.assertIn("fetchWithTimeout", script)

    def test_run_target_attempt_subprocess_kills_hanging_worker(self) -> None:
        res = scraper._run_target_attempt_subprocess(
            {"id": "hang", "site": "hobbiesville", "url": "https://example.com"},
            {},
            timeout_seconds=0.3,
            worker_args=["-c", "import time; time.sleep(30)"],
        )
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])

    def test_scrape_all_targets_with_attempt_runner_retries_timeouts(self) -> None:
        calls: Dict[str, int] = {"recover": 0, "fail": 0}
        sleeps: List[float] = []

        def fake_runner(target_cfg: Dict[str, Any], site_cfg: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
            tid = target_cfg["id"]
            calls[tid] += 1
            self.assertEqual(site_cfg["fetch_timeout_ms"], scraper.DEFAULT_FETCH_TIMEOUT_MS)
            self.assertEqual(timeout_s, scraper.DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
            if tid == "recover" and calls[tid] == 2:
                return {"ok": True, "items": [{"title": "Recovered Box", "url": "/products/box"}]}
            return {"ok": False, "error": "Target scrape timed out after 60s"}

        cfg = {
            "max_retries": 1,
            "retry_wait_seconds": 3,
            "sites": {"hobbiesville": {}},
            "targets": [
                {"id": "recover", "site": "hobbiesville", "url": "https://example.com/r"},
                {"id": "fail", "site": "hobbiesville", "url": "https://example.com/f"},
            ],
        }
        res = scraper.scrape_all_targets(cfg, sleep_fn=sleeps.append, attempt_runner=fake_runner)
        self.assertTrue(res["targets"]["recover"]["ok"])
        self.assertEqual(calls["recover"], 2)
        self.assertFalse(res["targets"]["fail"]["ok"])
        self.assertIn("timed out", res["targets"]["fail"]["error"])
        self.assertIn("(after 2 attempt(s))", res["targets"]["fail"]["error"])
        self.assertEqual(calls["fail"], 2)
        self.assertEqual(sleeps, [3, 3])

    def test_apply_url_currency(self) -> None:
        self.assertEqual(
            scraper._apply_url_currency("https://www.hobbiesville.com/collections/mtg", "USD"),
            "https://www.hobbiesville.com/collections/mtg?currency=USD",
        )
        self.assertEqual(
            scraper._apply_url_currency(
                "https://laytongaming.com/collections/magic-online?srsltid=abc123&sort_by=created-descending",
                "usd",
            ),
            "https://laytongaming.com/collections/magic-online?srsltid=abc123&sort_by=created-descending&currency=USD",
        )
        self.assertEqual(
            scraper._apply_url_currency(
                "https://www.hobbiesville.com/collections/mtg?sort_by=created-descending&CURRENCY=CAD",
                "USD",
            ),
            "https://www.hobbiesville.com/collections/mtg?sort_by=created-descending&currency=USD",
        )
        bare = "https://www.hobbiesville.com/collections/mtg?sort_by=created-descending"
        self.assertEqual(scraper._apply_url_currency(bare, None), bare)
        self.assertEqual(scraper._apply_url_currency(bare, ""), bare)

    def test_scrape_all_targets_passes_locale_and_currency_param(self) -> None:
        browser = _FakeBrowser()
        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {
                "default_site": {"currency": "USD"},
                "override_site": {"currency": "USD", "locale": "en-CA"},
            },
            "targets": [
                {
                    "id": "t_default",
                    "site": "default_site",
                    "url": "https://www.hobbiesville.com/collections/mtg?sort_by=created-descending",
                },
                {
                    "id": "t_override",
                    "site": "override_site",
                    "url": "https://www.hobbiesville.com/collections/other",
                },
            ],
        }
        ok_extractor = lambda page, site_cfg: [
            {"title": "Box", "url": "/products/box", "price": "$10.00", "availability": "In Stock"}
        ]
        res = scraper.scrape_all_targets(
            cfg,
            browser_launcher=self._launcher(browser),
            sleep_fn=lambda s: None,
            extractors={"default_site": ok_extractor, "override_site": ok_extractor},
        )
        self.assertTrue(res["targets"]["t_default"]["ok"])
        self.assertTrue(res["targets"]["t_override"]["ok"])
        self.assertEqual(browser.context_options[0]["locale"], "en-US")
        self.assertEqual(browser.context_options[1]["locale"], "en-CA")
        self.assertEqual(
            browser.contexts[0].pages[0].visited_urls,
            ["https://www.hobbiesville.com/collections/mtg?sort_by=created-descending&currency=USD"],
        )
        self.assertEqual(
            browser.contexts[1].pages[0].visited_urls,
            ["https://www.hobbiesville.com/collections/other?currency=USD"],
        )

    def test_single_target_worker_passes_locale_and_currency_param(self) -> None:
        browser = _FakeBrowser()
        worker_input = json.dumps(
            {
                "target_cfg": {
                    "id": "mtg_all",
                    "site": "hobbiesville",
                    "url": "https://www.hobbiesville.com/collections/magic-the-gathering?sort_by=created-descending",
                },
                "site_cfg": {"currency": "USD", "currency_prefix": "$"},
            }
        )
        ok_extractor = lambda page, site_cfg: [
            {"title": "Box", "url": "/products/box", "price": "$10.00", "availability": "In Stock"}
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result_file = Path(tmpdir) / "result.json"
            with (
                patch.object(sys, "stdin", io.StringIO(worker_input)),
                patch.object(scraper, "_default_browser_launcher", self._launcher(browser)),
                patch.dict(scraper.SITE_EXTRACTORS, {"hobbiesville": ok_extractor}, clear=False),
            ):
                rc = scraper._run_single_target_worker_cli(str(result_file))
            self.assertEqual(rc, 0)
            payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(browser.context_options[0]["locale"], "en-US")
        self.assertEqual(
            browser.contexts[0].pages[0].visited_urls,
            [
                "https://www.hobbiesville.com/collections/magic-the-gathering"
                "?sort_by=created-descending&currency=USD"
            ],
        )

    def test_shopify_js_enforces_usd_and_no_cad_prefix(self) -> None:
        for script in (scraper._HOBBIESVILLE_JS, scraper._LAYTONGAMING_JS):
            self.assertNotIn("CA$", script)
            self.assertIn("products.json?limit=250&page=${pageNum}${currencyQuery}", script)
            self.assertIn("&currency=${encodeURIComponent(targetCurrency)}", script)
            self.assertIn("/cart.js?currency=${encodeURIComponent(targetCurrency)}", script)
            self.assertIn("Expected currency ${targetCurrency}, got", script)

    def test_targets_json_uses_usd_for_all_sites(self) -> None:
        targets_path = Path(__file__).resolve().parent.parent / "targets.json"
        raw = targets_path.read_text(encoding="utf-8")
        self.assertNotIn("CA$", raw)
        cfg = json.loads(raw)
        sites = cfg.get("sites") or {}
        self.assertTrue(sites)
        for site_id, site_cfg in sites.items():
            with self.subTest(site=site_id):
                self.assertEqual(site_cfg.get("currency"), "USD")
                self.assertEqual(site_cfg.get("currency_prefix"), "$")

    def test_extract_laytongaming_falls_back_to_dom_selector_when_json_unavailable(self) -> None:
        class _DomFallbackPage(_FakePage):
            def evaluate(self, script: str, arg: Any = None) -> Any:
                self.evaluated_scripts.append(script)
                self.evaluated_args.append(arg)
                if isinstance(arg, dict) and arg.get("_json_only"):
                    return None
                if isinstance(arg, dict) and arg.get("_dom_only"):
                    return [{"title": "DOM Box", "url": "/products/dom-box", "price": "$99.00"}]
                return []

        page = _DomFallbackPage()
        selector = "#Collection ul.grid--view-items > li.grid__item--collection-template"
        items = scraper.extract_laytongaming(page, {"item_selector": selector})
        self.assertEqual(page.waited_selectors, [selector])
        self.assertEqual(len(page.evaluated_args), 2)
        self.assertTrue(page.evaluated_args[0]["_json_only"])
        self.assertTrue(page.evaluated_args[1]["_dom_only"])
        self.assertEqual(items, [{"title": "DOM Box", "url": "/products/dom-box", "price": "$99.00"}])

    def test_worker_persists_result_before_teardown_hang(self) -> None:
        class _HangingContext(_FakeContext):
            def close(self) -> None:
                time.sleep(5)

        class _HangingBrowser(_FakeBrowser):
            def new_context(self, user_agent: str = "", viewport: Any = None, locale: str = "") -> _FakeContext:
                ctx = _HangingContext()
                self.contexts.append(ctx)
                self.context_options.append(
                    {"user_agent": user_agent, "viewport": viewport, "locale": locale}
                )
                return ctx

        browser = _HangingBrowser()
        worker_input = json.dumps(
            {
                "target_cfg": {
                    "id": "pokemon_online",
                    "site": "laytongaming",
                    "url": "https://laytongaming.com/collections/pokemon-online?sort_by=created-descending",
                },
                "site_cfg": {"currency": "USD", "currency_prefix": "$"},
            }
        )
        ok_extractor = lambda page, site_cfg: [
            {"title": "ETB", "url": "/products/etb", "price": "$50.00", "availability": "In Stock"}
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result_file = Path(tmpdir) / "result.json"
            stage_file = Path(tmpdir) / "stage.json"
            started = time.monotonic()
            with (
                patch.object(sys, "stdin", io.StringIO(worker_input)),
                patch.object(scraper, "_default_browser_launcher", self._launcher(browser)),
                patch.dict(scraper.SITE_EXTRACTORS, {"laytongaming": ok_extractor}, clear=False),
                patch.object(sys, "stdout", io.StringIO()),
            ):
                rc = scraper._run_single_target_worker_cli(
                    str(result_file),
                    stage_file=str(stage_file),
                    teardown_timeout_seconds=1,
                )
            elapsed = time.monotonic() - started
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 3.0)
            payload = json.loads(result_file.read_text(encoding="utf-8"))
            stage_info = json.loads(stage_file.read_text(encoding="utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["items"][0]["title"], "ETB")
        self.assertEqual(stage_info["stage"], "done")

    def test_run_target_attempt_subprocess_recovers_persisted_result_on_teardown_timeout(self) -> None:
        script = (
            "import json, os, pathlib, time; "
            "pathlib.Path(os.environ['TCG_SCRAPE_STAGE_FILE']).write_text("
            "json.dumps({'stage': 'close_context', 'elapsed_s': 0.1, "
            "'history': [{'stage': 'close_context', 'elapsed_s': 0.1}]})); "
            "pathlib.Path(os.environ['TCG_SCRAPE_RESULT_FILE']).write_text("
            "json.dumps({'ok': True, 'items': [{'title': 'Saved Box', 'url': '/products/saved'}]})); "
            "time.sleep(30)"
        )
        stdout = io.StringIO()
        with patch.object(sys, "stdout", stdout):
            res = scraper._run_target_attempt_subprocess(
                {"id": "pokemon_online", "site": "laytongaming", "url": "https://laytongaming.com"},
                {},
                timeout_seconds=0.5,
                worker_args=["-c", script],
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["items"][0]["title"], "Saved Box")
        self.assertIn("[scrape-warn]", stdout.getvalue())
        self.assertIn("close_context", stdout.getvalue())

    def test_run_target_attempt_subprocess_logs_stage_diag_on_timeout(self) -> None:
        script = (
            "import json, os, pathlib, time; "
            "pathlib.Path(os.environ['TCG_SCRAPE_STAGE_FILE']).write_text("
            "json.dumps({'stage': 'goto', 'elapsed_s': 0.05, "
            "'history': [{'stage': 'goto', 'elapsed_s': 0.05}]})); "
            "time.sleep(30)"
        )
        stdout = io.StringIO()
        with patch.object(sys, "stdout", stdout):
            res = scraper._run_target_attempt_subprocess(
                {"id": "magic_online", "site": "laytongaming", "url": "https://laytongaming.com"},
                {},
                timeout_seconds=0.5,
                worker_args=["-c", script],
            )
        self.assertFalse(res["ok"])
        self.assertIn("stuck at stage: goto", res["error"])
        diag_lines = [line for line in stdout.getvalue().splitlines() if line.startswith("[scrape-diag]")]
        self.assertEqual(len(diag_lines), 1)
        payload = json.loads(diag_lines[0].split(": ", 1)[1])
        self.assertEqual(payload["stage"], "goto")
        self.assertEqual(payload["stage_history"], [{"stage": "goto", "elapsed_s": 0.05}])

    def test_targets_json_has_no_srsltid_tracking_params(self) -> None:
        targets_path = Path(__file__).resolve().parent.parent / "targets.json"
        raw = targets_path.read_text(encoding="utf-8")
        self.assertNotIn("srsltid=", raw)

    def _make_fake_http_opener(self, routes: Dict[str, Any]) -> Any:
        class _FakeResp:
            def __init__(self, payload: Any, status: int = 200) -> None:
                self._body = json.dumps(payload).encode("utf-8")
                self.status = status
                self.headers: Dict[str, str] = {}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        class _FakeOpener:
            def __init__(self) -> None:
                self.urls: List[str] = []

            def open(self, req: Any, timeout: float = 20.0) -> _FakeResp:
                self.urls.append(req.full_url)
                if req.full_url not in routes:
                    raise urllib.error.HTTPError(
                        req.full_url, 404, "Not Found", None, io.BytesIO(b"missing")  # type: ignore[arg-type]
                    )
                entry = routes[req.full_url]
                if isinstance(entry, Exception):
                    raise entry
                return _FakeResp(entry)

        return _FakeOpener()

    def test_shopify_http_paginates_dedupes_sorts_and_formats_metadata(self) -> None:
        base = "https://www.hobbiesville.com"
        page1_products = [
            {
                "handle": "rich-box",
                "title": "Rich   MTG Box",
                "created_at": "2026-12-20T12:00:00Z",
                "product_type": "Booster Box",
                "tags": ["Sealed", "Pre-Order"],
                "featured_image": "//cdn.shopify.com/rich.jpg",
                "variants": [
                    {"id": 111, "title": "Default Title", "price": "199.99", "available": False},
                    {"id": 222, "title": "Single Box", "price": "149.99", "compare_at_price": "179.99", "available": True},
                    {"id": 333, "title": "Case", "price": "800.00", "available": True},
                    {"id": 444, "title": "Bundle", "price": "200.00", "available": True},
                    {"id": 555, "title": "Mini", "price": "160.00", "available": True},
                    {"id": 666, "title": "Extra A", "price": "170.00", "available": True},
                    {"id": 777, "title": "Extra B", "price": "180.00", "available": True},
                    {"id": 888, "title": "single box", "price": "155.00", "available": True},
                ],
            },
            {
                "handle": "data-image-item",
                "title": "Data Image Item",
                "created_at": "2026-12-10T00:00:00Z",
                "images": [{"src": "data:image/png;base64,abc"}, {"src": "/fallback.png"}],
                "variants": [
                    {"id": 999, "title": "Box", "price": "45.50", "available": False},
                ],
            },
            *[
                {
                    "handle": f"filler-{i}",
                    "title": f"Filler {i}",
                    "created_at": "2026-11-01T00:00:00Z",
                    "featured_image": "/assets/filler.jpg",
                    "variants": [{"id": 1000 + i, "title": "Box", "price": "10.00", "available": True}],
                }
                for i in range(248)
            ],
        ]
        page2_products = [
            # Duplicate handle from page 1 should be skipped.
            {
                "handle": "RICH-BOX",
                "title": "Duplicate Rich Box",
                "created_at": "2026-12-30T00:00:00Z",
                "variants": [{"id": 1, "price": "1.00", "available": True}],
            },
            {
                "handle": "newest-item",
                "title": "Newest Sold Out",
                "created_at": "2026-12-25T00:00:00Z",
                "featured_image": "/assets/new.jpg",
                "variants": [{"id": 2000, "title": "Default Title", "price": "59.99", "available": False}],
            },
        ]
        routes = {
            f"{base}/cart.js?currency=USD": {"currency": "USD"},
            f"{base}/collections/mtg/products.json?limit=250&page=1&currency=USD": {"products": page1_products},
            f"{base}/collections/mtg/products.json?limit=250&page=2&currency=USD": {"products": page2_products},
        }
        opener = self._make_fake_http_opener(routes)
        res = scraper._scrape_shopify_http_target(
            {"id": "mtg_all", "site": "hobbiesville", "url": f"{base}/collections/mtg?sort_by=created-descending"},
            {"currency": "USD", "currency_prefix": "$", "max_pages": 40, "limit": 3},
            opener=opener,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "http")
        self.assertEqual(len(opener.urls), 3)
        items = res["items"]
        self.assertEqual(len(items), 3)

        # Sorted descending by created_at (duplicate handle from page 2 ignored).
        self.assertEqual(items[0]["title"], "Newest Sold Out")
        self.assertEqual(items[0]["url"], "/collections/mtg/products/newest-item")
        self.assertEqual(items[0]["price"], "$59.99")
        self.assertEqual(items[0]["compare_at_price"], "")
        self.assertEqual(items[0]["image_url"], f"{base}/assets/new.jpg")
        self.assertEqual(items[0]["variant_id"], "")
        self.assertEqual(items[0]["available_variants"], [])
        self.assertEqual(items[0]["availability"], "Sold Out")

        rich = items[1]
        self.assertEqual(rich["title"], "Rich MTG Box")
        self.assertEqual(rich["url"], "/collections/mtg/products/rich-box")
        self.assertEqual(rich["price"], "from $149.99")
        self.assertEqual(rich["compare_at_price"], "$179.99")
        self.assertEqual(rich["image_url"], "https://cdn.shopify.com/rich.jpg")
        self.assertEqual(rich["variant_id"], "222")
        self.assertEqual(rich["available_variants"], ["Single Box", "Case", "Bundle", "Mini", "Extra A"])
        self.assertEqual(rich["product_type"], "Booster Box")
        self.assertTrue(rich["is_preorder"])
        self.assertEqual(rich["availability"], "In Stock")

        data_item = items[2]
        self.assertEqual(data_item["image_url"], "")
        self.assertEqual(data_item["availability"], "Sold Out")

    def test_shopify_http_enforces_usd_currency_and_fails_loudly_on_mismatch(self) -> None:
        base = "https://www.hobbiesville.com"
        opener_cad = self._make_fake_http_opener(
            {f"{base}/cart.js?currency=USD": {"currency": "CAD"}}
        )
        res_cad = scraper._scrape_shopify_http_target(
            {"id": "mtg_all", "site": "hobbiesville", "url": f"{base}/collections/mtg"},
            {"currency": "USD", "currency_prefix": "$"},
            opener=opener_cad,
        )
        self.assertFalse(res_cad["ok"])
        self.assertFalse(res_cad["fallback"])
        self.assertIn("Expected currency USD, got CAD", res_cad["error"])

        jar = http.cookiejar.CookieJar()
        cookie = http.cookiejar.Cookie(
            version=0,
            name="cart_currency",
            value="CAD",
            port=None,
            port_specified=False,
            domain="www.hobbiesville.com",
            domain_specified=True,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        jar.set_cookie(cookie)
        opener_cookie = self._make_fake_http_opener(
            {
                f"{base}/cart.js?currency=USD": {"currency": "USD"},
                f"{base}/collections/mtg/products.json?limit=250&page=1&currency=USD": {
                    "products": [
                        {
                            "handle": "box",
                            "title": "Box",
                            "variants": [{"id": 1, "price": "10.00", "available": True}],
                        }
                    ]
                },
            }
        )
        res_cookie = scraper._scrape_shopify_http_target(
            {"id": "mtg_all", "site": "hobbiesville", "url": f"{base}/collections/mtg"},
            {"currency": "USD", "currency_prefix": "$"},
            opener=opener_cookie,
            cookie_jar=jar,
        )
        self.assertFalse(res_cookie["ok"])
        self.assertFalse(res_cookie["fallback"])
        self.assertIn("Expected currency USD, got CAD", res_cookie["error"])

    def test_shopify_http_fails_loudly_on_page_gt_1_error(self) -> None:
        base = "https://www.hobbiesville.com"
        page1 = [
            {
                "handle": f"item-{i}",
                "title": f"Item {i}",
                "variants": [{"id": i, "price": "10.00", "available": True}],
            }
            for i in range(250)
        ]
        page2_err = urllib.error.HTTPError(
            f"{base}/collections/mtg/products.json?limit=250&page=2&currency=USD",
            500,
            "Server Error",
            None,  # type: ignore[arg-type]
            io.BytesIO(b"boom"),
        )
        opener = self._make_fake_http_opener(
            {
                f"{base}/cart.js?currency=USD": {"currency": "USD"},
                f"{base}/collections/mtg/products.json?limit=250&page=1&currency=USD": {"products": page1},
                f"{base}/collections/mtg/products.json?limit=250&page=2&currency=USD": page2_err,
            }
        )
        res = scraper._scrape_shopify_http_target(
            {"id": "mtg_all", "site": "hobbiesville", "url": f"{base}/collections/mtg"},
            {"currency": "USD", "currency_prefix": "$"},
            opener=opener,
        )
        self.assertFalse(res["ok"])
        self.assertFalse(res["fallback"])
        self.assertIn("page 2 failed", res["error"])

        runner_calls = {"n": 0}

        def fake_runner(t_cfg: Dict[str, Any], s_cfg: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
            runner_calls["n"] += 1
            return {"ok": True, "items": [{"title": "Should not run", "url": "/products/x"}]}

        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {"hobbiesville": {"currency": "USD", "currency_prefix": "$"}},
            "targets": [{"id": "mtg_all", "site": "hobbiesville", "url": f"{base}/collections/mtg"}],
        }
        all_res = scraper.scrape_all_targets(
            cfg,
            attempt_runner=fake_runner,
            http_fetcher=lambda t_cfg, s_cfg: res,
        )
        self.assertFalse(all_res["targets"]["mtg_all"]["ok"])
        self.assertIn("page 2 failed", all_res["targets"]["mtg_all"]["error"])
        self.assertEqual(runner_calls["n"], 0)

    def test_scrape_all_targets_uses_http_fast_path_without_launching_playwright(self) -> None:
        runner_calls = {"n": 0}

        def fake_runner(t_cfg: Dict[str, Any], s_cfg: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
            runner_calls["n"] += 1
            return {"ok": True, "items": [{"title": "PW", "url": "/products/pw"}]}

        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {"hobbiesville": {"currency": "USD", "currency_prefix": "$"}},
            "targets": [
                {
                    "id": "mtg_all",
                    "site": "hobbiesville",
                    "url": "https://www.hobbiesville.com/collections/magic-the-gathering",
                }
            ],
        }
        stdout = io.StringIO()
        with patch.object(sys, "stdout", stdout):
            res = scraper.scrape_all_targets(
                cfg,
                attempt_runner=fake_runner,
                http_fetcher=lambda t_cfg, s_cfg: {
                    "ok": True,
                    "transport": "http",
                    "items": [{"title": "HTTP Box", "url": "/products/http-box"}],
                },
            )
        self.assertTrue(res["targets"]["mtg_all"]["ok"])
        self.assertEqual(res["targets"]["mtg_all"]["items"][0]["title"], "HTTP Box")
        self.assertEqual(runner_calls["n"], 0)
        self.assertIn("ok (http)", stdout.getvalue())

    def test_scrape_all_targets_falls_back_to_playwright_on_http_block(self) -> None:
        runner_calls = {"n": 0}

        def fake_runner(t_cfg: Dict[str, Any], s_cfg: Dict[str, Any], timeout_s: float) -> Dict[str, Any]:
            runner_calls["n"] += 1
            return {"ok": True, "items": [{"title": "PW Box", "url": "/products/pw-box"}]}

        cfg = {
            "max_retries": 1,
            "retry_wait_seconds": 0,
            "sites": {"laytongaming": {"currency": "USD", "currency_prefix": "$"}},
            "targets": [
                {
                    "id": "pokemon_online",
                    "site": "laytongaming",
                    "url": "https://laytongaming.com/collections/pokemon-online",
                }
            ],
        }
        stdout = io.StringIO()
        with patch.object(sys, "stdout", stdout):
            res = scraper.scrape_all_targets(
                cfg,
                attempt_runner=fake_runner,
                http_fetcher=lambda t_cfg, s_cfg: {
                    "ok": False,
                    "fallback": True,
                    "error": "Shopify products.json page 1 failed: HTTP 403",
                },
            )
        self.assertTrue(res["targets"]["pokemon_online"]["ok"])
        self.assertEqual(res["targets"]["pokemon_online"]["items"][0]["title"], "PW Box")
        self.assertEqual(runner_calls["n"], 1)
        out = stdout.getvalue()
        self.assertIn("[scrape-http] pokemon_online:", out)
        self.assertIn("ok (playwright-fallback)", out)

    def test_filter_scraped_items_keeps_sealed_mtg_and_excludes_dnd_and_accessories(self) -> None:
        targets_cfg = json.loads((Path(__file__).resolve().parent.parent / "targets.json").read_text(encoding="utf-8"))
        wotc = next(t for t in targets_cfg["targets"] if t["id"] == "wotc_mtg")
        filters = wotc["filters"]

        items = [
            {
                "title": "(Early Access) MTG X Star Wars Booster Box + Collector Booster Box (Pre Order)",
                "url": "/collections/wizards-of-the-coast/products/early-access-mtg-x-star-wars-booster-box-collector-booster-box-pre-order",
                "product_type": "",
                "tags": ["*Show_Pre Orders", "Brands:Wizards Of The Coast", "Categories:Trading Cards", "Type:Booster Box"],
            },
            {
                "title": "Secret Lair Drop Series - Secret Lair x Stardew Valley: Welcome to Stardew Valley (Non-Foil)",
                "url": "/collections/wizards-of-the-coast/products/secret-lair-stardew-valley",
                "product_type": "Collection Box",
                "tags": ["Brands:Wizards Of The Coast", "Categories:Trading Cards"],
            },
            {
                "title": "Innistrad: Crimson Vow - Prerelease Pack - Innistrad: Crimson Vow (VOW)",
                "url": "/collections/wizards-of-the-coast/products/innistrad-crimson-vow-prerelease-pack",
                "product_type": "Prerelease Kit",
                "tags": ["Type:Prerelease Kit"],
            },
            {
                "title": "MTG - Dungeons & Dragons: Adventures in the Forgotten Realms - Prerelease Kit",
                "url": "/collections/wizards-of-the-coast/products/mtg-afr-prerelease",
                "product_type": "Prerelease Kit",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "MTG - Secrets of Strixhaven - Commander Deck - Lorehold Spirit",
                "url": "/collections/wizards-of-the-coast/products/mtg-lorehold-spirit",
                "product_type": "Deck Box",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "D&D: 5E - Arcana Unleashed: Deadfall - Reg. Cover (HC)",
                "url": "/collections/wizards-of-the-coast/products/dd-5e-arcana",
                "product_type": "Books",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Dungeons & Dragons - 5th Edition 2024 - Reference Cards - Magic Items: Rare & Very Rare",
                "url": "/collections/wizards-of-the-coast/products/dd-magic-items",
                "product_type": "Role Playing Game",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Dungeons & Dragons World Of Warcraft Minis Horde Pack",
                "url": "/collections/wizards-of-the-coast/products/dd-minis",
                "product_type": "Miniature",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Dungeons & Dragons: Bedlam in Neverwinter",
                "url": "/collections/wizards-of-the-coast/products/dd-bedlam",
                "product_type": "Board Games",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Dungeons & Dragons - Frostmaiden's Aurora Advent Calendar 2025",
                "url": "/collections/wizards-of-the-coast/products/dd-dice",
                "product_type": "Dice",
                "tags": ["Categories:Supplies"],
            },
            {
                "title": "Prismari Command (Extended Art)(Foil)",
                "url": "/collections/wizards-of-the-coast/products/copy-of-single",
                "product_type": "Single",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": 'MTG - Fleece Throw Blanket - 45"X60" Liliana of The veil',
                "url": "/collections/wizards-of-the-coast/products/mtg-blanket",
                "product_type": "Homeware",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Magic: The Gathering Jace, the Mind Sculptor Tin Lunch Box",
                "url": "/collections/wizards-of-the-coast/products/mtg-tin",
                "product_type": "Tin",
                "tags": ["Brands:Wizards Of The Coast"],
            },
            {
                "title": "Ultra Pro - Playmat - MTG Return to Tarkir - 8ft Table",
                "url": "/collections/wizards-of-the-coast/products/mtg-playmat",
                "product_type": "Playmat",
                "tags": ["Brands:Wizards Of The Coast"],
            },
        ]

        kept = scraper._filter_scraped_items(items, filters)
        kept_titles = [row["title"] for row in kept]
        self.assertEqual(
            kept_titles,
            [
                "(Early Access) MTG X Star Wars Booster Box + Collector Booster Box (Pre Order)",
                "Secret Lair Drop Series - Secret Lair x Stardew Valley: Welcome to Stardew Valley (Non-Foil)",
                "Innistrad: Crimson Vow - Prerelease Pack - Innistrad: Crimson Vow (VOW)",
                "MTG - Dungeons & Dragons: Adventures in the Forgotten Realms - Prerelease Kit",
                "MTG - Secrets of Strixhaven - Commander Deck - Lorehold Spirit",
            ],
        )

    def test_shopify_http_filters_pacing_and_429_retry(self) -> None:
        base = "https://www.hobbiesville.com"
        attempts: Dict[str, int] = {}
        sleeps: List[float] = []

        class _FakeResp:
            def __init__(self, payload: Any) -> None:
                self._body = json.dumps(payload).encode("utf-8")
                self.status = 200
                self.headers: Dict[str, str] = {}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        page1_url = f"{base}/collections/wotc/products.json?limit=250&page=1&currency=USD"
        cart_url = f"{base}/cart.js?currency=USD"

        class _RateLimitedOpener:
            def __init__(self) -> None:
                self.urls: List[str] = []

            def open(self, req: Any, timeout: float = 20.0) -> _FakeResp:
                url = req.full_url
                self.urls.append(url)
                attempts[url] = attempts.get(url, 0) + 1
                if url == cart_url:
                    return _FakeResp({"currency": "USD"})
                if url == page1_url and attempts[url] == 1:
                    raise urllib.error.HTTPError(
                        url,
                        429,
                        "Too Many Requests",
                        {"Retry-After": "10"},  # type: ignore[arg-type]
                        io.BytesIO(b"rate limited"),
                    )
                return _FakeResp(
                    {
                        "products": [
                            {
                                "handle": "mtg-box",
                                "title": "MTG Box",
                                "product_type": "Booster Box",
                                "tags": ["Brands:Wizards Of The Coast"],
                                "variants": [{"id": 1, "price": "100.00", "available": True}],
                            },
                            {
                                "handle": "dd-book",
                                "title": "D&D Book",
                                "product_type": "Books",
                                "tags": ["Brands:Wizards Of The Coast"],
                                "variants": [{"id": 2, "price": "40.00", "available": True}],
                            },
                        ]
                    }
                )

        opener = _RateLimitedOpener()
        res = scraper._scrape_shopify_http_target(
            {
                "id": "wotc_mtg",
                "site": "hobbiesville",
                "url": f"{base}/collections/wotc",
                "filters": {"include_keywords": ["mtg"], "exclude_product_types": ["Books"]},
            },
            {"currency": "USD", "currency_prefix": "$", "request_delay_seconds": 1.2},
            opener=opener,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["cart_initialized"])
        self.assertEqual([it["title"] for it in res["items"]], ["MTG Box"])
        self.assertEqual(res["items"][0]["tags"], ["Brands:Wizards Of The Coast"])
        # 1.2s pacing after /cart.js, then 5.0s clamped Retry-After on HTTP 429.
        self.assertEqual(sleeps, [1.2, 5.0])
        self.assertEqual(attempts[page1_url], 2)

        # Filtering everything out fails loudly instead of returning ok with 0 items.
        res_empty = scraper._scrape_shopify_http_target(
            {
                "id": "wotc_mtg",
                "site": "hobbiesville",
                "url": f"{base}/collections/wotc",
                "filters": {"include_keywords": ["nonexistent"]},
            },
            {"currency": "USD", "currency_prefix": "$", "request_delay_seconds": 0},
            opener=opener,
            skip_cart_init=True,
            sleep_fn=sleeps.append,
        )
        self.assertFalse(res_empty["ok"])
        self.assertFalse(res_empty["fallback"])
        self.assertIn("0 items after filtering", res_empty["error"])

    def test_scrape_all_targets_reuses_http_session_and_paces_same_host(self) -> None:
        base = "https://www.hobbiesville.com"
        requested_urls: List[str] = []
        sleeps: List[float] = []
        seen_openers: List[int] = []

        class _FakeResp:
            def __init__(self, payload: Any) -> None:
                self._body = json.dumps(payload).encode("utf-8")
                self.status = 200
                self.headers: Dict[str, str] = {}

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        class _FakeOpener:
            def open(self, req: Any, timeout: float = 20.0) -> _FakeResp:
                seen_openers.append(id(self))
                requested_urls.append(req.full_url)
                if "/cart.js" in req.full_url:
                    return _FakeResp({"currency": "USD"})
                return _FakeResp(
                    {
                        "products": [
                            {
                                "handle": "box",
                                "title": "MTG Box",
                                "variants": [{"id": 1, "price": "50.00", "available": True}],
                            }
                        ]
                    }
                )

        cfg = {
            "max_retries": 0,
            "retry_wait_seconds": 0,
            "sites": {
                "hobbiesville": {
                    "currency": "USD",
                    "currency_prefix": "$",
                    "request_delay_seconds": 1.2,
                }
            },
            "targets": [
                {"id": "t1", "site": "hobbiesville", "url": f"{base}/collections/one"},
                {"id": "t2", "site": "hobbiesville", "url": f"{base}/collections/two"},
            ],
        }
        with (
            patch.object(scraper.urllib.request, "build_opener", return_value=_FakeOpener()) as build_mock,
            patch.object(sys, "stdout", io.StringIO()),
        ):
            res = scraper.scrape_all_targets(cfg, sleep_fn=sleeps.append)

        self.assertTrue(res["targets"]["t1"]["ok"])
        self.assertTrue(res["targets"]["t2"]["ok"])
        self.assertEqual(build_mock.call_count, 1)
        self.assertEqual(len(set(seen_openers)), 1)
        self.assertEqual(sum("/cart.js" in u for u in requested_urls), 1)
        # 1.2s between /cart.js and t1 page 1, plus 1.2s before t2.
        self.assertEqual(sleeps, [1.2, 1.2])

    def test_playwright_path_applies_target_filters(self) -> None:
        class _FilterPage(_FakePage):
            def evaluate(self, script: str, arg: Any = None) -> Any:
                if script == scraper._DIAG_JS:
                    return {"selector_total": 2, "selector_visible": 2, "body_snippet": ""}
                return [
                    {"title": "MTG Box", "url": "/products/mtg-box", "product_type": "Booster Box", "tags": ["MTG"]},
                    {"title": "D&D Book", "url": "/products/dd-book", "product_type": "Books", "tags": ["D&D"]},
                ]

        class _FilterContext(_FakeContext):
            def new_page(self) -> _FilterPage:
                p = _FilterPage()
                self.pages.append(p)
                return p

        ctx = _FilterContext()
        res = scraper._scrape_single_target(
            context=ctx,
            target_cfg={
                "id": "wotc_mtg",
                "site": "hobbiesville",
                "url": "https://www.hobbiesville.com/collections/wizards-of-the-coast",
                "filters": {"include_keywords": ["mtg"], "exclude_product_types": ["Books"]},
            },
            site_cfg={"currency": "USD"},
            extractor=lambda page, cfg: page.evaluate("fake", cfg),
            max_retries=0,
            retry_wait_seconds=0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual([item["title"] for item in res["items"]], ["MTG Box"])

        # Filtered to empty fails loudly on Playwright path too.
        with patch.object(sys, "stdout", io.StringIO()):
            res_empty = scraper._scrape_single_target(
                context=ctx,
                target_cfg={
                    "id": "wotc_mtg",
                    "site": "hobbiesville",
                    "url": "https://www.hobbiesville.com/collections/wizards-of-the-coast",
                    "filters": {"include_keywords": ["no-match"]},
                },
                site_cfg={"currency": "USD"},
                extractor=lambda page, cfg: page.evaluate("fake", cfg),
                max_retries=0,
                retry_wait_seconds=0,
            )
        self.assertFalse(res_empty["ok"])
        self.assertIn("0 items after filtering", res_empty["error"])

    def test_targets_json_shadow_test_configuration(self) -> None:
        targets_cfg = json.loads((Path(__file__).resolve().parent.parent / "targets.json").read_text(encoding="utf-8"))
        self.assertEqual(targets_cfg["sites"]["hobbiesville"]["request_delay_seconds"], 1.2)
        by_id = {t["id"]: t for t in targets_cfg["targets"]}
        expected_ids = {
            "mtg_all",
            "mtg_booster_boxes",
            "mtg_collection_boxes",
            "magic_online",
            "pokemon_online",
            "mtg_pre_orders",
            "wotc_mtg",
        }
        self.assertEqual(set(by_id.keys()), expected_ids)
        self.assertIsNot(by_id["pokemon_online"].get("enabled"), False)
        self.assertIsNot(by_id["mtg_pre_orders"].get("notify"), False)
        self.assertIs(by_id["wotc_mtg"].get("notify"), False)
        self.assertIn("filters", by_id["wotc_mtg"])
        self.assertNotIn("Deck Box", by_id["wotc_mtg"]["filters"]["exclude_product_types"])


if __name__ == "__main__":
    unittest.main()
