#!/usr/bin/env python3
"""
brew-checker — reconcile installed Homebrew casks against the Applications folders.

Two things it surfaces:
  1. MISSING  — a cask is installed (brew thinks so) but its .app is gone from disk.
                These are the discrepancies you want to clean up (e.g. `brew uninstall --cask <name>`
                or `brew reinstall --cask <name>` to restore the app).
  2. UNTRACKED — a .app in your Applications folder that no installed cask owns.
                These are candidates to migrate to a cask so brew can manage them.

Read-only. Nothing is modified; it only reports.
"""

import argparse
import datetime
import json
import os
import socket
import subprocess
import sys

# Oldest Python we support: stock macOS's `python3` (Command Line Tools) is 3.9.
# Kept in sync with _MIN_PYTHON in brew-checker-tui.py, ruff.toml's
# target-version and the oldest Python in .github/workflows/test.yml.
MIN_PYTHON = (3, 9)
if sys.version_info < MIN_PYTHON:
    sys.exit("brew-checker needs Python %d.%d or newer (this is %s)"
             % (MIN_PYTHON + (sys.version.split()[0],)))

VERSION = "0.3.1"

# Which directories count as the "Applications" folders to scan. Overridable via
# BREW_CHECKER_APP_DIRS (colon-separated) so the CLI can be exercised hermetic in
# tests / scripts without touching the real /Applications — unset behaves exactly
# as before.
_DEFAULT_APP_DIRS = ["/Applications", os.path.expanduser("~/Applications")]


def _resolve_app_dirs():
    raw = os.environ.get("BREW_CHECKER_APP_DIRS")
    if raw:
        return [p for p in raw.split(":") if p]
    return list(_DEFAULT_APP_DIRS)


APP_DIRS = _resolve_app_dirs()


class BrewCheckerError(Exception):
    """Raised for user-facing input/data errors (a bad/missing backup, ...).

    The engine raises this instead of printing to stdout or exiting, so callers
    (CLI and TUI) decide how to surface it. The CLI turns it into a clean error
    message + non-zero exit; the TUI shows it in its log pane.
    """


# ANSI colours (skipped when stdout isn't a TTY). Resolved lazily so that
# *importing* the module has no side effects — the CLI sets these at the top of
# main(); the TUI never needs them.
RED = GREEN = YELLOW = DIM = BOLD = RESET = ""


def _set_colours(stream):
    """Configure the ANSI colour globals for a given output stream."""
    global RED, GREEN, YELLOW, DIM, BOLD, RESET
    if stream.isatty():
        RED, GREEN, YELLOW, DIM, BOLD, RESET = (
            "\033[31m", "\033[32m", "\033[33m", "\033[2m", "\033[1m", "\033[0m",
        )
    else:
        RED = GREEN = YELLOW = DIM = BOLD = RESET = ""


def log(msg, end="\n"):
    """Progress feedback on stderr so it stays out of redirected report output."""
    print(msg, end=end, file=sys.stderr, flush=True)


