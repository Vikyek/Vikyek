"""Tests for scripts/update_upstream_contributions.py."""

from __future__ import annotations

import io
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import update_upstream_contributions as updater


def make_pr_item(
    repo: str,
    number: int,
    title: str,
    merged_at: str | None,
    updated_at: str,
    *,
    is_pr: bool = True,
) -> dict:
    item: dict = {
        "number": number,
        "title": title,
        "updated_at": updated_at,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "html_url": f"https://github.com/{repo}/pull/{number}",
    }
    if is_pr:
        item["pull_request"] = {
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "merged_at": merged_at,
        }
    return item


class FilterAndSortTests(unittest.TestCase):
    def test_excludes_owned_repos_and_unmerged_and_sorts_by_merged_at(self) -> None:
        items = [
            make_pr_item("Vikyek/own-repo", 1, "owned exact case", "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z"),
            make_pr_item("vikyek/another-repo", 2, "owned lower case", "2026-12-29T00:00:00Z", "2026-12-29T00:00:00Z"),
            make_pr_item("org/unmerged", 3, "still open", None, "2026-12-28T00:00:00Z"),
            make_pr_item("org/issue-not-pr", 4, "plain issue", None, "2026-12-28T00:00:00Z", is_pr=False),
            # Updated later than caelestia-dots/shell, but merged earlier -> must sort AFTER it
            make_pr_item("winboat-org/winboat", 783, "older merge newer update", "2026-06-19T12:23:47Z", "2026-07-22T11:08:03Z"),
            make_pr_item("caelestia-dots/shell", 1593, "newer merge", "2026-06-26T11:47:53Z", "2026-06-26T11:47:54Z"),
            make_pr_item("CachyOS/CachyOS-PKGBUILDS", 2322, "newest merge", "2026-12-22T08:24:39Z", "2026-12-22T08:24:39Z"),
            make_pr_item("Matoking/protontricks", 483, "fourth", "2026-05-20T17:58:50Z", "2026-06-18T10:57:05Z"),
            make_pr_item("Henriklmao/headset-tui", 1, "fifth", "2026-05-19T11:32:26Z", "2026-05-19T11:32:27Z"),
            make_pr_item("davvrakoski/pkgscan", 1, "sixth should be dropped", "2026-04-19T20:37:10Z", "2026-04-19T20:37:10Z"),
        ]

        result = updater.filter_and_sort_prs(items, username="Vikyek", limit=5)
        self.assertEqual(
            [(p["repo"], p["number"]) for p in result],
            [
                ("CachyOS/CachyOS-PKGBUILDS", 2322),
                ("caelestia-dots/shell", 1593),
                ("winboat-org/winboat", 783),
                ("Matoking/protontricks", 483),
                ("Henriklmao/headset-tui", 1),
            ],
        )

    def test_deterministic_tie_breaking_on_equal_merged_at(self) -> None:
        ts = "2026-06-01T12:00:00Z"
        items = [
            make_pr_item("zeta/repo", 10, "zeta", ts, ts),
            make_pr_item("alpha/repo", 5, "alpha", ts, ts),
        ]
        result = updater.filter_and_sort_prs(items)
        self.assertEqual([p["repo"] for p in result], ["alpha/repo", "zeta/repo"])

    def test_empty_state_rendering(self) -> None:
        rendered = updater.render_contributions([])
        self.assertEqual(rendered, updater.EMPTY_STATE_MESSAGE)


class MarkdownEscapingTests(unittest.TestCase):
    def test_escapes_special_markdown_and_collapses_whitespace(self) -> None:
        raw = "fix [core] (v2)\n\t*bold* _under_ `code` <tag> a|b \\path ~tilde #12"
        formatted = updater.format_title(raw, max_length=200)
        self.assertNotIn("\n", formatted)
        self.assertNotIn("\t", formatted)
        self.assertEqual(
            formatted,
            r"fix \[core\] \(v2\) \*bold\* \_under\_ \`code\` \<tag\> a\|b \\path \~tilde \#12",
        )

    def test_truncates_before_escaping_so_escapes_stay_intact(self) -> None:
        raw = "fix: [important] brackets and many extra trailing words here"
        formatted = updater.format_title(raw, max_length=32)
        self.assertEqual(formatted, r"fix: \[important\] brackets and…")

        # Cutting right across a markdown-escapable char must not leave a trailing backslash.
        edge = updater.format_title("abcde[xyz]", max_length=7)
        self.assertEqual(edge, r"abcde\[…")
        self.assertFalse(edge.endswith("\\…"))


