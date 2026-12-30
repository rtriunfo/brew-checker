"""Tests for scripts/changelog.py, which the release workflow relies on."""

import importlib.util
import pathlib
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("changelog", _ROOT / "scripts" / "changelog.py")
changelog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(changelog)

SAMPLE = """# Changelog

## [Unreleased]

### Added

- New `thing`.

## [0.1.0] - 2026-01-01

- First.

## Earlier

- Old.
"""


class ChangelogTest(unittest.TestCase):
    def test_release_moves_unreleased_into_version(self):
        text, body = changelog.release(SAMPLE, "0.2.0", "2026-02-02")
        self.assertEqual(body, "### Added\n\n- New `thing`.")
        self.assertIn("## [Unreleased]\n\n## [0.2.0] - 2026-02-02\n\n### Added\n\n"
                      "- New `thing`.\n\n## [0.1.0] - 2026-01-01\n", text)
        self.assertEqual(changelog.notes(text, "0.2.0"), body)

    def test_notes_stop_at_any_next_heading(self):
        self.assertEqual(changelog.notes(SAMPLE, "0.1.0"), "- First.")

    def test_refuses_empty_unreleased_and_existing_or_unknown_version(self):
        released, _ = changelog.release(SAMPLE, "0.2.0", "2026-02-02")
        with self.assertRaisesRegex(changelog.ChangelogError, "empty"):
            changelog.release(released, "0.3.0", "2026-03-03")
        with self.assertRaisesRegex(changelog.ChangelogError, "already"):
            changelog.release(SAMPLE, "0.1.0", "2026-02-02")
        with self.assertRaisesRegex(changelog.ChangelogError, "no "):
            changelog.notes(SAMPLE, "9.9.9")

    def test_real_changelog_has_an_unreleased_heading(self):
        text = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        changelog._section(text, "Unreleased")


if __name__ == "__main__":
    unittest.main()
