"""End-to-end unit tests for src/handler.py using an in-memory fake S3 client."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, List
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import handler  # noqa: E402


class _FakeNotFoundError(Exception):
    def __init__(self) -> None:
        super().__init__("NoSuchKey")
        self.response = {
            "Error": {"Code": "NoSuchKey"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: Dict[str, bytes] = {}

    def get_object(self, Bucket: str, Key: str) -> Dict[str, Any]:
        full = f"{Bucket}/{Key}"
        if full not in self.objects:
            raise _FakeNotFoundError()
        return {"Body": io.BytesIO(self.objects[full])}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "") -> Dict[str, Any]:
        full = f"{Bucket}/{Key}"
        self.objects[full] = Body
        return {"ETag": "fake"}


class HandlerTests(unittest.TestCase):
    def _write_config(self, tmpdir: str) -> Path:
        cfg_dir = Path(tmpdir)
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "targets.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "retry_wait_seconds": 0,
                    "max_retries": 0,
                    "health_file": "run_health.json",
                    "sites": {"hobbiesville": {"base_url": "https://www.hobbiesville.com"}},
                    "targets": [
                        {
                            "id": "mtg_all",
                            "site": "hobbiesville",
                            "name": "Hobbiesville — MTG (All)",
                            "state_file": "baselines/hobbiesville-mtg-all.json",
                            "url": "https://www.hobbiesville.com/collections/magic-the-gathering",
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return cfg_path

    def test_seed_then_restock_then_dry_run(self) -> None:
        s3 = _FakeS3Client()
        store = handler.S3StateStore(bucket="test-bucket", prefix="prod", s3_client=s3)
        sent_notifications: List[Dict[str, Any]] = []

        def fake_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            sent_notifications.append({"url": url, "payload": payload})
            return {"sent": True, "status": 204}

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = self._write_config(tmpdir)

            # 1. First run: seeds baseline silently and uploads to S3.
            first_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Booster Box",
                                "url": "https://www.hobbiesville.com/products/booster-box",
                                "price": "$120.00",
                                "availability": "Sold Out",
                            }
                        ],
                    }
                }
            }
            res1 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: first_scrape,
                notify_fn=fake_notify,
            )
            self.assertEqual(res1["summary"]["initialized"], 1)
            self.assertTrue(res1["targets"]["mtg_all"]["initialized"])
            self.assertEqual(res1["alerts"], {"restocks": [], "new_in_stock": [], "new_other": []})
            self.assertEqual(res1["notification"]["sent"], False)
            self.assertEqual(sent_notifications, [])
            self.assertIn("test-bucket/prod/baselines/hobbiesville-mtg-all.json", s3.objects)
            self.assertIn("test-bucket/prod/run_health.json", s3.objects)

            # 2. Second run: restock triggers Discord alert and updates S3.
            second_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Booster Box",
                                "url": "https://www.hobbiesville.com/products/booster-box",
                                "price": "$125.00",
                                "availability": "In Stock",
                            }
                        ],
                    }
                }
            }
            res2 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: second_scrape,
                notify_fn=fake_notify,
            )
            self.assertEqual(res2["summary"]["restock_count"], 1)
            self.assertEqual(len(res2["alerts"]["restocks"]), 1)
            self.assertEqual(res2["alerts"]["restocks"][0]["title"], "Booster Box")
            self.assertEqual(res2["alerts"]["restocks"][0]["price"], "$125.00")
            self.assertEqual(res2["targets"]["mtg_all"]["restock_count"], 1)
            self.assertTrue(res2["notification"]["sent"])
            self.assertEqual(len(sent_notifications), 1)
            self.assertEqual(
                sent_notifications[0]["payload"]["embeds"][0]["title"], "TCG Stock Alert"
            )

            # 3. Dry run: does NOT upload to S3 or send Discord alert.
            before_objects = dict(s3.objects)
            third_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Booster Box",
                                "url": "https://www.hobbiesville.com/products/booster-box",
                                "price": "$125.00",
                                "availability": "In Stock",
                            },
                            {
                                "title": "Brand New Box",
                                "url": "https://www.hobbiesville.com/products/brand-new-box",
                                "price": "$150.00",
                                "availability": "In Stock",
                            },
                        ],
                    }
                }
            }
            res3 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: third_scrape,
                notify_fn=fake_notify,
                dry_run=True,
            )
            self.assertEqual(res3["summary"]["new_in_stock_count"], 1)
            self.assertEqual(len(res3["alerts"]["new_in_stock"]), 1)
            self.assertEqual(res3["alerts"]["new_in_stock"][0]["title"], "Brand New Box")
            self.assertEqual(res3["state_uploaded"], [])
            self.assertEqual(res3["notification"]["reason"], "dry_run")
            self.assertEqual(s3.objects, before_objects)
            self.assertEqual(len(sent_notifications), 1)

    def test_local_state_store_roundtrip_and_path_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = self._write_config(str(root / "cfg"))
            state_dir = root / "local_state"
            store = handler.LocalStateStore(state_dir=state_dir)

            first_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Booster Box",
                                "url": "https://www.hobbiesville.com/products/booster-box",
                                "price": "$120.00",
                                "availability": "Sold Out",
                            }
                        ],
                    }
                }
            }
            res1 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                scrape_fn=lambda _: first_scrape,
            )
            self.assertEqual(res1["summary"]["initialized"], 1)
            self.assertEqual(res1["state_backend"], str(state_dir.resolve()))
            baseline_file = state_dir / "baselines" / "hobbiesville-mtg-all.json"
            health_file = state_dir / "run_health.json"
            self.assertTrue(baseline_file.exists())
            self.assertTrue(health_file.exists())

            second_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Booster Box",
                                "url": "https://www.hobbiesville.com/products/booster-box",
                                "price": "$125.00",
                                "availability": "In Stock",
                            }
                        ],
                    }
                }
            }
            res2 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: second_scrape,
                notify_fn=lambda url, payload: {"sent": True, "status": 204},
            )
            self.assertEqual(res2["summary"]["restock_count"], 1)
            self.assertTrue(res2["notification"]["sent"])

            # Dry run leaves on-disk state untouched.
            before_bytes = baseline_file.read_bytes()
            res3 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_all": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "New Box",
                                    "url": "https://www.hobbiesville.com/products/new-box",
                                    "price": "$99.00",
                                    "availability": "In Stock",
                                }
                            ],
                        }
                    }
                },
                dry_run=True,
            )
            self.assertEqual(res3["state_uploaded"], [])
            self.assertEqual(baseline_file.read_bytes(), before_bytes)

            with self.assertRaises(ValueError):
                store._target_path("../outside.json")

    def test_filter_targets_and_preserve_unselected_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = root / "targets.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "retry_wait_seconds": 0,
                        "max_retries": 0,
                        "health_file": "run_health.json",
                        "sites": {
                            "hobbiesville": {"base_url": "https://www.hobbiesville.com"},
                            "laytongaming": {"base_url": "https://laytongaming.com"},
                        },
                        "targets": [
                            {
                                "id": "mtg_all",
                                "site": "hobbiesville",
                                "name": "HV MTG",
                                "state_file": "baselines/hv.json",
                                "url": "https://www.hobbiesville.com/collections/mtg",
                            },
                            {
                                "id": "magic_online",
                                "site": "laytongaming",
                                "name": "LG Magic",
                                "state_file": "baselines/lg.json",
                                "url": "https://laytongaming.com/collections/magic-online",
                            },
                            {
                                "id": "disabled_target",
                                "site": "laytongaming",
                                "enabled": False,
                                "name": "LG Disabled",
                                "state_file": "baselines/lg-disabled.json",
                                "url": "https://laytongaming.com/collections/disabled",
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            store = handler.LocalStateStore(state_dir=root / "state")

            # Seed both enabled targets; disabled target should be skipped.
            handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                scrape_fn=lambda cfg: {
                    "targets": {
                        t["id"]: {
                            "ok": True,
                            "items": [
                                {
                                    "title": f"Item {t['id']}",
                                    "url": f"https://example.com/products/{t['id']}",
                                    "price": "$10.00",
                                    "availability": "Sold Out",
                                }
                            ],
                        }
                        for t in cfg["targets"]
                    }
                },
            )
            hv_file = root / "state" / "baselines" / "hv.json"
            lg_file = root / "state" / "baselines" / "lg.json"
            self.assertTrue(hv_file.exists())
            self.assertTrue(lg_file.exists())
            self.assertFalse((root / "state" / "baselines" / "lg-disabled.json").exists())

            hv_before = hv_file.read_text(encoding="utf-8")
            seen_ids: List[str] = []

            def scrape_lg_only(cfg: Dict[str, Any]) -> Dict[str, Any]:
                seen_ids.extend(t["id"] for t in cfg["targets"])
                return {
                    "targets": {
                        "magic_online": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "Item magic_online",
                                    "url": "https://example.com/products/magic_online",
                                    "price": "$12.00",
                                    "availability": "In Stock",
                                }
                            ],
                        }
                    }
                }

            res = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                sites=["laytongaming"],
                scrape_fn=scrape_lg_only,
            )
            self.assertEqual(seen_ids, ["magic_online"])
            self.assertEqual(res["summary"]["restock_count"], 1)
            self.assertEqual(hv_file.read_text(encoding="utf-8"), hv_before)

            health = json.loads((root / "state" / "run_health.json").read_text(encoding="utf-8"))
            self.assertIn("mtg_all", health["targets"])
            self.assertIn("magic_online", health["targets"])

            raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                handler.filter_config_targets(raw_cfg, sites=["nonexistent"])
            with self.assertRaises(ValueError):
                handler.filter_config_targets(raw_cfg, target_ids=["no_such_target"])

    def test_load_dotenv_if_present_respects_existing_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dotenv = Path(tmpdir) / ".env"
            dotenv.write_text(
                "\n".join(
                    [
                        "# comment line",
                        "export TEST_DOTENV_NEW='hello world'",
                        'TEST_DOTENV_QUOTED="abc123"',
                        "TEST_DOTENV_EXISTING=from_file",
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TEST_DOTENV_EXISTING": "from_env"}, clear=False):
                os.environ.pop("TEST_DOTENV_NEW", None)
                os.environ.pop("TEST_DOTENV_QUOTED", None)
                handler.load_dotenv_if_present(dotenv)
                self.assertEqual(os.environ["TEST_DOTENV_NEW"], "hello world")
                self.assertEqual(os.environ["TEST_DOTENV_QUOTED"], "abc123")
                self.assertEqual(os.environ["TEST_DOTENV_EXISTING"], "from_env")

    def test_cli_main_local_dry_run_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = self._write_config(str(root / "cfg"))
            state_dir = root / "state"

            fake_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Box",
                                "url": "https://www.hobbiesville.com/products/box",
                                "price": "$50.00",
                                "availability": "In Stock",
                            }
                        ],
                    }
                }
            }
            stdout = io.StringIO()
            with (
                patch.object(handler.scraper, "scrape_all_targets", return_value=fake_scrape),
                patch.object(sys, "stdout", stdout),
            ):
                rc = handler.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-backend",
                        "local",
                        "--state-dir",
                        str(state_dir),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["state_uploaded"], [])
            self.assertEqual(payload["summary"]["initialized"], 1)

            status_out = io.StringIO()
            with patch.object(sys, "stdout", status_out):
                rc_status = handler.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-backend",
                        "local",
                        "--state-dir",
                        str(state_dir),
                        "--status",
                    ]
                )
            self.assertEqual(rc_status, 0)
            status_payload = json.loads(status_out.getvalue())
            self.assertEqual(status_payload["state_location"], str(state_dir.resolve()))
            self.assertEqual(status_payload["targets"][0]["id"], "mtg_all")
            self.assertFalse(status_payload["targets"][0]["baseline_exists"])

    def test_suppress_notifications_uploads_state_without_calling_notify(self) -> None:
        s3 = _FakeS3Client()
        store = handler.S3StateStore(bucket="test-bucket", prefix="prod", s3_client=s3)
        sent_notifications: List[Dict[str, Any]] = []

        def fake_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            sent_notifications.append({"url": url, "payload": payload})
            return {"sent": True, "status": 204}

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = self._write_config(tmpdir)
            handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_all": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "Old Box",
                                    "url": "https://www.hobbiesville.com/products/old-box",
                                    "price": "CA$100.00",
                                    "availability": "Sold Out",
                                }
                            ],
                        }
                    }
                },
                notify_fn=fake_notify,
            )

            res = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/abc",
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_all": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "Old Box",
                                    "url": "https://www.hobbiesville.com/products/old-box",
                                    "price": "CA$100.00",
                                    "availability": "Sold Out",
                                },
                                {
                                    "title": "Expanded Box",
                                    "url": "https://www.hobbiesville.com/products/expanded-box",
                                    "price": "CA$150.00",
                                    "availability": "In Stock",
                                },
                            ],
                        }
                    }
                },
                notify_fn=fake_notify,
                suppress_notifications=True,
            )
            self.assertEqual(res["summary"]["new_in_stock_count"], 1)
            self.assertEqual(len(res["state_uploaded"]), 2)
            self.assertEqual(
                res["notification"],
                {"sent": False, "reason": "notifications_suppressed"},
            )
            self.assertEqual(sent_notifications, [])
            saved = json.loads(
                s3.objects["test-bucket/prod/baselines/hobbiesville-mtg-all.json"].decode("utf-8")
            )
            self.assertIn("expanded-box", saved["items"])

    def test_lambda_handler_passes_suppress_notifications(self) -> None:
        fake_result = {
            "run_at": "2026-12-23T00:00:00Z",
            "summary": {},
            "alerts": {},
            "targets": {},
            "errors": [],
            "notification": {"sent": False, "reason": "notifications_suppressed"},
        }
        with (
            patch.dict(os.environ, {"STATE_BACKEND": "local"}, clear=False),
            patch.object(handler, "run_monitor", return_value=fake_result) as mock_run,
            patch.object(sys, "stdout", io.StringIO()),
        ):
            res = handler.lambda_handler({"suppress_notifications": True}, None)
        self.assertEqual(res, fake_result)
        self.assertTrue(mock_run.call_args.kwargs["suppress_notifications"])


if __name__ == "__main__":
    unittest.main()