class MarkerAndSectionTests(unittest.TestCase):
    def test_preserves_surrounding_content_verbatim(self) -> None:
        readme = (
            "# Header\n\n"
            "Keep me untouched.\n\n"
            f"{updater.START_MARKER}\n"
            "old content\n"
            f"{updater.END_MARKER}\n\n"
            "Footer stays identical.\n"
        )
        updated = updater.replace_section(readme, "* new entry")
        expected = (
            "# Header\n\n"
            "Keep me untouched.\n\n"
            f"{updater.START_MARKER}\n"
            "* new entry\n"
            f"{updater.END_MARKER}\n\n"
            "Footer stays identical.\n"
        )
        self.assertEqual(updated, expected)

    def test_missing_markers_raise_clear_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "Missing start marker"):
            updater.replace_section(f"{updater.END_MARKER}\n", "body")
        with self.assertRaisesRegex(ValueError, "Missing end marker"):
            updater.replace_section(f"{updater.START_MARKER}\n", "body")

    def test_duplicate_or_out_of_order_markers_raise_clear_error(self) -> None:
        dup_start = f"{updater.START_MARKER}\n{updater.START_MARKER}\n{updater.END_MARKER}\n"
        with self.assertRaisesRegex(ValueError, "Duplicate start marker"):
            updater.replace_section(dup_start, "body")

        dup_end = f"{updater.START_MARKER}\n{updater.END_MARKER}\n{updater.END_MARKER}\n"
        with self.assertRaisesRegex(ValueError, "Duplicate end marker"):
            updater.replace_section(dup_end, "body")

        swapped = f"{updater.END_MARKER}\n{updater.START_MARKER}\n"
        with self.assertRaisesRegex(ValueError, "out of order"):
            updater.replace_section(swapped, "body")


class ApiFailureTests(unittest.TestCase):
    def test_http_error_fails_without_overwriting_readme(self) -> None:
        original = (
            "# Profile\n"
            f"{updater.START_MARKER}\n"
            "* existing entry\n"
            f"{updater.END_MARKER}\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            readme_path = Path(tmpdir) / "README.md"
            readme_path.write_text(original, encoding="utf-8")

            def failing_opener(req, timeout=20):
                raise urllib.error.HTTPError(
                    req.full_url,
                    503,
                    "Service Unavailable",
                    hdrs=None,
                    fp=io.BytesIO(b'{"message":"rate limited"}'),
                )

            with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                updater.update_readme(
                    readme_path,
                    fetcher=lambda **kw: updater.fetch_merged_upstream_prs(
                        opener=failing_opener, **kw
                    ),
                )

            self.assertEqual(readme_path.read_text(encoding="utf-8"), original)

    def test_invalid_json_fails_without_overwriting_readme(self) -> None:
        original = (
            "# Profile\n"
            f"{updater.START_MARKER}\n"
            "* existing entry\n"
            f"{updater.END_MARKER}\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            readme_path = Path(tmpdir) / "README.md"
            readme_path.write_text(original, encoding="utf-8")

            class FakeResponse:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return b"{not valid json"

            with self.assertRaisesRegex(RuntimeError, "Invalid JSON"):
                updater.update_readme(
                    readme_path,
                    fetcher=lambda **kw: updater.fetch_merged_upstream_prs(
                        opener=lambda req, timeout=20: FakeResponse(), **kw
                    ),
                )

            self.assertEqual(readme_path.read_text(encoding="utf-8"), original)

    def test_main_exits_nonzero_with_stderr_on_api_failure(self) -> None:
        original = (
            "# Profile\n"
            f"{updater.START_MARKER}\n"
            "* existing entry\n"
            f"{updater.END_MARKER}\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            readme_path = Path(tmpdir) / "README.md"
            readme_path.write_text(original, encoding="utf-8")

            orig_fetcher = updater.fetch_merged_upstream_prs
            updater.fetch_merged_upstream_prs = lambda **kw: (_ for _ in ()).throw(
                RuntimeError("network down")
            )
            stderr_buf = io.StringIO()
            old_stderr = sys.stderr
            try:
                sys.stderr = stderr_buf
                code = updater.main(["--readme", str(readme_path)])
            finally:
                sys.stderr = old_stderr
                updater.fetch_merged_upstream_prs = orig_fetcher

            self.assertEqual(code, 1)
            self.assertIn("network down", stderr_buf.getvalue())
            self.assertEqual(readme_path.read_text(encoding="utf-8"), original)

    def test_noop_returns_false_and_preserves_readme(self) -> None:
        item = make_pr_item(
            "org/repo",
            42,
            "fix bug",
            "2026-06-01T00:00:00Z",
            "2026-06-01T00:00:00Z",
        )
        rendered = updater.render_contributions(updater.filter_and_sort_prs([item]))
        original = (
            "# Profile\n"
            f"{updater.START_MARKER}\n"
            f"{rendered}\n"
            f"{updater.END_MARKER}\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            readme_path = Path(tmpdir) / "README.md"
            readme_path.write_text(original, encoding="utf-8")
            changed = updater.update_readme(readme_path, fetcher=lambda **kw: [item])
            self.assertFalse(changed)
            self.assertEqual(readme_path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
