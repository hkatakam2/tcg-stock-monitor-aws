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

    def test_persistent_error_and_repeat_interval(self) -> None:
        for count in (3, 27):
            payload = notifier.build_discord_payload(
                {
                    "run_at": "2026-12-22T20:00:00Z",
                    "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                    "errors": [
                        {
                            "target_id": "mtg_all",
                            "target_name": "Hobbiesville — MTG (All)",
                            "consecutive_errors": count,
                            "error": "Timeout",
                        }
                    ],
                }
            )
            self.assertIsNotNone(payload)
            assert payload is not None
            embed = payload["embeds"][0]
            self.assertEqual(embed["title"], "TCG Monitor Error")
            self.assertEqual(embed["color"], notifier.COLOR_ERROR)
            self.assertIn(f"({count}x)", embed["fields"][0]["value"])

    def test_dedupes_by_site_and_handle_and_truncates(self) -> None:
        many_new = [
            {
                "target_id": "magic_online",
                "site": "laytongaming",
                "handle": f"item-{i}",
                "title": f"Very Long Product Title Number {i} Booster Box Edition",
                "price": "$199.99",
                "url": f"https://laytongaming.com/products/item-{i}",
            }
            for i in range(25)
        ]
        payload = notifier.build_discord_payload(
            {
                "run_at": "2026-12-22T20:00:00Z",
                "alerts": {
                    "restocks": [
                        {
                            "target_id": "mtg_all",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                        {
                            "target_id": "mtg_booster_boxes",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                    ],
                    "new_in_stock": [
                        {
                            "target_id": "mtg_collection_boxes",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                        *many_new,
                    ],
                    "new_other": [],
                },
                "errors": [],
            }
        )
        self.assertIsNotNone(payload)
        assert payload is not None
        fields = payload["embeds"][0]["fields"]
        self.assertEqual(fields[0]["name"], "Restocks (1)")
        self.assertEqual(fields[1]["name"], "New In-Stock (25)")
        self.assertLessEqual(len(fields[1]["value"]), notifier.DISCORD_FIELD_LIMIT)
        self.assertIn("...and", fields[1]["value"])

    def test_send_discord_webhook_sets_user_agent_and_handles_http_error(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
