"""Unit tests for scripts/check_pr_hygiene.py."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import check_pr_hygiene  # noqa: E402

REPO = "hkatakam2/tcg-stock-monitor-aws"


def _make_event(
    body: str,
    *,
    draft: bool = False,
    author: str = "hkatakam2",
    repo_full_name: str = REPO,
    number: int = 42,
) -> dict[str, Any]:
    return {
        "repository": {"full_name": repo_full_name},
        "pull_request": {
            "number": number,
            "body": body,
            "draft": draft,
            "user": {"login": author},
        },
    }


def _complete_pr_body(issue_ref: str = "Closes #1") -> str:
    return f"""## Linked Issue
{issue_ref}

## Verification Checklist
- [x] All acceptance criteria verified
- [x] Local checks pass
"""


class PrHygieneTests(unittest.TestCase):
    def test_strip_non_active_markdown_ignores_comments_and_code_fences(self) -> None:
        raw = (
            "Visible line\n"
            "<!-- Closes #99\n"
            "- [ ] Hidden comment box\n"
            "-->\n"
            "```markdown\n"
            "Fixes #88\n"
            "- [ ] Hidden fenced box\n"
            "```\n"
            "~~~\n"
            "Resolves #77\n"
            "~~~\n"
            "- [x] Active checked item\n"
        )
        cleaned = check_pr_hygiene.strip_non_active_markdown(raw)
        self.assertIn("Visible line", cleaned)
        self.assertIn("Active checked item", cleaned)
        self.assertNotIn("#99", cleaned)
        self.assertNotIn("#88", cleaned)
        self.assertNotIn("#77", cleaned)
        self.assertNotIn("Hidden comment box", cleaned)
        self.assertNotIn("Hidden fenced box", cleaned)

    def test_extract_closing_issue_numbers(self) -> None:
        body = (
            "Closes #1, fixes #12, and Resolved #3.\n"
            f"Also closes {REPO}#4 and closes other/repo#5.\n"
            "Related to #6 (no closing keyword).\n"
            "Duplicate closes #1.\n"
            "<!-- closes #99 -->\n"
        )
        nums = check_pr_hygiene.extract_closing_issue_numbers(body, repo_full_name=REPO)
        self.assertEqual(nums, [1, 12, 3, 4])

    def test_fails_when_issue_link_missing(self) -> None:
        event = _make_event("No linked issue here.\n- [x] Checked\n")
        passed, errors, warnings, summary = check_pr_hygiene.evaluate_pr_hygiene(event)
        self.assertFalse(passed)
        self.assertTrue(any("closing keyword" in e for e in errors))
        self.assertEqual(warnings, [])
        self.assertIn("FAILED", summary)

    def test_fails_when_linked_issue_not_found_or_is_pr(self) -> None:
        event = _make_event(_complete_pr_body("Closes #10"))

        def missing_issue(repo: str, num: int, token: str | None) -> dict[str, Any]:
            raise RuntimeError("HTTP 404")

        passed, errors, _warnings, _summary = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=missing_issue
        )
        self.assertFalse(passed)
        self.assertTrue(any("#10" in e and "404" in e for e in errors))

        def returns_pr(repo: str, num: int, token: str | None) -> dict[str, Any]:
            return {"title": "Actually a PR", "state": "open", "body": "", "pull_request": {}}

        passed2, errors2, _warnings2, _summary2 = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=returns_pr
        )
        self.assertFalse(passed2)
        self.assertTrue(any("pull request, not an issue" in e for e in errors2))

    def test_warns_not_fails_when_issue_has_unchecked_items(self) -> None:
        event = _make_event(_complete_pr_body("Closes #7"))

        def fake_issue(repo: str, num: int, token: str | None) -> dict[str, Any]:
            return {
                "title": "Add retailer",
                "state": "open",
                "body": "- [x] Item A\n- [ ] Item B\n",
            }

        passed, errors, warnings, summary = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=fake_issue
        )
        self.assertTrue(passed)
        self.assertEqual(errors, [])
        self.assertTrue(any("1 unchecked acceptance criteria" in w for w in warnings))
        self.assertIn("1/2 acceptance criteria checked", summary)

    def test_fails_non_draft_with_unchecked_pr_checkboxes(self) -> None:
        body = "Closes #1\n- [x] Done\n- [ ] Still pending\n"
        event = _make_event(body, draft=False)

        def fake_issue(repo: str, num: int, token: str | None) -> dict[str, Any]:
            return {"title": "Issue 1", "state": "open", "body": "- [x] Done\n"}

        passed, errors, _warnings, summary = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=fake_issue
        )
        self.assertFalse(passed)
        self.assertTrue(any("Still pending" in e for e in errors))
        self.assertIn("FAILED", summary)

    def test_passes_draft_with_unchecked_pr_checkboxes(self) -> None:
        body = "Closes #1\n- [x] Done\n- [ ] Still pending\n"
        event = _make_event(body, draft=True)

        def fake_issue(repo: str, num: int, token: str | None) -> dict[str, Any]:
            return {"title": "Issue 1", "state": "open", "body": "- [x] Done\n"}

        passed, errors, warnings, _summary = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=fake_issue
        )
        self.assertTrue(passed)
        self.assertEqual(errors, [])
        self.assertTrue(any("Draft PR" in w for w in warnings))

    def test_passes_ready_pr_with_linked_issue_and_all_checked(self) -> None:
        event = _make_event(_complete_pr_body("Closes #1"), draft=False)

        def fake_issue(repo: str, num: int, token: str | None) -> dict[str, Any]:
            return {"title": "Setup CI", "state": "open", "body": "- [x] Done\n"}

        passed, errors, warnings, summary = check_pr_hygiene.evaluate_pr_hygiene(
            event, fetch_issue_fn=fake_issue
        )
        self.assertTrue(passed)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertIn("PASSED", summary)

    def test_bypasses_dependabot_and_renovate(self) -> None:
        for bot in ("dependabot[bot]", "renovate[bot]"):
            event = _make_event("Automated bump with no issue ref", author=bot)
            passed, errors, warnings, summary = check_pr_hygiene.evaluate_pr_hygiene(event)
            self.assertTrue(passed)
            self.assertEqual(errors, [])
            self.assertEqual(warnings, [])
            self.assertIn("Bypassed", summary)


if __name__ == "__main__":
    unittest.main()