def run(cmd, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def installed_casks():
    out = run(["brew", "list", "--cask"]).stdout.split()
    return sorted(out)


def installed_formulae():
    """Explicitly-installed formulae only (leaves), excluding pulled-in deps."""
    out = run(["brew", "leaves", "--installed-on-request"]).stdout.split()
    return sorted(out)


def installed_taps():
    out = run(["brew", "tap"]).stdout.split()
    return sorted(out)


# --- backup / restore ------------------------------------------------------
# A backup is a portable snapshot of what you explicitly installed, so it can be
# recreated on another machine. It's plain data (JSON) — writing one doesn't
# touch brew; only the TUI's restore actually installs anything.
SCHEMA = 2

# Where the TUI keeps its snapshots so they accumulate and can be browsed.
BACKUP_DIR = os.path.expanduser("~/.brew-checker/backups")


def default_backup_path():
    """A timestamped path in the backup store (time in the name avoids clashes)."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    return os.path.join(BACKUP_DIR, f"brew-backup-{socket.gethostname()}-{stamp}.json")


def list_backups():
    """Every readable backup in BACKUP_DIR, newest first.

    Returns [(path, meta, n_formulae, n_casks, n_taps, n_apps), …].
    Unreadable/foreign JSON files are skipped (this is tolerant, unlike
    load_backup which hard-exits).
    """
    if not os.path.isdir(BACKUP_DIR):
        return []
    entries = []
    for name in os.listdir(BACKUP_DIR):
        if not name.endswith(".json"):
            continue
        path = os.path.join(BACKUP_DIR, name)
        try:
            with open(path) as f:
                obj = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict) or "formulae" not in obj or "casks" not in obj:
            continue
        entries.append((path, obj.get("meta", {}),
                        len(obj["formulae"]), len(obj["casks"]),
                        len(obj.get("taps", [])), len(obj.get("apps", []))))
    entries.sort(key=lambda e: os.path.getmtime(e[0]), reverse=True)
    return entries


def snapshots_match(a, b):
    """True if two backups have identical inventories (ignoring meta host/date).

    Compares taps/formulae/casks/apps as sets — order and duplicates don't matter.
    """
    return all(set(a.get(k, [])) == set(b.get(k, []))
               for k in ("taps", "formulae", "casks", "apps"))


def latest_backup(host=None):
    """The newest store backup as (path, obj), optionally restricted to one host.

    Returns None when the store has no matching backup. Skips files that turn
    unreadable between listing and loading (tolerant, like list_backups).
    """
    for path, meta, *_ in list_backups():  # newest first
        if host is not None and meta.get("host") != host:
            continue
        try:
            with open(path) as f:
                return path, json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
    return None


def store_snapshot(backup=None):
    """Save a snapshot into the store, deduped against the latest same-host backup.

    If the current inventory matches the latest existing backup from the same
    host, this is a no-op on disk — the existing file's mtime is bumped (so it
    still sorts as newest) but nothing is written or deleted. Otherwise a new
    timestamped snapshot is written and the older ones are left in place as
    history. Returns (path, created): created is False when nothing changed
    (path points at the existing file), True when a new snapshot was written.

    The no-op-on-unchanged behaviour is deliberate: it keeps repeated/automated
    runs from churning the store, which matters when the store is a git repo
    (see snapshot-sync.sh) — an unchanged run leaves the working tree clean, so
    commits only happen on real inventory changes. An mtime bump is invisible to
    git, so it doesn't dirty the tree.
    """
    if backup is None:
        backup = build_backup()
    prev = latest_backup(host=backup.get("meta", {}).get("host"))
    if prev is not None and snapshots_match(backup, prev[1]):
        try:
            os.utime(prev[0], None)  # mark "seen now" without touching content
        except OSError:
            pass
        return prev[0], False
    path = default_backup_path()
    write_backup(backup, path)
    return path, True


def build_backup():
    """Snapshot the current machine's explicit formulae, casks, taps, and the
    untracked .app bundles on disk.

    The `apps` list is a read-only *log* of applications no cask owns (App Store
    apps, hand-installed .apps, …). brew-checker can't install or remove them; it
    records them so a snapshot doubles as a record of what was on the machine.
    Computing it needs the same bulk `brew info` call the reconcile report uses,
    so this is slower than a taps/formulae/casks-only snapshot.
    """
    return {
        "schema": SCHEMA,
        "meta": {
            "host": socket.gethostname(),
            "date": datetime.datetime.now().isoformat(),
        },
        "taps": installed_taps(),
        "formulae": installed_formulae(),
        "casks": installed_casks(),
        "apps": untracked_apps(),
    }


def backup_json(obj):
    """Return a backup/snapshot dict serialized as indented JSON text."""
    return json.dumps(obj, indent=2)


def write_backup(obj, path):
    """Write a backup as JSON to `path` (creating any parent dirs).

    Never writes to stdout — if a caller wants the bytes on stdout it should use
    `backup_json` and print itself. Keeping this function side-effect-free lets
    the TUI and scripts call it without worrying about stdout corruption.
    """
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w") as f:
        f.write(backup_json(obj) + "\n")


def load_backup(path):
    """Read and validate a backup file. Raises BrewCheckerError on bad input."""
    try:
        with open(path) as f:
            obj = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise BrewCheckerError(f"cannot read backup {path}: {e}")
    if not isinstance(obj, dict) or "formulae" not in obj or "casks" not in obj:
        raise BrewCheckerError(
            f"{path} doesn't look like a brew-checker backup "
            "(missing 'formulae'/'casks').")
    return obj


def diff_backup(backup):
    """Compare a backup against what's installed now.

    Returns {kind: (missing, extra)} for kind in taps/formulae/casks/apps, where
    `missing` = in the backup but not present here and `extra` = present here but
    absent from the backup. For taps/formulae/casks `missing` items are restore
    candidates; for `apps` the diff is informational only — those .apps aren't
    brew-managed, so `missing` just means "recorded but no longer on disk". The
    apps `extra` isn't meaningful (it's the machine's *full* app set minus the
    backup's untracked subset, so it includes cask-owned apps) — callers ignore it.
    """
    current = {
        "taps": set(installed_taps()),
        "formulae": set(installed_formulae()),
        "casks": set(installed_casks()),
        "apps": present_apps(),
    }
    result = {}
    for kind, have in current.items():
        want = set(backup.get(kind, []))
        result[kind] = (sorted(want - have), sorted(have - want))
    return result


def diff_snapshots(a, b):
    """Compare two backup dicts against each other (neither is the live machine).

    Returns {kind: (only_in_a, only_in_b)} for kind in taps/formulae/casks — each
    a sorted list of items present in one snapshot but not the other. "apps" is
    included ONLY when both dicts record apps (schema-2): a schema-1 file has no
    apps list, so pairing it against a schema-2 file would wrongly report all of
    the latter's apps as differences — better to omit apps entirely there.
    """
    result = {}
    for kind in ("taps", "formulae", "casks"):
        sa, sb = set(a.get(kind, [])), set(b.get(kind, []))
        result[kind] = (sorted(sa - sb), sorted(sb - sa))
    if "apps" in a and "apps" in b:
        sa, sb = set(a["apps"]), set(b["apps"])
        result["apps"] = (sorted(sa - sb), sorted(sb - sa))
    return result


def _parse_apps(cask):
    """The .apps a cask installs, as absolute paths where brew reports them.

    `target` is where brew put the app, so it reflects a custom `--appdir` and any
    rename in the cask. Without it, fall back to the bare name.
    """
    apps = []
    for art in cask.get("artifacts", []):
        if isinstance(art, dict) and "app" in art:
            target = art.get("target")
            if isinstance(target, str) and target:
                apps.append(target)
            else:
                apps += [a for a in art["app"] if isinstance(a, str)]
    return apps


def cask_apps(tokens):
    """Return ({token: [app paths or names]}, [uninspectable tokens]).

    Tries one bulk `brew info` call; if that fails (e.g. an untrusted third-party
    tap refuses to load), falls back to querying each cask individually so one bad
    cask can't blank the whole report. Tokens that still can't be read are returned
    separately so they show up as 'unknown' rather than silently vanishing.
    """
    if not tokens:
        return {}, []

    # One bulk `brew info` is far faster than per-cask calls (brew is slow to start).
    # A single unreadable cask (e.g. an untrusted tap) makes the whole call fail, so
    # we drop the offending token named in the error and retry — a couple of calls
    # total instead of one per cask.
    remaining, unknown = list(tokens), []
    while remaining:
        bulk = run(["brew", "info", "--cask", "--json=v2", *remaining], check=False)
        if bulk.returncode == 0:
            data = json.loads(bulk.stdout)
            return {c["token"]: _parse_apps(c) for c in data["casks"]}, unknown

        # Figure out which cask brew refused, drop it, and retry the rest in bulk.
        bad = [t for t in remaining if t in bulk.stderr]
        if not bad:
            return {}, remaining  # can't isolate the culprit — give up on the batch
        unknown += bad
        remaining = [t for t in remaining if t not in bad]

    return {}, unknown


def present_apps():
    """Set of .app basenames present across the Applications folders."""
    found = set()
    for d in APP_DIRS:
        if os.path.isdir(d):
            found.update(e for e in os.listdir(d) if e.endswith(".app"))
    return found


def app_exists(app):
    """Whether an app is on disk: at its own path (if absolute, as brew reports it)
    or, for apps moved since install, by name in any of the Applications folders."""
    if os.path.isabs(app) and os.path.exists(app):
        return True
    name = os.path.basename(app)
    return any(os.path.exists(os.path.join(d, name)) for d in APP_DIRS)


def reconcile(tokens=None):
    """Reconcile installed casks against the Applications folders.

    This is the single home of the detection algorithm, shared by the CLI and
    the TUI (which must not re-derive it). Returns a dict with:
      casks_installed : number of casks considered,
      missing         : [(token, [gone app, …]), …] — cask installed, app not on disk
      untracked       : sorted `.app` basenames with no owning cask,
      no_app_casks    : tokens that install no `.app` (fonts/CLIs/drivers),
      uninspectable   : tokens brew couldn't read (e.g. untrusted tap),
      owned_apps      : every `.app` basename an inspected cask is responsible for.
    """
    tokens = list(tokens) if tokens is not None else installed_casks()
    mapping, unknown = cask_apps(tokens)
    missing, owned, no_app_casks = [], set(), []
    for token in tokens:
        if token in unknown:
            continue
        apps = mapping.get(token, [])
        if not apps:
            no_app_casks.append(token)
            continue
        owned.update(os.path.basename(a) for a in apps)
        gone = [os.path.basename(a) for a in apps if not app_exists(a)]
        if gone:
            missing.append((token, gone))
    missing.sort()
    return {
        "casks_installed": len(tokens),
        "missing": missing,
        "untracked": sorted(present_apps() - owned),
        "no_app_casks": no_app_casks,
        "uninspectable": unknown,
        "owned_apps": owned,
    }


def owned_apps(tokens=None):
    """Set of every .app basename an installed cask is responsible for."""
    return reconcile(tokens)["owned_apps"]


def untracked_apps():
    """Sorted .app basenames on disk that no installed cask owns (a log only)."""
    return reconcile()["untracked"]


def parse_args():
    p = argparse.ArgumentParser(
        description="Reconcile installed Homebrew casks against the Applications folders.",
        epilog="With no flag, both sections are shown. Pass a flag to show only that one.",
    )
    p.add_argument("--version", action="version", version=f"brew-checker {VERSION}",
                   help="show version and exit")
    p.add_argument("-m", "--missing", action="store_true",
                   help="show only casks whose .app is missing from disk")
    p.add_argument("-u", "--untracked", action="store_true",
                   help="show only apps on disk with no owning cask")
    p.add_argument("--export", nargs="?", const="-", metavar="FILE",
                   help="write a backup of installed formulae/casks/taps as JSON "
                        "(to FILE, or stdout if omitted)")
    p.add_argument("--snapshot", action="store_true",
                   help="save a snapshot into the store (~/.brew-checker/backups), "
                        "deduped against the latest same-host backup: refreshes "
                        "that file's date if nothing changed, else writes a new one "
                        "(exit 0 = unchanged, 10 = new backup written)")
    p.add_argument("--diff", metavar="FILE",
                   help="show what a backup FILE has that this machine doesn't (and vice versa)")
    p.add_argument("--diff-snapshots", nargs=2, metavar=("BEFORE", "AFTER"),
                   help="show what changed (ADDED/REMOVED) from one snapshot file "
                        "to another (chronological baseline → target)")
    p.add_argument("--json", action="store_true",
                   help="emit JSON instead of text (applies to any report mode; "
                        "-m/-u are ignored — the JSON always includes everything, "
                        "filter it downstream with jq)")
    args = p.parse_args()
    # Default (no flag) = show everything.
    if not (args.missing or args.untracked):
        args.missing = args.untracked = True
    return args


def report_diff(backup, as_json=False):
    """Print (or, if as_json, emit as JSON) the backup ⇄ machine diff.

    Returns True if anything is missing.
    """
    meta = backup.get("meta", {})
    tag = f"{meta.get('host', '?')} · {meta.get('date', '?')}"
    diff = diff_backup(backup)
    any_missing = any(diff[kind][0] for kind in ("taps", "formulae", "casks"))

    if as_json:
        out = {"backup": tag}
        for kind in ("taps", "formulae", "casks"):
            missing, extra = diff[kind]
            out[kind] = {"missing": missing, "extra": extra}
        if "apps" in backup:
            app_missing, _ = diff["apps"]
            out["apps"] = {"missing": app_missing}
        json.dump(out, sys.stdout, indent=2)
        print()
        return any_missing

    print(f"{BOLD}Backup ⇄ this machine{RESET}  {DIM}(backup: {tag}){RESET}\n")
    labels = {"taps": "taps", "formulae": "formulae", "casks": "casks"}
    for kind in ("taps", "formulae", "casks"):
        missing, extra = diff[kind]
        print(f"{BOLD}{RED}MISSING {labels[kind]} — in backup, not installed here "
              f"({len(missing)}){RESET}")
        for name in missing:
            print(f"  {RED}✗{RESET} {name}")
        print(f"{BOLD}{YELLOW}EXTRA {labels[kind]} — installed here, not in backup "
              f"({len(extra)}){RESET}")
        for name in extra:
            print(f"  {YELLOW}?{RESET} {name}")
        print()
    # Untracked apps are a log, not restore candidates — only "in backup, gone
    # now" is meaningful (the machine's full app set includes cask-owned apps that
    # were never in this untracked list, so a machine-side "extra" isn't useful).
    if "apps" in backup:
        app_missing, _ = diff["apps"]
        print(f"{BOLD}{RED}APPS in backup, not on disk now — untracked, not "
              f"restorable ({len(app_missing)}){RESET}")
        for name in app_missing:
            print(f"  {RED}✗{RESET} {name}")
        print()
    if any_missing:
        print(f"{DIM}Install the missing items from the TUI's backup view: "
              f"run-tui.sh <backup.json>{RESET}")
    return any_missing


def report_snapshot_diff(before, after, as_json=False):
    """Print (or, if as_json, emit as JSON) the diff between two snapshots.

    Returns True if anything differs. Framed chronologically: `before` is the
    baseline, `after` the target. ADDED = in `after` but not `before`; REMOVED =
    in `before` but not `after`. Apps are shown only when both snapshots record
    them (see diff_snapshots).
    """
    def tag(b):
        m = b.get("meta", {})
        return f"{m.get('host', '?')} · {m.get('date', '?')}"

    diff = diff_snapshots(before, after)
    changed = any(diff[kind][0] or diff[kind][1] for kind in diff)

    if as_json:
        out = {"before": tag(before), "after": tag(after)}
        for kind in ("taps", "formulae", "casks", "apps"):
            if kind not in diff:
                continue
            removed, added = diff[kind]
            out[kind] = {"added": added, "removed": removed}
        json.dump(out, sys.stdout, indent=2)
        print()
        return changed

    print(f"{BOLD}Snapshot diff{RESET}  {DIM}({tag(before)}  →  {tag(after)}){RESET}\n")
    for kind in ("taps", "formulae", "casks", "apps"):
        if kind not in diff:
            continue  # apps absent from a schema-1 snapshot
        removed, added = diff[kind]
        print(f"{BOLD}{GREEN}ADDED {kind} — in {tag(after)}, not before "
              f"({len(added)}){RESET}")
        for name in added:
            print(f"  {GREEN}+{RESET} {name}")
        print(f"{BOLD}{RED}REMOVED {kind} — in {tag(before)}, not after "
              f"({len(removed)}){RESET}")
        for name in removed:
            print(f"  {RED}-{RESET} {name}")
        print()
    if not changed:
        print(f"{GREEN}snapshots are identical{RESET}")
    return changed


def main(args):
    # The CLI's report functions need the colour codes for *its* stdout stream;
    # resolve them here (lazily) so importing the module has no side effects.
    _set_colours(sys.stdout)

    # Backup / diff modes short-circuit the reconcile report.
    if args.export is not None:
        log("Building backup…")
        backup = build_backup()
        if args.export in (None, "-"):
            print(backup_json(backup))
        else:
            write_backup(backup, args.export)
            log(f"  wrote {args.export}")
        sys.exit(0)
    if args.snapshot:
        log("Building snapshot…")
        path, created = store_snapshot()
        # One machine-readable line to stdout for scripts; detail/exit code convey
        # whether anything changed (10) or the existing file was just refreshed (0).
        if created:
            log(f"  changes detected — wrote {path}")
            print(f"created {path}")
            sys.exit(10)
        log(f"  no changes — refreshed {path}")
        print(f"unchanged {path}")
        sys.exit(0)
    if args.diff is not None:
        log("Diffing backup against this machine…")
        sys.exit(1 if report_diff(load_backup(args.diff), as_json=args.json) else 0)
    if args.diff_snapshots is not None:
        log("Diffing two snapshots…")
        before, after = (load_backup(p) for p in args.diff_snapshots)
        sys.exit(1 if report_snapshot_diff(before, after, as_json=args.json) else 0)

    # "Focused" mode = user asked for exactly one section; drop the header/footers
    # so the output is just that list.
    focused = args.missing ^ args.untracked

    log("Listing installed casks…")
    result = reconcile()
    n_casks = result["casks_installed"]
    missing = result["missing"]
    untracked = result["untracked"]
    no_app_casks = result["no_app_casks"]
    unknown = result["uninspectable"]
    log(f"  {n_casks} casks installed")
    log("Scanning Applications folders…")

    # ---- report ----
    if args.json:
        out = {
            "casks_installed": n_casks,
            "missing": [{"token": t, "apps": gone} for t, gone in missing],
            "untracked": untracked,
            "no_app_casks": len(no_app_casks),
            "uninspectable": unknown,
        }
        json.dump(out, sys.stdout, indent=2)
        print()
        sys.exit(1 if missing else 0)

    if not focused:
        print(f"{BOLD}Homebrew cask ⇄ Applications reconciliation{RESET}")
        print(f"{DIM}{n_casks} casks installed · checking {', '.join(APP_DIRS)}{RESET}\n")

    if args.missing:
        print(f"{BOLD}{RED}MISSING — cask installed but app not on disk ({len(missing)}){RESET}")
        if missing:
            for token, gone in sorted(missing):
                print(f"  {RED}✗{RESET} {token:<28} {DIM}→ {', '.join(gone)}{RESET}")
            print(f"  {DIM}Fix: brew reinstall --cask <name>   (restore)"
                  f"   |   brew uninstall --cask <name>   (drop){RESET}")
        else:
            print(f"  {GREEN}none — every app-installing cask has its app{RESET}")
        print()

    if args.untracked:
        print(f"{BOLD}{YELLOW}UNTRACKED — app on disk with no owning cask ({len(untracked)}){RESET}")
        if untracked:
            for app in untracked:
                print(f"  {YELLOW}?{RESET} {app}")
            print(f"  {DIM}Consider: brew search --cask <name>  then  brew install --cask <name>{RESET}")
        else:
            print(f"  {GREEN}none{RESET}")
        print()

    if not focused:
        print(f"{DIM}({len(no_app_casks)} casks install no .app — fonts/CLIs/drivers — not checked){RESET}")

        if unknown:
            print(f"\n{BOLD}{YELLOW}UNINSPECTABLE — couldn't read cask (untrusted tap?) ({len(unknown)}){RESET}")
            for token in unknown:
                print(f"  {YELLOW}!{RESET} {token}")
            print(f"  {DIM}These aren't checked. Trust with: brew trust <tap>{RESET}")

    # exit non-zero if there are discrepancies, so it's usable in automation
    sys.exit(1 if missing else 0)


if __name__ == "__main__":
    try:
        main(parse_args())
    except subprocess.CalledProcessError as e:
        print(f"error running: {' '.join(e.cmd)}\n{e.stderr}", file=sys.stderr)
        sys.exit(2)
    except BrewCheckerError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
