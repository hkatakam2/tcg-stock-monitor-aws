"""Unit tests for scripts/validate_config.py."""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import validate_config  # noqa: E402


def _valid_config() -> dict[str, Any]:
    return {
        "retry_wait_seconds": 10,
        "max_retries": 1,
        "health_file": "run_health.json",
        "sites": {
            "example": {
                "base_url": "https://example.com",
                "max_pages": 40,
                "currency": "USD",
                "currency_prefix": "$",
            }
        },
        "targets": [
            {
                "id": "mtg_boxes",
                "site": "example",
                "name": "Example — MTG Boxes",
                "state_file": "baselines/example-mtg-boxes.json",
                "url": "https://example.com/collections/mtg",
            }
        ],
    }


class ValidateConfigTests(unittest.TestCase):
    def test_repo_targets_json_is_valid(self) -> None:
        errors = validate_config.validate_config_file(validate_config.DEFAULT_CONFIG_PATH)
        self.assertEqual(errors, [])

    def test_valid_synthetic_config_passes(self) -> None:
        self.assertEqual(validate_config.validate_config(_valid_config()), [])

    def test_invalid_json_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = Path(tmpdir) / "targets.json"
            bad_path.write_text("{not valid json", encoding="utf-8")
            errors = validate_config.validate_config_file(bad_path)
            self.assertEqual(len(errors), 1)
            self.assertIn("Invalid JSON", errors[0])

    def test_missing_keys_and_non_dict_top_level(self) -> None:
        self.assertIn("JSON object", validate_config.validate_config([])[0])
        cfg = _valid_config()
        del cfg["health_file"]
        del cfg["sites"]
        del cfg["targets"]
        errors = validate_config.validate_config(cfg)
        self.assertTrue(any("health_file" in e for e in errors))
        self.assertTrue(any("sites" in e for e in errors))
        self.assertTrue(any("targets" in e for e in errors))

    def test_rejects_unknown_site_and_duplicates(self) -> None:
        cfg = _valid_config()
        second = copy.deepcopy(cfg["targets"][0])
        second["site"] = "missing_site"
        cfg["targets"].append(second)
        errors = validate_config.validate_config(cfg)
        self.assertTrue(any("Duplicate target id" in e for e in errors))
        self.assertTrue(any("unknown site 'missing_site'" in e for e in errors))
        self.assertTrue(any("Duplicate target state_file" in e for e in errors))

    def test_rejects_path_traversal_and_absolute_paths(self) -> None:
        cfg = _valid_config()
        cfg["health_file"] = "../health.json"
        cfg["targets"][0]["state_file"] = "/etc/passwd"
        errors = validate_config.validate_config(cfg)
        self.assertTrue(any("health_file" in e for e in errors))
        self.assertTrue(any("state_file" in e for e in errors))

        cfg2 = _valid_config()
        cfg2["targets"][0]["state_file"] = "baselines/../evil.json"
        errors2 = validate_config.validate_config(cfg2)
        self.assertTrue(any("state_file" in e for e in errors2))

    def test_rejects_non_https_and_non_usd(self) -> None:
        cfg = _valid_config()
        cfg["sites"]["example"]["base_url"] = "http://example.com"
        cfg["sites"]["example"]["currency"] = "CAD"
        cfg["sites"]["example"]["currency_prefix"] = "CA$"
        cfg["targets"][0]["url"] = "http://example.com/collections/mtg"
        errors = validate_config.validate_config(cfg)
        self.assertTrue(any("base_url" in e for e in errors))
        self.assertTrue(any("currency must be 'USD'" in e for e in errors))
        self.assertTrue(any("currency_prefix must be '$'" in e for e in errors))
        self.assertTrue(any("url must be a valid https://" in e for e in errors))

    def test_rejects_bool_as_numeric_fields(self) -> None:
        cfg = _valid_config()
        cfg["retry_wait_seconds"] = True
        cfg["max_retries"] = False
        cfg["sites"]["example"]["max_pages"] = True
        errors = validate_config.validate_config(cfg)
        self.assertTrue(any("retry_wait_seconds" in e for e in errors))
        self.assertTrue(any("max_retries" in e for e in errors))
        self.assertTrue(any("max_pages" in e for e in errors))

    def test_optional_shadow_filter_and_delay_validation(self) -> None:
        cfg = _valid_config()
        cfg["sites"]["example"]["request_delay_seconds"] = 1.2
        cfg["targets"][0]["enabled"] = True
        cfg["targets"][0]["notify"] = False
        cfg["targets"][0]["filters"] = {
            "include_keywords": ["mtg"],
            "exclude_keywords": ["d&d "],
            "include_product_types": ["Booster Box"],
            "exclude_product_types": ["Books"],
        }
        self.assertEqual(validate_config.validate_config(cfg), [])

        bad = _valid_config()
        bad["sites"]["example"]["request_delay_seconds"] = -0.5
        bad["targets"][0]["enabled"] = "yes"
        bad["targets"][0]["notify"] = 0
        bad["targets"][0]["filters"] = {
            "bogus_key": ["x"],
            "include_keywords": [""],
        }
        errors = validate_config.validate_config(bad)
        self.assertTrue(any("request_delay_seconds" in e for e in errors))
        self.assertTrue(any("enabled must be a boolean" in e for e in errors))
        self.assertTrue(any("notify must be a boolean" in e for e in errors))
        self.assertTrue(any("unknown key 'bogus_key'" in e for e in errors))
        self.assertTrue(any("filters.include_keywords" in e for e in errors))

        bad_delay_bool = _valid_config()
        bad_delay_bool["sites"]["example"]["request_delay_seconds"] = True
        self.assertTrue(any("request_delay_seconds" in e for e in validate_config.validate_config(bad_delay_bool)))

        bad_filters_type = _valid_config()
        bad_filters_type["targets"][0]["filters"] = ["mtg"]
        self.assertTrue(any("filters must be a JSON object" in e for e in validate_config.validate_config(bad_filters_type)))


if __name__ == "__main__":
    unittest.main()
