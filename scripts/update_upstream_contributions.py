#!/usr/bin/env python3
"""Update the Selected Upstream Contributions section in README.md."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_USERNAME = "Vikyek"
MAX_ITEMS = 5
MAX_TITLE_LENGTH = 80
START_MARKER = "<!-- UPSTREAM-CONTRIBUTIONS:START -->"
END_MARKER = "<!-- UPSTREAM-CONTRIBUTIONS:END -->"
EMPTY_STATE_MESSAGE = "*No merged upstream pull requests found yet.*"
DEFAULT_API_BASE = "https://api.github.com"

_CONTROL_OR_WS_RE = re.compile(r"[\x00-\x1f\x7f\s]+")
_MD_ESCAPE_RE = re.compile(r"([\\\[\]()*_`<>|~#])")


def normalize_whitespace(text: str) -> str:
    """Collapse control characters, newlines, and repeated whitespace to single spaces."""
    return _CONTROL_OR_WS_RE.sub(" ", text).strip()


def truncate_text(text: str, max_length: int = MAX_TITLE_LENGTH) -> str:
    """Truncate text cleanly at a word boundary when it exceeds max_length."""
    if max_length <= 0:
        return ""
    if len(text) <= max_length:
        return text
    if max_length == 1:
        return "…"
    cutoff = max_length - 1
    candidate = text[:cutoff].rstrip()
    if " " in candidate:
        word_cut = candidate.rsplit(" ", 1)[0].rstrip()
        if len(word_cut) >= cutoff // 2:
            candidate = word_cut
    return f"{candidate}…"


def escape_markdown(text: str) -> str:
    """Escape characters that have special meaning in GitHub Flavored Markdown."""
    return _MD_ESCAPE_RE.sub(r"\\\1", text)


def format_title(title: str, max_length: int = MAX_TITLE_LENGTH) -> str:
    """Normalize, concisely truncate, and Markdown-escape a PR title."""
    normalized = normalize_whitespace(title)
    truncated = truncate_text(normalized, max_length=max_length)
    return escape_markdown(truncated)


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty string")
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_repo_full_name(item: dict[str, Any]) -> str | None:
    """Extract 'owner/repo' from a GitHub search issue item."""
    repo_url = item.get("repository_url")
    if isinstance(repo_url, str) and "/repos/" in repo_url:
        repo = repo_url.split("/repos/", 1)[1].strip("/")
        parts = repo.split("/")
        if len(parts) == 2 and all(parts):
            return repo

    html_url = item.get("html_url")
    if isinstance(html_url, str):
        parsed = urllib.parse.urlparse(html_url)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"

    return None


def filter_and_sort_prs(
    items: list[dict[str, Any]],
    username: str = DEFAULT_USERNAME,
    limit: int = MAX_ITEMS,
) -> list[dict[str, Any]]:
    """Filter merged upstream PRs and sort descending by actual merge time."""
    excluded_owner = username.casefold()
    qualifying: list[dict[str, Any]] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        pr_meta = item.get("pull_request")
        if not isinstance(pr_meta, dict):
            continue

        merged_at_raw = pr_meta.get("merged_at")
        if not isinstance(merged_at_raw, str) or not merged_at_raw.strip():
            continue
        try:
            merged_at = parse_iso_datetime(merged_at_raw)
        except ValueError:
            continue

        repo = extract_repo_full_name(item)
        if not repo or "/" not in repo:
            continue
        owner = repo.split("/", 1)[0]
        if owner.casefold() == excluded_owner:
            continue

        html_url = pr_meta.get("html_url") or item.get("html_url")
        if not isinstance(html_url, str) or not html_url.startswith(("https://", "http://")):
            continue

        number = item.get("number")
        pr_number = number if isinstance(number, int) else 0
        title = item.get("title") if isinstance(item.get("title"), str) else ""

        qualifying.append(
            {
                "repo": repo,
                "number": pr_number,
                "title": title,
                "html_url": html_url,
                "merged_at": merged_at,
            }
        )

    qualifying.sort(
        key=lambda pr: (
            -pr["merged_at"].timestamp(),
            pr["repo"].casefold(),
            -pr["number"],
            pr["html_url"],
        )
    )
    return qualifying[:limit]


def render_contributions(prs: list[dict[str, Any]]) -> str:
    """Render qualifying PRs as deterministic Markdown bullet entries."""
    if not prs:
        return EMPTY_STATE_MESSAGE

    lines: list[str] = []
    for pr in prs:
        repo = pr["repo"]
        number = pr.get("number")
        label = f"{repo}#{number}" if number else repo
        title = format_title(pr.get("title", ""))
        url = pr["html_url"]
        if title:
            lines.append(f"* **[`{label}`]({url})** — {title}")
        else:
            lines.append(f"* **[`{label}`]({url})**")
    return "\n".join(lines)


def replace_section(
    readme_content: str,
    rendered_body: str,
    start_marker: str = START_MARKER,
    end_marker: str = END_MARKER,
) -> str:
    """Replace only the content strictly between the start and end markers."""
    start_count = readme_content.count(start_marker)
    end_count = readme_content.count(end_marker)

    if start_count == 0:
        raise ValueError(f"Missing start marker: {start_marker}")
    if end_count == 0:
        raise ValueError(f"Missing end marker: {end_marker}")
    if start_count > 1:
        raise ValueError(f"Duplicate start marker ({start_count} found): {start_marker}")
    if end_count > 1:
        raise ValueError(f"Duplicate end marker ({end_count} found): {end_marker}")

    start_idx = readme_content.index(start_marker)
    end_idx = readme_content.index(end_marker)
    if start_idx > end_idx:
        raise ValueError("Markers are out of order: end marker precedes start marker")

    before = readme_content[: start_idx + len(start_marker)]
    after = readme_content[end_idx:]
    return f"{before}\n{rendered_body}\n{after}"


def fetch_merged_upstream_prs(
    username: str = DEFAULT_USERNAME,
    token: str | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    api_base: str = DEFAULT_API_BASE,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """Fetch merged PR search results authored by username outside username's repos."""
    query = urllib.parse.quote(
        f"type:pr author:{username} is:merged -user:{username}",
        safe="",
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{username}-profile-readme-updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    collected: list[dict[str, Any]] = []
    per_page = 100

    for page in range(1, max_pages + 1):
        url = (
            f"{api_base.rstrip('/')}/search/issues"
            f"?q={query}&sort=updated&order=desc&per_page={per_page}&page={page}"
        )
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener(req, timeout=20) as resp:
                status = getattr(resp, "status", 200)
                if status < 200 or status >= 300:
                    raise RuntimeError(f"GitHub API returned HTTP {status} for {url}")
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            body_preview = ""
            try:
                body_preview = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                body_preview = ""
            finally:
                exc.close()
            detail = f": {body_preview}" if body_preview else ""
            raise RuntimeError(f"GitHub API HTTP {exc.code} error{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"GitHub API request failed: {exc}") from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Invalid JSON returned by GitHub API: {exc}") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise RuntimeError("Unexpected GitHub API response structure: missing 'items' list")

        items = payload["items"]
        collected.extend(items)

        total_count = payload.get("total_count")
        if len(items) < per_page:
            break
        if isinstance(total_count, int) and len(collected) >= total_count:
            break

    return collected


def update_readme(
    readme_path: Path,
    username: str = DEFAULT_USERNAME,
    token: str | None = None,
    limit: int = MAX_ITEMS,
    fetcher: Callable[..., list[dict[str, Any]]] | None = None,
) -> bool:
    """Fetch PRs, validate README markers, and update README only on success and change."""
    fetch_fn = fetcher or fetch_merged_upstream_prs
    items = fetch_fn(username=username, token=token)
    prs = filter_and_sort_prs(items, username=username, limit=limit)
    rendered = render_contributions(prs)

    original = readme_path.read_text(encoding="utf-8")
    updated = replace_section(original, rendered)
    if updated == original:
        return False

    readme_path.write_text(updated, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Update Selected Upstream Contributions in README.md."
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "README.md",
        help="Path to README.md",
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME", DEFAULT_USERNAME),
        help="GitHub username to query and exclude as repository owner",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=MAX_ITEMS,
        help="Maximum number of merged upstream PRs to list",
    )
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    try:
        changed = update_readme(
            readme_path=args.readme,
            username=args.username,
            token=token,
            limit=args.limit,
        )
    except Exception as exc:
        print(f"Error updating {args.readme}: {exc}", file=sys.stderr)
        return 1

    status_msg = "Updated" if changed else "No changes needed for"
    print(f"{status_msg} {args.readme}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
