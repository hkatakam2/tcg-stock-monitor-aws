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
                sent_notifications[0]["payload"]["embeds"][0]["title"], "Booster Box"
            )
            self.assertIn(
                "RESTOCK", sent_notifications[0]["payload"]["embeds"][0]["author"]["name"]
            )
            self.assertIn("1 Restock", sent_notifications[0]["payload"]["content"])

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
                                    "price": "$100.00",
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
                                    "price": "$100.00",
                                    "availability": "Sold Out",
                                },
                                {
                                    "title": "Expanded Box",
                                    "url": "https://www.hobbiesville.com/products/expanded-box",
                                    "price": "$150.00",
                                    "availability": "In Stock",
                                },
                            ],
                        }
                    }
                },
                notify_fn=fake_notify,
                suppress_notifications=True,
                notify_on_no_change=True,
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

            # Quiet run with notify_on_no_change=True is also suppressed.
            res_hb = handler.run_monitor(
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
                                    "price": "$100.00",
                                    "availability": "Sold Out",
                                }
                            ],
                        }
                    }
                },
                notify_fn=fake_notify,
                suppress_notifications=True,
                notify_on_no_change=True,
            )
            self.assertEqual(
                res_hb["notification"],
                {"sent": False, "reason": "notifications_suppressed"},
            )
            self.assertEqual(sent_notifications, [])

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

    def test_single_and_two_channel_routing_with_heartbeat_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = self._write_config(str(root / "cfg"))
            store = handler.LocalStateStore(state_dir=root / "state")
            sent: List[Dict[str, Any]] = []

            def record_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                sent.append({"url": url, "payload": payload})
                return {"sent": True, "status": 204}

            quiet_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/products/box-a",
                                "price": "$100.00",
                                "availability": "Sold Out",
                            }
                        ],
                    }
                }
            }

            # Single-channel mode with notify_on_no_change=True sends heartbeat to webhook_url.
            res_hb = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/main",
                notify_on_no_change=True,
                scrape_fn=lambda _: quiet_scrape,
                notify_fn=record_notify,
            )
            self.assertTrue(res_hb["notification"]["sent"])
            self.assertTrue(res_hb["notification"]["ops"]["sent"])
            self.assertEqual(sent[-1]["url"], "https://discord.com/api/webhooks/1/main")
            self.assertIn("Initialized", sent[-1]["payload"]["content"])

            # Single-channel mode with notify_on_no_change=False stays quiet on no change.
            sent.clear()
            res_quiet = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/main",
                notify_on_no_change=False,
                scrape_fn=lambda _: quiet_scrape,
                notify_fn=record_notify,
            )
            self.assertFalse(res_quiet["notification"]["sent"])
            self.assertEqual(sent, [])

            # Two-channel mode: heartbeat & error go ONLY to ops_webhook_url.
            res_ops_hb = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/boss",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                notify_on_no_change=True,
                scrape_fn=lambda _: quiet_scrape,
                notify_fn=record_notify,
            )
            self.assertTrue(res_ops_hb["notification"]["sent"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertIn("TCG Monitor OK", sent[0]["payload"]["content"])

            sent.clear()
            error_scrape = {"targets": {"mtg_all": {"ok": False, "error": "Timeout"}}}
            res_err = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/boss",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                notify_on_no_change=True,
                error_threshold=1,
                scrape_fn=lambda _: error_scrape,
                notify_fn=record_notify,
            )
            self.assertTrue(res_err["notification"]["sent"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertIn("Scraper Error", sent[0]["payload"]["embeds"][0]["title"])

            # Boss webhook failure does not prevent ops webhook delivery.
            sent.clear()
            two_cfg_path = root / "cfg2" / "targets.json"
            two_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            two_cfg_path.write_text(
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
                        ],
                    }
                ),
                encoding="utf-8",
            )
            two_store = handler.LocalStateStore(state_dir=root / "state2")
            handler.run_monitor(
                config_path=two_cfg_path,
                state_store=two_store,
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_all": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "Box A",
                                    "url": "https://www.hobbiesville.com/products/box-a",
                                    "price": "$100.00",
                                    "availability": "Sold Out",
                                }
                            ],
                        },
                        "magic_online": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "Deck 1",
                                    "url": "https://laytongaming.com/products/deck-1",
                                    "price": "$50.00",
                                    "availability": "Sold Out",
                                }
                            ],
                        },
                    }
                },
            )
            stock_and_fail_scrape = {
                "targets": {
                    "mtg_all": {
                        "ok": True,
                        "items": [
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/products/box-a",
                                "price": "$100.00",
                                "availability": "In Stock",
                            }
                        ],
                    },
                    "magic_online": {"ok": False, "error": "HTTP 503"},
                }
            }

            def flaky_boss_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                if "boss" in url:
                    raise RuntimeError("boss webhook down")
                sent.append({"url": url, "payload": payload})
                return {"sent": True, "status": 204}

            res_isolated = handler.run_monitor(
                config_path=two_cfg_path,
                state_store=two_store,
                webhook_url="https://discord.com/api/webhooks/1/boss",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                error_threshold=1,
                scrape_fn=lambda _: stock_and_fail_scrape,
                notify_fn=flaky_boss_notify,
            )
            self.assertFalse(res_isolated["notification"]["stock"]["sent"])
            self.assertIn("boss webhook down", res_isolated["notification"]["stock"]["error"])
            self.assertTrue(res_isolated["notification"]["ops"]["sent"])
            self.assertTrue(res_isolated["notification"]["sent"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertIn("HTTP 503", sent[0]["payload"]["embeds"][0]["fields"][0]["value"])
            self.assertEqual(res_isolated["summary"]["restock_count"], 1)

    def test_lambda_sample_alert_and_crash_alert_and_cli_sample(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = self._write_config(str(root / "cfg"))
            sent: List[Dict[str, Any]] = []

            def fake_send(url: str, payload: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
                sent.append({"url": url, "payload": payload})
                return {"sent": True, "status": 204}

            env = {
                "CONFIG_PATH": str(cfg_path),
                "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/boss",
                "DISCORD_OPS_WEBHOOK_URL": "https://discord.com/api/webhooks/2/ops",
                "STATE_BACKEND": "s3",
                "STATE_BUCKET": "",
            }
            stdout = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=False),
                patch.object(handler.notifier, "send_discord_webhook", side_effect=fake_send),
                patch.object(handler.scraper, "scrape_all_targets") as scrape_mock,
                patch.object(sys, "stdout", stdout),
            ):
                res = handler.lambda_handler({"sample_alert": "all"}, None)
            scrape_mock.assert_not_called()
            self.assertEqual(res["sample_alert"], "all")
            self.assertTrue(res["notification"]["sent"])
            self.assertEqual(len(sent), 3)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/1/boss")
            self.assertEqual(sent[1]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertEqual(sent[2]["url"], "https://discord.com/api/webhooks/2/ops")

            # Unhandled crash triggers best-effort crash notification to ops webhook and re-raises.
            sent.clear()
            with (
                patch.dict(os.environ, env, clear=False),
                patch.object(handler.notifier, "send_discord_webhook", side_effect=fake_send),
                patch.object(handler, "create_state_store", side_effect=RuntimeError("S3 boom")),
            ):
                with self.assertRaises(RuntimeError):
                    handler.lambda_handler({}, None)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertIn("Crashed", sent[0]["payload"]["content"])
            self.assertIn("S3 boom", sent[0]["payload"]["embeds"][0]["description"])

            # CLI --send-sample stock --dry-run prints preview without sending.
            cli_out = io.StringIO()
            with patch.object(sys, "stdout", cli_out):
                rc = handler.main(["--config", str(cfg_path), "--send-sample", "stock", "--dry-run"])
            self.assertEqual(rc, 0)
            cli_payload = json.loads(cli_out.getvalue())
            self.assertEqual(cli_payload["sample_alert"], "stock")
            self.assertTrue(cli_payload["dry_run"])
            self.assertEqual(cli_payload["notification"]["stock"]["reason"], "dry_run")
            self.assertEqual(len(cli_payload["notification"]["stock"]["payload_preview"]), 1)

    def test_error_threshold_default_and_overrides(self) -> None:
        fake_result = {
            "run_at": "2026-12-26T00:00:00Z",
            "summary": {},
            "alerts": {},
            "targets": {},
            "errors": [],
            "notification": {"sent": False, "reason": "no_actionable_alerts"},
        }

        # Default lambda_handler threshold is 2 when env var and event key are absent.
        clean_env = {"STATE_BACKEND": "local"}
        with (
            patch.dict(os.environ, clean_env, clear=False),
            patch.object(handler, "run_monitor", return_value=fake_result) as mock_run,
            patch.object(sys, "stdout", io.StringIO()),
        ):
            os.environ.pop("DISCORD_ERROR_THRESHOLD", None)
            handler.lambda_handler({}, None)
        self.assertEqual(mock_run.call_args.kwargs["error_threshold"], 2)

        # Env var overrides default; event overrides env var.
        with (
            patch.dict(os.environ, {**clean_env, "DISCORD_ERROR_THRESHOLD": "3"}, clear=False),
            patch.object(handler, "run_monitor", return_value=fake_result) as mock_run,
            patch.object(sys, "stdout", io.StringIO()),
        ):
            handler.lambda_handler({}, None)
            self.assertEqual(mock_run.call_args.kwargs["error_threshold"], 3)
            handler.lambda_handler({"error_threshold": 1}, None)
            self.assertEqual(mock_run.call_args.kwargs["error_threshold"], 1)

        # CLI arg parser defaults to 2 and allows explicit override.
        with patch.dict(os.environ, clean_env, clear=False):
            os.environ.pop("DISCORD_ERROR_THRESHOLD", None)
            self.assertEqual(handler.build_arg_parser().parse_args([]).error_threshold, 2)
            self.assertEqual(handler.build_arg_parser().parse_args(["--error-threshold", "4"]).error_threshold, 4)

        # End-to-end: quiet on 1st failure, alerts on 2nd consecutive failure with threshold=2.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg_path = self._write_config(str(root / "cfg"))
            store = handler.LocalStateStore(state_dir=root / "state")
            sent: List[Dict[str, Any]] = []

            def record_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                sent.append({"url": url, "payload": payload})
                return {"sent": True, "status": 204}

            fail_scrape = {"targets": {"mtg_all": {"ok": False, "error": "Timeout"}}}
            res1 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/boss",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                error_threshold=2,
                scrape_fn=lambda _: fail_scrape,
                notify_fn=record_notify,
            )
            self.assertFalse(res1["notification"]["sent"])
            self.assertEqual(sent, [])
            health1 = json.loads((root / "state" / "run_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health1["targets"]["mtg_all"]["consecutive_errors"], 1)

            res2 = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/boss",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                error_threshold=2,
                scrape_fn=lambda _: fail_scrape,
                notify_fn=record_notify,
            )
            self.assertTrue(res2["notification"]["sent"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            self.assertIn("(2x)", sent[0]["payload"]["embeds"][0]["fields"][0]["value"])

    def test_shadow_and_live_targets_end_to_end(self) -> None:
        s3 = _FakeS3Client()
        store = handler.S3StateStore(bucket="test-bucket", prefix="shadow-test", s3_client=s3)
        sent: List[Dict[str, Any]] = []

        def fake_notify(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            sent.append({"url": url, "payload": payload})
            return {"sent": True, "status": 204}

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "targets.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "retry_wait_seconds": 0,
                        "max_retries": 0,
                        "health_file": "run_health.json",
                        "sites": {"hobbiesville": {"base_url": "https://www.hobbiesville.com"}},
                        "targets": [
                            {
                                "id": "mtg_pre_orders",
                                "site": "hobbiesville",
                                "name": "Hobbiesville — MTG Pre-Orders",
                                "state_file": "baselines/preorders.json",
                                "url": "https://www.hobbiesville.com/collections/magic-the-gathering-pre-orders",
                            },
                            {
                                "id": "wotc_mtg",
                                "site": "hobbiesville",
                                "name": "Hobbiesville — WotC MTG (Shadow)",
                                "state_file": "baselines/wotc.json",
                                "url": "https://www.hobbiesville.com/collections/wizards-of-the-coast",
                                "notify": False,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # Seed both targets.
            handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/stock",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_pre_orders": {"ok": True, "items": []},
                        "wotc_mtg": {"ok": True, "items": []},
                    }
                },
                notify_fn=fake_notify,
            )

            # 1. Shadow-only detection updates S3 and logs alert, sends 0 stock Discord cards, sends heartbeat.
            res_shadow = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/stock",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                notify_on_no_change=True,
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_pre_orders": {"ok": True, "items": []},
                        "wotc_mtg": {
                            "ok": True,
                            "items": [
                                {
                                    "title": "MTG X Secret Lair x Dune",
                                    "url": "https://www.hobbiesville.com/products/mtg-x-secret-lair-x-dune",
                                    "price": "$48.00",
                                    "availability": "In Stock",
                                }
                            ],
                        },
                    }
                },
                notify_fn=fake_notify,
            )
            self.assertEqual(len(res_shadow["alerts"]["new_in_stock"]), 1)
            self.assertIs(res_shadow["alerts"]["new_in_stock"][0]["notify"], False)
            self.assertFalse(res_shadow["notification"]["stock"]["sent"])
            self.assertTrue(res_shadow["notification"]["ops"]["sent"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/2/ops")
            wotc_saved = json.loads(s3.objects["test-bucket/shadow-test/baselines/wotc.json"].decode("utf-8"))
            self.assertIn("mtg-x-secret-lair-x-dune", wotc_saved["items"])

            # 2. Shared SKU seen by both live + shadow sends 1 card attributed to live target; logs record both.
            sent.clear()
            shared_item = {
                "title": "(Early Access) MTG x Star Wars Bundle",
                "url": "https://www.hobbiesville.com/products/early-access-mtg-x-star-wars-bundle",
                "price": "$201.00",
                "availability": "In Stock",
            }
            res_shared = handler.run_monitor(
                config_path=cfg_path,
                state_store=store,
                webhook_url="https://discord.com/api/webhooks/1/stock",
                ops_webhook_url="https://discord.com/api/webhooks/2/ops",
                notify_on_no_change=True,
                scrape_fn=lambda _: {
                    "targets": {
                        "mtg_pre_orders": {"ok": True, "items": [shared_item]},
                        "wotc_mtg": {"ok": True, "items": [shared_item]},
                    }
                },
                notify_fn=fake_notify,
            )
            self.assertEqual(len(res_shared["alerts"]["new_in_stock"]), 2)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["url"], "https://discord.com/api/webhooks/1/stock")
            self.assertEqual(len(sent[0]["payload"]["embeds"]), 1)
            self.assertIn("Hobbiesville — MTG Pre-Orders", sent[0]["payload"]["embeds"][0]["author"]["name"])


if __name__ == "__main__":
    unittest.main()
