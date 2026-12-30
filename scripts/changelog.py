#!/usr/bin/env python3
"""Move CHANGELOG.md's Unreleased section into a version, or read one back.

    changelog.py release X.Y.Z NOTES_FILE   # Unreleased -> [X.Y.Z] - today
    changelog.py notes X.Y.Z NOTES_FILE     # read an existing version's entry

Both write the entry's text to NOTES_FILE, which the release workflow puts at the
top of the GitHub release. Plain stdlib, and it only edits files; git and
publishing belong to the workflow.
"""

import argparse
import datetime
import pathlib
import re
import sys

_CHANGELOG = pathlib.Path(__file__).resolve().parent.parent / "CHANGELOG.md"


class ChangelogError(Exception):
    pass


def _section(text, name):
    """(start, end) of the body below the `## [name]` heading."""
    head = re.search(r"^## \[%s\].*$" % re.escape(name), text, re.M)
    if not head:
        raise ChangelogError('no "## [%s]" heading' % name)
    end = re.compile(r"^## ", re.M).search(text, head.end())
    return head.end(), end.start() if end else len(text)


def notes(text, version):
    """The body of an existing version's entry."""
    start, end = _section(text, version)
    body = text[start:end].strip()
    if not body:
        raise ChangelogError("the [%s] section is empty" % version)
    return body


def release(text, version, date):
    """(new text, notes) with Unreleased moved under `## [version] - date`."""
    if re.search(r"^## \[%s\]" % re.escape(version), text, re.M):
        raise ChangelogError("there is already a section for %s" % version)
    start, end = _section(text, "Unreleased")
    body = notes(text, "Unreleased")
    new = "%s\n\n## [%s] - %s\n\n%s\n\n%s" % (text[:start], version, date, body, text[end:])
    return new.rstrip("\n") + "\n", body


def main():
    p = argparse.ArgumentParser(description="Release or read a CHANGELOG.md entry.")
    p.add_argument("mode", choices=["release", "notes"])
    p.add_argument("version", help="version without a leading v, e.g. 1.2.3")
    p.add_argument("notes_file", help="path to write the entry's text to")
    args = p.parse_args()

    text = _CHANGELOG.read_text(encoding="utf-8")
    try:
        if args.mode == "release":
            today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
            text, body = release(text, args.version, today)
            _CHANGELOG.write_text(text, encoding="utf-8")
        else:
            body = notes(text, args.version)
    except ChangelogError as exc:
        sys.exit("CHANGELOG.md: %s" % exc)
    pathlib.Path(args.notes_file).write_text(body + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
