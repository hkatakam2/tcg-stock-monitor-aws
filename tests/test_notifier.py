"""Unit tests for src/notifier.py."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import notifier  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, status: int = 204) -> None:
        self.status = status

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class NotifierTests(unittest.TestCase):
    def test_quiet_and_transient_errors_return_none(self) -> None:
        self.assertIsNone(
            notifier.build_discord_payload(
                {"alerts": {"restocks": [], "new_in_stock": [], "new_other": []}, "errors": []}
            )
        )
        self.assertIsNone(
            notifier.build_discord_payload(
                {
                    "alerts": {
                        "restocks": [],
                        "new_in_stock": [],
                        "new_other": [{"site": "hobbiesville", "handle": "oos", "title": "OOS Box"}],
                    },
                    "errors": [],
                }
            )
        )
        for count in (1, 2, 4):
            self.assertIsNone(
                notifier.build_discord_payload(
                    {
                        "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                        "errors": [{"target_id": "mtg_all", "consecutive_errors": count}],
                    }
                )
            )

    def test_rich_stock_cards_include_links_metadata_and_safe_urls(self) -> None:
        diff = {
            "run_at": "2026-12-23T16:00:00Z",
            "alerts": {
                "restocks": [
                    {
                        "target_id": "mtg_all",
                        "target_name": "Hobbiesville — MTG (All)",
                        "target_url": "https://www.hobbiesville.com/collections/magic-the-gathering",
                        "site": "hobbiesville",
                        "handle": "foundations-collector",
                        "title": "MTG Foundations Collector Box",
                        "url": "https://www.hobbiesville.com/products/foundations-collector",
                        "price": "CA$289.99",
                        "previous_price": "CA$269.99",
                        "image_url": "https://cdn.shopify.com/box.jpg",
                        "variant_id": "41234567890123",
                        "available_variants": ["Booster Box", "Case of 6", "Bundle", "Extra"],
                    },
                    {
                        "target_id": "mtg_booster_boxes",
                        "target_name": "Hobbiesville — MTG Booster Boxes",
                        "target_url": "https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes",
                        "site": "hobbiesville",
                        "handle": "foundations-collector",
                        "title": "MTG Foundations Collector Box",
                        "url": "https://www.hobbiesville.com/products/foundations-collector",
                        "price": "CA$289.99",
                    },
                ],
                "new_in_stock": [
                    {
                        "target_id": "mtg_booster_boxes",
                        "target_name": "Hobbiesville — MTG Booster Boxes",
                        "target_url": "https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes",
                        "site": "hobbiesville",
                        "handle": "foundations-collector",
                        "title": "Duplicate In New",
                        "url": "https://www.hobbiesville.com/products/foundations-collector",
                        "price": "CA$289.99",
                    },
                    {
                        "target_id": "pokemon_online",
                        "target_name": "Layton Gaming — Pokémon Online",
                        "target_url": "https://laytongaming.com/collections/pokemon-online",
                        "site": "laytongaming",
                        "handle": "prismatic-box",
                        "title": "Pokemon Prismatic Box",
                        "url": "https://laytongaming.com/products/prismatic-box",
                        "price": "$149.99",
                        "compare_at_price": "$169.99",
                        "image_url": "javascript:alert(1)",
                        "variant_id": "not-digits",
                        "product_type": "Booster Box",
                        "is_preorder": True,
                    },
                ],
                "new_other": [],
            },
            "errors": [],
        }

        payloads = notifier.build_stock_discord_messages(diff)
        self.assertEqual(len(payloads), 1)
        msg = payloads[0]
        self.assertIn("1 Restock, 1 New In-Stock", msg["content"])
        self.assertIn("Hobbiesville & Layton Gaming", msg["content"])
        self.assertEqual(len(msg["embeds"]), 2)

        restock_embed = msg["embeds"][0]
        self.assertEqual(restock_embed["color"], notifier.COLOR_RESTOCK)
        self.assertEqual(
            restock_embed["author"]["name"],
            "🟢 RESTOCK • Hobbiesville — MTG Booster Boxes",
        )
        self.assertEqual(
            restock_embed["author"]["url"],
            "https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes",
        )
        self.assertEqual(restock_embed["thumbnail"]["url"], "https://cdn.shopify.com/box.jpg")
        fields = {f["name"]: f["value"] for f in restock_embed["fields"]}
        self.assertIn("**CA$289.99** (prev CA$269.99)", fields["Price"])
        self.assertEqual(fields["Status"], "In Stock (Restocked)")
        self.assertIn("(+1 more)", fields["Variants"])
        self.assertIn("[Open Product Page](https://www.hobbiesville.com/products/foundations-collector)", restock_embed["description"])
        self.assertIn("[Add to Cart](https://www.hobbiesville.com/cart/41234567890123:1)", restock_embed["description"])
        self.assertIn("[View Collection](https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes)", restock_embed["description"])

        new_embed = msg["embeds"][1]
        self.assertEqual(new_embed["color"], notifier.COLOR_NEW_STOCK)
        self.assertNotIn("thumbnail", new_embed)
        self.assertNotIn("/cart/", new_embed["description"])
        new_fields = {f["name"]: f["value"] for f in new_embed["fields"]}
        self.assertIn("**$149.99** ~~$169.99~~", new_fields["Price"])
        self.assertEqual(new_fields["Status"], "Pre-Order (New)")
        self.assertEqual(new_fields["Category"], "Booster Box")

    def test_chunks_over_10_and_caps_over_20_items(self) -> None:
        many_new = [
            {
                "target_id": "magic_online",
                "target_name": "Layton Gaming — Magic Online",
                "target_url": "https://laytongaming.com/collections/magic-online",
                "site": "laytongaming",
                "handle": f"item-{i}",
                "title": f"Very Long Product Title Number {i} Collector Booster Box Edition",
                "price": "$199.99",
                "url": f"https://laytongaming.com/products/item-{i}",
                "image_url": f"https://cdn.shopify.com/item-{i}.jpg",
            }
            for i in range(25)
        ]
        payloads = notifier.build_stock_discord_messages(
            {
                "run_at": "2026-12-23T16:00:00Z",
                "alerts": {"restocks": [], "new_in_stock": many_new, "new_other": []},
                "errors": [],
            }
        )
        self.assertGreaterEqual(len(payloads), 2)
        total_embeds = 0
        for p in payloads:
            self.assertLessEqual(len(p["embeds"]), notifier.DISCORD_MAX_EMBEDS)
            char_sum = sum(notifier._embed_char_count(e) for e in p["embeds"])
            self.assertLessEqual(char_sum, notifier.DISCORD_SAFE_EMBED_CHARS)
            total_embeds += len(p["embeds"])
        self.assertEqual(total_embeds, notifier.MAX_STOCK_CARDS)
        self.assertIn("Part 1/", payloads[0]["content"])
        self.assertIn("Part 2/", payloads[1]["content"])
        last_embed = payloads[-1]["embeds"][-1]
        self.assertIn("and 6 more", last_embed["title"])
        self.assertIn("Layton Gaming — Magic Online", last_embed["description"])

    def test_error_threshold_immediate_and_repeat_interval(self) -> None:
        immediate = notifier.build_error_discord_payload(
            {
                "run_at": "2026-12-23T16:00:00Z",
                "summary": {"total_targets": 5, "succeeded": 4, "errored": 1},
                "errors": [
                    {
                        "target_id": "mtg_all",
                        "target_name": "Hobbiesville — MTG (All)",
                        "target_url": "https://www.hobbiesville.com/collections/magic-the-gathering",
                        "consecutive_errors": 1,
                        "error": "Timeout after 2 attempt(s)",
                    }
                ],
            },
            error_threshold=1,
            error_repeat_interval=6,
            duration_seconds=12.3,
        )
        self.assertIsNotNone(immediate)
        assert immediate is not None
        self.assertIn("1/5 target(s) failed", immediate["content"])
        embed = immediate["embeds"][0]
        self.assertEqual(embed["title"], "TCG Monitor — Scraper Error")
        self.assertEqual(embed["color"], notifier.COLOR_ERROR)
        self.assertIn("4/5 targets succeeded • 1 failed • 12.3s", embed["description"])
        self.assertIn("(1x)", embed["fields"][0]["value"])

        for count in (3, 27):
            payload = notifier.build_error_discord_payload(
                {
                    "run_at": "2026-12-23T16:00:00Z",
                    "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                    "errors": [
                        {
                            "target_id": "mtg_all",
                            "target_name": "Hobbiesville — MTG (All)",
                            "consecutive_errors": count,
                            "error": "Timeout",
                        }
                    ],
                },
                error_threshold=3,
                error_repeat_interval=24,
            )
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertIn(f"({count}x)", payload["embeds"][0]["fields"][0]["value"])

    def test_heartbeat_states(self) -> None:
        quiet = notifier.build_heartbeat_discord_payload(
            {
                "run_at": "2026-12-23T16:00:00Z",
                "summary": {"total_targets": 2, "succeeded": 2, "errored": 0, "initialized": 0},
                "targets": {
                    "mtg_all": {
                        "target_name": "Hobbiesville — MTG (All)",
                        "ok": True,
                        "initialized": False,
                        "scraped_count": 30,
                        "counts": {"in_stock": 12, "out_of_stock": 18, "unknown": 0},
                    },
                    "magic_online": {
                        "target_name": "Layton Gaming — Magic Online",
                        "ok": True,
                        "initialized": False,
                        "scraped_count": 24,
                        "counts": {"in_stock": 10, "out_of_stock": 14, "unknown": 0},
                    },
                },
                "errors": [],
            },
            duration_seconds=18.5,
        )
        self.assertIn("TCG Monitor OK", quiet["content"])
        self.assertEqual(quiet["embeds"][0]["color"], notifier.COLOR_HEARTBEAT)
        self.assertIn("18.5s", quiet["embeds"][0]["description"])
        self.assertIn("30 scanned (12 in stock, 18 sold out)", quiet["embeds"][0]["fields"][0]["value"])

        init_hb = notifier.build_heartbeat_discord_payload(
            {
                "summary": {"total_targets": 1, "succeeded": 1, "errored": 0, "initialized": 1},
                "targets": {
                    "mtg_all": {
                        "target_name": "Hobbiesville — MTG (All)",
                        "ok": True,
                        "initialized": True,
                        "scraped_count": 30,
                        "counts": {"in_stock": 5, "out_of_stock": 25, "unknown": 0},
                    }
                },
                "errors": [],
            }
        )
        self.assertIn("Initialized", init_hb["content"])
        self.assertEqual(init_hb["embeds"][0]["title"], "Baseline Initialized")

        partial = notifier.build_heartbeat_discord_payload(
            {
                "summary": {"total_targets": 2, "succeeded": 1, "errored": 1, "initialized": 0},
                "targets": {
                    "mtg_all": {
                        "target_name": "Hobbiesville — MTG (All)",
                        "ok": True,
                        "scraped_count": 30,
                        "counts": {"in_stock": 5, "out_of_stock": 25, "unknown": 0},
                    },
                    "magic_online": {
                        "target_name": "Layton Gaming — Magic Online",
                        "ok": False,
                        "error": "HTTP 503",
                        "consecutive_errors": 2,
                    },
                },
                "errors": [{"target_id": "magic_online", "consecutive_errors": 2, "error": "HTTP 503"}],
            }
        )
        self.assertIn("ongoing error(s)", partial["content"])
        self.assertIn("HTTP 503 (2x)", partial["embeds"][0]["fields"][0]["value"])

    def test_crash_and_sample_builders(self) -> None:
        crash = notifier.build_crash_discord_payload("RuntimeError: boom", run_at="2026-12-23T16:00:00Z")
        self.assertIn("Crashed", crash["content"])
        self.assertEqual(crash["embeds"][0]["color"], notifier.COLOR_ERROR)
        self.assertIn("RuntimeError: boom", crash["embeds"][0]["description"])

        cfg = {
            "targets": [
                {
                    "id": "mtg_booster_boxes",
                    "site": "hobbiesville",
                    "name": "Hobbiesville — MTG Booster Boxes",
                    "url": "https://www.hobbiesville.com/collections/magic-the-gathering-booster-boxes",
                },
                {
                    "id": "pokemon_online",
                    "site": "laytongaming",
                    "name": "Layton Gaming — Pokémon Online",
                    "url": "https://laytongaming.com/collections/pokemon-online",
                },
            ]
        }
        samples = notifier.build_sample_discord_messages("all", config=cfg)
        self.assertEqual(len(samples["stock"]), 1)
        self.assertEqual(len(samples["ops"]), 2)
        self.assertIn("[SAMPLE]", samples["stock"][0]["content"])
        self.assertIn("box-art thumbnail", samples["stock"][0]["embeds"][0]["footer"]["text"])
        self.assertIn("/cart/41234567890123:1", samples["stock"][0]["embeds"][0]["description"])
        self.assertIn("[SAMPLE]", samples["ops"][0]["content"])
        self.assertIn("[SAMPLE]", samples["ops"][1]["content"])

        with self.assertRaises(ValueError):
            notifier.build_sample_discord_messages("bogus")

    def test_send_discord_webhook_and_messages(self) -> None:
        captured_req = {}

        def fake_urlopen(req, timeout=10):
            captured_req["url"] = req.full_url
            captured_req["ua"] = req.get_header("User-agent")
            captured_req["ct"] = req.get_header("Content-type")
            captured_req["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse(status=204)

        with patch("src.notifier.urllib.request.urlopen", side_effect=fake_urlopen):
            res = notifier.send_discord_webhook("https://discord.com/api/webhooks/1/abc", {"embeds": []})
        self.assertTrue(res["sent"])
        self.assertEqual(res["status"], 204)
        self.assertEqual(captured_req["ua"], notifier.USER_AGENT)
        self.assertEqual(captured_req["ct"], "application/json")

        err = urllib.error.HTTPError(
            url="https://discord.com/api/webhooks/1/abc",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"blocked"),
        )
        with patch("src.notifier.urllib.request.urlopen", side_effect=err):
            res = notifier.send_discord_webhook("https://discord.com/api/webhooks/1/abc", {"embeds": []})
        self.assertFalse(res["sent"])
        self.assertEqual(res["status"], 403)
        self.assertIn("blocked", res["error"])

        calls = []

        def fake_send(url: str, payload: dict) -> dict:
            calls.append((url, payload))
            return {"sent": True, "status": 204}

        with patch("src.notifier.time.sleep") as sleep_mock:
            multi = notifier.send_discord_messages(
                "https://discord.com/api/webhooks/1/abc",
                [{"content": "1"}, {"content": "2"}],
                send_fn=fake_send,
                pause_seconds=0.1,
            )
        self.assertTrue(multi["sent"])
        self.assertEqual(multi["messages_sent"], 2)
        self.assertEqual(len(calls), 2)
        sleep_mock.assert_called_once_with(0.1)

    def test_shadow_alerts_ignored_and_do_not_overwrite_live(self) -> None:
        shadow_only = {
            "run_at": "2026-12-27T20:00:00Z",
            "alerts": {
                "restocks": [
                    {
                        "target_id": "wotc_mtg",
                        "target_name": "Hobbiesville — WotC MTG (Shadow)",
                        "site": "hobbiesville",
                        "handle": "secret-lair-dune",
                        "title": "MTG X Secret Lair x Dune",
                        "notify": False,
                    }
                ],
                "new_in_stock": [
                    {
                        "target_id": "wotc_mtg",
                        "target_name": "Hobbiesville — WotC MTG (Shadow)",
                        "site": "hobbiesville",
                        "handle": "early-access-sw",
                        "title": "(Early Access) MTG x Star Wars",
                        "notify": False,
                    }
                ],
                "new_other": [],
            },
            "errors": [],
        }
        self.assertEqual(notifier.build_stock_discord_messages(shadow_only), [])

        mixed = {
            "run_at": "2026-12-27T20:00:00Z",
            "alerts": {
                "restocks": [
                    {
                        "target_id": "wotc_mtg",
                        "target_name": "Hobbiesville — WotC MTG (Shadow)",
                        "site": "hobbiesville",
                        "handle": "shared-box",
                        "title": "Shadow Title Should Not Win",
                        "price": "$999.99",
                        "notify": False,
                    },
                    {
                        "target_id": "mtg_pre_orders",
                        "target_name": "Hobbiesville — MTG Pre-Orders",
                        "target_url": "https://www.hobbiesville.com/collections/magic-the-gathering-pre-orders",
                        "site": "hobbiesville",
                        "handle": "shared-box",
                        "title": "Shared MTG Box",
                        "price": "$199.99",
                        "url": "https://www.hobbiesville.com/collections/magic-the-gathering-pre-orders/products/shared-box",
                    },
                ],
                "new_in_stock": [],
                "new_other": [],
            },
            "errors": [],
        }
        payloads = notifier.build_stock_discord_messages(mixed)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(len(payloads[0]["embeds"]), 1)
        embed = payloads[0]["embeds"][0]
        self.assertEqual(embed["title"], "Shared MTG Box")
        self.assertIn("Hobbiesville — MTG Pre-Orders", embed["author"]["name"])
        self.assertNotIn("Shadow", embed["author"]["name"])


if __name__ == "__main__":
    unittest.main()
