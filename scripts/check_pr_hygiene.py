#!/usr/bin/env python3
"""Enforce PR hygiene: linked GitHub issue with closing keyword and completed PR checklist."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
import urllib.error
import urllib.request

BOT_AUTHORS = {"dependabot[bot]", "renovate[bot]"}

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCED_CODE_RE = re.compile(r"(^|\n)(`{3,}|~{3,})[^\n]*\n.*?\n\2[ \t]*(?=\n|$)", re.DOTALL)
_CLOSING_ISSUE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)\b",
    re.IGNORECASE,
)
_CHECKLIST_ITEM_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$", re.MULTILINE)


def strip_non_active_markdown(text: str) -> str:
    """Remove HTML comments and fenced code blocks before inspecting markdown."""
    if not text:
        return ""
    cleaned = _HTML_COMMENT_RE.sub("", text)
    cleaned = _FENCED_CODE_RE.sub(r"\1", cleaned)
    return cleaned


def extract_closing_issue_numbers(body: str, repo_full_name: str | None = None) -> list[int]:
    """Extract unique issue numbers referenced by GitHub closing keywords."""
    cleaned = strip_non_active_markdown(body)
    target_repo = repo_full_name.lower() if repo_full_name else None
    seen: set[int] = set()
    numbers: list[int] = []

    for match in _CLOSING_ISSUE_RE.finditer(cleaned):
        ref_repo = match.group(1)
        if ref_repo and target_repo and ref_repo.lower() != target_repo:
            continue
        number = int(match.group(2))
        if number not in seen:
            seen.add(number)
            numbers.append(number)

    return numbers


def parse_task_checklist(text: str) -> tuple[list[str], list[str]]:
    """Return (checked_items, unchecked_items) from active markdown lines."""
    cleaned = strip_non_active_markdown(text)
    checked: list[str] = []
    unchecked: list[str] = []
    for match in _CHECKLIST_ITEM_RE.finditer(cleaned):
        marker, label = match.group(1), match.group(2).strip()
        if marker.lower() == "x":
            checked.append(label)
        else:
            unchecked.append(label)
    return checked, unchecked


def fetch_github_issue(repo_full_name: str, issue_number: int, token: str | None = None) -> dict[str, Any]:
    """Fetch an issue from the GitHub REST API and verify it is not a pull request."""
    url = f"https://api.github.com/repos/{repo_full_name}/issues/{issue_number}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "tcg-stock-monitor-pr-hygiene",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Issue #{issue_number} lookup failed with HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Issue #{issue_number} lookup failed: {exc.reason}.") from exc

    if not isinstance(data, dict):
        raise RuntimeError(f"Issue #{issue_number} response was not a JSON object.")
    if "pull_request" in data:
        raise RuntimeError(f"#{issue_number} is a pull request, not an issue.")
    return data


def evaluate_pr_hygiene(
    event: dict[str, Any],
    *,
    fetch_issue_fn: Callable[[str, int, str | None], dict[str, Any]] = fetch_github_issue,
    token: str | None = None,
) -> tuple[bool, list[str], list[str], str]:
    """Evaluate PR hygiene rules and return (passed, errors, warnings, markdown_summary)."""
    pr = event.get("pull_request") or {}
    repo = event.get("repository") or {}
    repo_full_name = str(repo.get("full_name") or "").strip()
    pr_body = str(pr.get("body") or "")
    pr_number = pr.get("number")
    is_draft = bool(pr.get("draft"))
    author_login = str((pr.get("user") or {}).get("login") or "").strip()

    errors: list[str] = []
    warnings: list[str] = []
    lines: list[str] = ["### PR Hygiene Report"]

    if pr_number is not None:
        lines.append(f"- **PR:** #{pr_number} ({'draft' if is_draft else 'ready for review'})")

    if author_login in BOT_AUTHORS:
        lines.append(f"- **Bypassed:** automated dependency PR by `{author_login}`.")
        return True, errors, warnings, "\n".join(lines) + "\n"

    issue_numbers = extract_closing_issue_numbers(pr_body, repo_full_name=repo_full_name or None)
    if not issue_numbers:
        errors.append("PR description must link an issue using a closing keyword such as 'Closes #123'.")
        lines.append("- **Linked issues:** none found (missing closing keyword such as `Closes #123`).")
    else:
        lines.append("- **Linked issues:**")
        for issue_number in issue_numbers:
            if not repo_full_name:
                errors.append(f"Cannot verify issue #{issue_number}: repository full_name missing from event.")
                continue
            try:
                issue = fetch_issue_fn(repo_full_name, issue_number, token)
            except Exception as exc:
                errors.append(f"Linked issue #{issue_number} could not be verified: {exc}")
                lines.append(f"  - #{issue_number}: verification failed ({exc})")
                continue

            if "pull_request" in issue:
                errors.append(f"#{issue_number} is a pull request, not an issue.")
                lines.append(f"  - #{issue_number}: invalid (pull request, not an issue)")
                continue

            title = str(issue.get("title") or "").strip()
            state = str(issue.get("state") or "unknown").strip()
            issue_checked, issue_unchecked = parse_task_checklist(str(issue.get("body") or ""))
            total = len(issue_checked) + len(issue_unchecked)

            if total > 0:
                lines.append(
                    f"  - #{issue_number} ({state}): {title} — {len(issue_checked)}/{total} acceptance criteria checked"
                )
                if issue_unchecked:
                    warnings.append(
                        f"Linked issue #{issue_number} still has {len(issue_unchecked)} unchecked acceptance criteria item(s)."
                    )
            else:
                lines.append(f"  - #{issue_number} ({state}): {title} — no acceptance criteria checklist found")
                warnings.append(f"Linked issue #{issue_number} has no markdown acceptance criteria checklist.")

    pr_checked, pr_unchecked = parse_task_checklist(pr_body)
    pr_total = len(pr_checked) + len(pr_unchecked)
    if pr_total == 0:
        lines.append("- **PR checklist:** none found.")
    else:
        lines.append(f"- **PR checklist:** {len(pr_checked)}/{pr_total} checked.")
        if pr_unchecked:
            if is_draft:
                warnings.append(
                    f"Draft PR has {len(pr_unchecked)} unchecked verification item(s); check them before marking ready."
                )
            else:
                for item in pr_unchecked:
                    errors.append(f"Unchecked PR verification item: {item}")

    passed = not errors
    lines.append(f"- **Result:** {'PASSED' if passed else 'FAILED'}")
    if warnings:
        lines.append("")
        lines.append("#### Warnings")
        for warning in warnings:
            lines.append(f"- {warning}")
    if errors:
        lines.append("")
        lines.append("#### Errors")
        for error in errors:
            lines.append(f"- {error}")

    return passed, errors, warnings, "\n".join(lines) + "\n"


def main() -> int:
    event_path_str = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path_str:
        print("::error::GITHUB_EVENT_PATH is not set.", file=sys.stderr)
        return 1

    event_path = Path(event_path_str)
    try:
        event = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"::error::Failed to read event payload '{event_path}': {exc}", file=sys.stderr)
        return 1

    token = os.environ.get("GITHUB_TOKEN") or None
    passed, errors, warnings, summary = evaluate_pr_hygiene(event, token=token)

    summary_path_str = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path_str:
        with Path(summary_path_str).open("a", encoding="utf-8") as handle:
            handle.write(summary)

    print(summary)
    for warning in warnings:
        print(f"::warning::{warning}")
    for error in errors:
        print(f"::error::{error}")

    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
