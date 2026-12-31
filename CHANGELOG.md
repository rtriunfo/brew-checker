# Changelog

All notable changes to this project are documented here. Format based on
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/), with versions matching
the `VERSION` constant in `brew-checker.py`.

## [Unreleased]

## [0.3.1] - 2026-12-31

### Fixed

- Casks installed to a custom folder (brew's `--appdir`, e.g. on an external
  volume) are no longer reported as MISSING. Apps are now looked up at the path
  brew installed them to, which also handles casks that rename their app.

## [0.3.0] - 2026-12-31

### Added

- **Remove and reinstall from the Casks and Formulae views.** Select rows with
  `space`, then press `d` to remove or `r` to reinstall. Selected formulae are
  removed together, so a package and its dependency can go in one step. The
  confirmation notes that brew also removes dependencies nothing else needs.

### Changed

- **Backup history lists the most recent snapshot first.** Each delta is still
  against the snapshot taken before it; undated snapshots go last.
- The `d` key is labelled "Remove" (was "Drop") in the Reconcile view.

### Fixed

- Filtering with `/` no longer hides the tick on rows that are still selected.

### CI

- Bump `actions/checkout` v4 → v7 and `actions/setup-python` v5 → v7 (Node 24
  runtime; clears the Node 20 deprecation warnings).
- Dependabot (`.github/dependabot.yml`) opens a monthly grouped PR for action
  updates.
- `release.yml` runs in a `release` concurrency group so overlapping
  dispatches queue instead of racing on the next tag.

## [0.2.1] - 2026-10-12

Guard rails so a Python-version slip like the 0.2.0 fix can't ship again.

### Changed

- **Homebrew formula pins its interpreter.** It now `depends_on "python@3.15"`
  and installs both programs under `libexec`, with `bin/` wrappers that run
  them on that Python — no longer on whatever `python3` is first on `PATH`.
- **Clear error on too-old Python.** The CLI and TUI exit with
  `needs Python 3.9 or newer (this is X)` instead of a traceback. 3.9 is the
  declared floor (`MIN_PYTHON`).

### Added

- **CI** (`.github/workflows/test.yml`): the full suite, including the
  headless TUI tests, on Python 3.9 (the floor) and 3.15 (the formula's) for
  every push/PR, plus `ruff check` (`ruff.toml`, targeting py39).
- **Release gating** (`release.yml`): runs that test workflow first, then
  smoke-tests the built `brew-checker.py` and `brew-checker-tui` on both
  Pythons *before* the version bump is committed, tagged or published.
- `PythonFloorTest` keeps the floor in sync across the engine, TUI,
  `ruff.toml` and the CI matrix, and the formula's Python in the matrix.

## [0.2.0] - 2026-10-12

### Fixed

- **TUI crashed on launch under Python 3.9.** The bundled `brew-checker-tui`
  runs on whatever `python3` is first on `PATH` (shebang `/usr/bin/env python3`),
  which on stock macOS is the Command Line Tools' Python 3.9. The TUI used PEP 604
  `X | None` unions, which 3.9 can't evaluate at runtime — fatally in the
  `BackupPickerScreen(ModalScreen[str | None])` class base, raising
  `TypeError: unsupported operand type(s) for |` at import. The TUI now uses
  `from __future__ import annotations` for its annotations and `Optional[str]` in
  that runtime-evaluated base, so it starts on Python 3.9+.

### Architecture (engine + TUI)

- **Single detection home.** The MISSING/UNTRACKED/UNINSPECTABLE reconciliation
  algorithm now lives in one place, `reconcile()` in `brew-checker.py`, called by
  both the CLI's `main()` and the TUI's `compute_state()`. It was previously
  duplicated in three throwaway copies (engine helpers, the CLI report, and the
  TUI), which could drift. `owned_apps()` / `untracked_apps()` are now thin
  wrappers over it.
- **Clean engine/library boundary.** The reusable module no longer prints or
  exits as a side effect of pure work:
  - `load_backup()` raises a typed `BrewCheckerError` instead of `SystemExit`.
  - `write_backup()` never writes to stdout; callers that want stdout use the new
    `backup_json()`. `--export -` now routes through it explicitly.
  - `cask_apps()` no longer writes progress to stderr.
  - ANSI colour codes are resolved lazily in the CLI (`_set_colours`) instead of
    at import time, so importing the module has no import side effects.
  - The CLI entry point turns `BrewCheckerError` into a clean `error:` line and a
    non-zero exit (no raw tracebacks).
- **TUI uses the shared engine.** `compute_state()` calls `core.reconcile()` and
  catches `core.BrewCheckerError`; it no longer re-derives the detection logic.
- **TUI backup-mode state consolidated.** The compare/history/drill flags are
  cleared through a single `_reset_backup_mode()` method instead of ad hoc
  resets in six places (view switch, load, compare, history, export), removing a
  drift risk where the footer/`U` binding could become inconsistent with the
  active mode.
- **`BREW_CHECKER_APP_DIRS` override.** The Applications-folder list is now
  configurable via the environment (colon-separated) so the CLI can be driven
  hermetic in tests/scripts; unset behaves exactly as before.

### Tests

- Added a stdlib `unittest` suite (no brew, no textual required for most of it):
  - `tests/test_engine.py` — unit tests for `reconcile()`, snapshot/snapshot-diff,
    backup-diff, backup loading, `store_snapshot` de-dup, `snapshots_match`.
  - `tests/test_cli.py` — hermetic end-to-end tests that run the real
    `brew-checker.py` as a subprocess against a fake `brew` shim
    (`tests/fakebrew.py`), covering the untrusted-tap retry path, `-m`/`-u`
    focused modes, `--json` schema, `--export` (file/stdout), `--diff`,
    `--diff-snapshots`, bad-backup error handling, and snapshot exit codes.
  - `tests/test_tui.py` — headless Textual Pilot sessions driving the real TUI
    app (reconcile render, cask upgrades, backup export).
- Added the shared fake-`brew` harness in `tests/fakebrew.py`.

## Earlier (already in the tree)

This changelog is being introduced during the "reconcile()" refactor; the
feature history below is captured from the existing commit log.

- `e5d615f` — Show a formatted date column in the backup history view.
- `efd5a73` — Add a Quick start section to the README.
- `326d361` — Add a descriptive release body (install command + asset
  explanation).
- `96e6600` — Fix release workflow: tolerate no-op version bump on first release.
- `c6d7e4e` — Add Homebrew distribution (version constant + automated release
  pipeline).
- `63ce96e` — Add `--json` report output and the TUI snapshot history view.
- `620d3c7` — Add snapshot-to-snapshot compare (`--diff-snapshots` + TUI compare
  mode).
- `47b32e8` — Add `snapshot-sync.sh` cron wrapper; make unchanged snapshots a
  no-op.
- `143fe2b` — Add de-duplicated store snapshots (`--snapshot`, shared by TUI
  export).
- `41e8f76` — Record untracked apps in backups as a read-only log.
