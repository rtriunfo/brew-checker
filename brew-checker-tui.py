#!/usr/bin/env python3
"""
brew-checker-tui — interactive companion to brew-checker.py.

Same reconciliation (MISSING casks / UNTRACKED apps) as the read-only script,
but in a Textual TUI where you can select rows and act on them:

  MISSING   apps  →  [r] reinstall the cask   |  [d] drop (uninstall) the cask
  UNTRACKED apps  →  [i] search for a matching cask and install it

The detection engine is imported from the original brew-checker.py (left
untouched) — this file only adds the UI and the state-changing actions. Every
brew command is shown and confirmed before it runs, and its output streams into
the log pane on the right.
"""

from __future__ import annotations

import asyncio
import datetime
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
from typing import Optional

# Checked before importing textual so an old interpreter gets a clear message,
# not a traceback from deep inside a dependency. Same floor as the engine's
# MIN_PYTHON (which can't be read yet — the engine is loaded below).
_MIN_PYTHON = (3, 9)
if sys.version_info < _MIN_PYTHON:
    sys.exit("brew-checker-tui needs Python %d.%d or newer (this is %s)"
             % (_MIN_PYTHON + (sys.version.split()[0],)))

from textual import work
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, OptionList, RichLog
from textual.widgets.option_list import Option

# --- reuse the read-only engine from the original script, without touching it ---
_CORE_PATH = pathlib.Path(__file__).with_name("brew-checker.py")
_spec = importlib.util.spec_from_file_location("brew_checker_core", _CORE_PATH)
if _spec is None or _spec.loader is None:  # pragma: no cover
    raise SystemExit(f"cannot locate engine at {_CORE_PATH}")
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)

PIPE = asyncio.subprocess.PIPE
STDOUT = asyncio.subprocess.STDOUT


def compute_state():
    """Run the engine and return (missing, untracked, unknown). Blocking.

    Delegates entirely to the engine's single reconcile() — the TUI must not
    re-derive the detection algorithm.
    """
    result = core.reconcile()
    return result["missing"], result["untracked"], result["uninspectable"]


def compute_upgrades(kind="cask", greedy=False):
    """Return rows of (name, installed_version, latest_or_None, is_outdated).

    `kind` is "cask" or "formula". Outdated packages come first. `latest` is only
    known for outdated ones (for casks brew can't compare :latest / auto-updating
    tokens, so those stay "up to date"). `greedy` only applies to casks. Blocking.
    """
    flag = f"--{kind}"
    json_key = "casks" if kind == "cask" else "formulae"

    versions = {}
    for line in core.run(["brew", "list", flag, "--versions"]).stdout.splitlines():
        parts = line.split()
        if parts:
            versions[parts[0]] = " ".join(parts[1:]) or "—"

    cmd = ["brew", "outdated", flag, "--json=v2"]
    if greedy and kind == "cask":
        cmd.append("--greedy")
    data = json.loads(core.run(cmd).stdout)
    outdated = {p["name"]: p.get("current_version", "?") for p in data.get(json_key, [])}

    rows = []
    for name in sorted(versions):
        if name in outdated:
            rows.append((name, versions[name], outdated[name], True))
    for name in sorted(versions):
        if name not in outdated:
            rows.append((name, versions[name], None, False))
    return rows


def compute_backup_diff(path):
    """Load a backup and diff it against this machine.

    Returns (meta, backup, diff); the full backup is included so the view can show
    every item's status, not just the differences. Blocking.
    """
    backup = core.load_backup(path)
    return backup.get("meta", {}), backup, core.diff_backup(backup)


def compute_compare(path_a, path_b):
    """Load two snapshots and diff them against each other (not the machine).

    Returns (meta_a, meta_b, a, b, diff) where diff = core.diff_snapshots(a, b);
    the full snapshots are returned so the view can label them. Blocking.
    """
    a = core.load_backup(path_a)
    b = core.load_backup(path_b)
    return a.get("meta", {}), b.get("meta", {}), a, b, core.diff_snapshots(a, b)


def _snapshot_sort_key(entry):
    """Sort key for a core.list_backups() entry: parsed meta.date, oldest first.

    Snapshots whose date is missing or unparseable sort before every dated one
    (by file mtime among themselves), so the last entry is always the most recent
    dated snapshot, which the history timeline shows at the top.
    """
    path, meta, *_ = entry
    try:
        return (1, datetime.datetime.fromisoformat(meta.get("date", "")))
    except (TypeError, ValueError):
        return (0, os.path.getmtime(path))


def compute_history():
    """Load every stored snapshot, oldest first, each paired with its diff from
    the previous one. Returns [(meta, backup, delta_or_None), …] where delta is
    core.diff_snapshots(prev, cur) — None for the first (baseline) entry.
    Blocking.
    """
    entries = sorted(core.list_backups(), key=_snapshot_sort_key)
    rows = []
    prev_backup = None
    for path, *_ in entries:
        backup = core.load_backup(path)
        delta = core.diff_snapshots(prev_backup, backup) if prev_backup is not None else None
        rows.append((backup.get("meta", {}), backup, delta))
        prev_backup = backup
    return rows


class ConfirmScreen(ModalScreen[bool]):
    """Yes/No modal that lists the exact commands about to run, plus an optional
    note about side effects the commands themselves don't show."""

    BINDINGS = [
        Binding("y", "yes", "Yes"),
        Binding("n,escape", "no", "No"),
    ]

    def __init__(self, lines, header="Run these commands?", note=""):
        super().__init__()
        self._lines = lines
        self._header = header
        self._note = note

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self._header, id="dialog-title")
            yield Label("\n".join(f"  $ {ln}" for ln in self._lines), id="dialog-body")
            if self._note:
                yield Label(self._note, id="dialog-note")
            with Horizontal(id="dialog-buttons"):
                yield Button("Yes  (y)", variant="success", id="yes")
                yield Button("No  (n)", variant="error", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class BackupPickerScreen(ModalScreen[Optional[str]]):
    """Modal list of saved backups; dismisses with the chosen file's path (or None).

    Supports multi-select deletion: press space to toggle selection on one or more
    backups, then 'd' to delete them (with confirmation). Press enter to load the
    highlighted backup.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("space", "toggle_select", "Select"),
        Binding("d", "delete", "Delete"),
    ]

    def __init__(self, entries, title="Load a backup"):
        super().__init__()
        self._entries = entries  # [(path, meta, n_formulae, n_casks, n_taps, n_apps), …]
        self._selected: set[int] = set()
        self._title = title

    def _option_label(self, idx: int) -> str:
        path, meta, nf, nc, nt, na = self._entries[idx]
        host = meta.get("host", "?")
        date = meta.get("date", "?")
        total = nf + nc + nt + na
        mark = "✔ " if idx in self._selected else "  "
        return f"{mark}{host:<16} {date:<20} {nf}f {nc}c {nt}t {na}a ({total} total)"

    def _refresh_picker(self) -> None:
        picker = self.query_one("#picker", OptionList)
        picker.clear_options()
        for idx in range(len(self._entries)):
            picker.add_option(Option(self._option_label(idx)))

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self._title, id="dialog-title")
            options = [Option(self._option_label(i)) for i in range(len(self._entries))]
            yield OptionList(*options, id="picker")

    def on_mount(self) -> None:
        self.query_one("#picker", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self._entries[event.option_index][0])

    def action_toggle_select(self) -> None:
        picker = self.query_one("#picker", OptionList)
        idx = picker.highlighted
        if idx is None:
            return
        if idx in self._selected:
            self._selected.remove(idx)
        else:
            self._selected.add(idx)
        picker.replace_option_prompt_at_index(idx, self._option_label(idx))

    def action_delete(self) -> None:
        if not self._selected:
            self.notify("Select one or more backups to delete first (space).",
                        severity="warning")
            return
        # push_screen_wait requires a worker context (see _pick_backup), so the
        # confirm-and-delete flow has to run inside one, not directly in the action.
        self._delete_selected()

    @work
    async def _delete_selected(self) -> None:
        filenames = [os.path.basename(self._entries[i][0]) for i in sorted(self._selected)]
        ok = await self.app.push_screen_wait(ConfirmScreen(filenames, header="Delete these backups?"))
        if not ok:
            return
        for idx in sorted(self._selected, reverse=True):
            try:
                os.remove(self._entries[idx][0])
            except OSError as exc:
                self.notify(f"Failed to delete {os.path.basename(self._entries[idx][0])}: {exc}",
                            severity="error")
                continue
        # Remove deleted entries, keeping remaining ones in order
        surviving = [e for i, e in enumerate(self._entries) if i not in self._selected]
        self._entries = surviving
        self._selected.clear()
        if not self._entries:
            self.dismiss(None)
            return
        self._refresh_picker()

    def action_cancel(self) -> None:
        self.dismiss(None)


class BrewCheckerTUI(App):
    TITLE = "brew-checker"
    SUB_TITLE = "cask ⇄ Applications"

    CSS = """
    #main { height: 1fr; }
    #table { width: 3fr; border: round $primary; }
    #log { width: 2fr; border: round $secondary; padding: 0 1; }
    ConfirmScreen { align: center middle; }
    BackupPickerScreen { align: center middle; }
    #dialog {
        width: 80; height: auto; padding: 1 2;
        border: thick $warning; background: $surface;
    }
    #dialog-title { text-style: bold; margin-bottom: 1; }
    #dialog-buttons { height: auto; margin-top: 1; align-horizontal: center; }
    #dialog-buttons Button { margin: 0 2; }
    #picker { height: auto; max-height: 20; }
    #search { display: none; dock: bottom; height: 1; }
    """

    BINDINGS = [
        Binding("v", "switch_view", "View"),
        Binding("1", "goto_casks", "Casks"),
        Binding("2", "goto_formulae", "Formulae"),
        Binding("3", "goto_reconcile", "Reconcile"),
        Binding("4", "goto_backup", "Backup"),
        Binding("slash", "search", "Search"),
        Binding("space", "toggle_select", "Select"),
        Binding("r", "reinstall", "Reinstall"),
        Binding("d", "remove", "Remove"),
        Binding("i", "install", "Install"),
        Binding("m", "toggle_missing", "±Missing"),
        Binding("u", "toggle_untracked", "±Untracked"),
        Binding("U", "upgrade", "Install/Upgrade"),
        Binding("g", "toggle_greedy", "Greedy"),
        Binding("l", "load", "Load"),
        Binding("c", "compare", "Compare"),
        Binding("h", "history", "History"),
        Binding("e", "export", "Export"),
        Binding("f5", "rescan", "Rescan"),
        Binding("q", "quit", "Quit"),
    ]

    COMMAND_PALETTE_DISPLAY = "^p"

    # the ordered set of views cycled through with `v`
    _VIEWS = ["casks", "formulae", "reconcile", "backup"]
    # views where the `U` (apply) action installs/upgrades the selected rows
    _UPGRADE_VIEWS = {"casks", "formulae", "backup"}

    # actions that only make sense in one view (used to gate keys + footer)
    _RECONCILE_ONLY = {"install", "toggle_missing", "toggle_untracked"}

    # views where `r`/`d` reinstall/remove the selected rows:
    # view -> (row-key prefix, brew flag, what to select)
    _PACKAGE_VIEWS = {
        "reconcile": ("m:", "--cask", "MISSING casks"),
        "casks": ("c:", "--cask", "casks"),
        "formulae": ("f:", "--formula", "formulae"),
    }

    def __init__(self, backup_path=None):
        super().__init__()
        self.selected: set[str] = set()
        self.view = "casks"                # one of _VIEWS
        self.show = {"m": True, "u": True}  # which reconcile groups are visible
        self.greedy = False                 # include auto-updating casks in outdated
        self.backup_path = backup_path      # backup file for the restore view (or None)
        self._compare_path: str | None = None  # 2nd snapshot to compare against (or None)
        self._history_mode: bool = False    # browsing the whole store chronologically
        self._history_rows: list | None = None  # cached compute_history() result
        self._history_drill: int | None = None  # index into _history_rows drilled into, or None
        self._missing: list = []
        self._untracked: list = []
        self._unknown: list = []
        self._backup_diff: dict | None = None
        self._all_rows: list[tuple[str | None, tuple[str, ...], str]] = []
        self._filter_query: str = ""
        self._filter_active: bool = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="main"):
            yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
            yield RichLog(id="log", wrap=True, markup=True, highlight=True)
        yield Input(id="search", placeholder="filter rows…")
        yield Footer()

    @property
    def table(self) -> DataTable:
        return self.query_one("#table", DataTable)

    @property
    def log_widget(self) -> RichLog:
        return self.query_one("#log", RichLog)

    @property
    def _comparing(self) -> bool:
        """True when the backup view is showing a snapshot-to-snapshot diff or
        the whole-store history — neither has anything installable."""
        return self.view == "backup" and (self._compare_path is not None
                                           or self._history_mode)

    def _reset_backup_mode(self) -> None:
        """Clear all backup sub-mode state at once (compare / history / drill).

        Every site that exits a backup sub-mode goes through this single method
        so the three flags can't be reset out of order and leave the footer (and
        the `U` key) inconsistent with the mode actually being shown.
        """
        self._compare_path = None
        self._history_mode = False
        self._history_drill = None

    async def on_mount(self) -> None:
        self._configure_columns()
        self.log_widget.write("[dim]1[/]=casks  [dim]2[/]=formulae  [dim]3[/]=reconcile  [dim]4[/]=backup  "
                              "[dim]v[/]=cycle  [dim]/[/]=filter  [dim]space[/]=select  [dim]f5[/]=rescan  [dim]^p[/]=palette  [dim]q[/]=quit")
        await self.refresh_state()

    def check_action(self, action: str, parameters) -> bool | None:
        """Hide view-specific bindings from the footer when they don't apply."""
        if action in self._RECONCILE_ONLY and self.view != "reconcile":
            return None
        if action in ("reinstall", "remove") and self.view not in self._PACKAGE_VIEWS:
            return None
        if action == "upgrade" and (self.view not in self._UPGRADE_VIEWS
                                    or self._comparing):
            return None  # nothing is installable while comparing two snapshots
        if action == "toggle_greedy" and self.view != "casks":
            return None  # greedy is a cask-only concept
        if action in ("export", "load", "compare", "history") and self.view != "backup":
            return None  # backup store actions only belong in the backup view
        return True

    def get_system_commands(self, screen) -> list[SystemCommand]:
        yield from super().get_system_commands(screen)
        for view, label in [
            ("casks", "Casks"),
            ("formulae", "Formulae"),
            ("reconcile", "Reconcile"),
            ("backup", "Backup"),
        ]:
            yield SystemCommand(
                f"Go to: {label}",
                f"Switch to the {label} view",
                lambda v=view: self.action_goto_view(v),
            )

    def _configure_columns(self) -> None:
        self.table.clear(columns=True)
        self.table.add_column(" ", key="sel", width=3)
        if self.view == "reconcile":
            self.table.add_column("type", key="kind", width=10)
            self.table.add_column("name", key="name", width=30)
            self.table.add_column("detail", key="detail")
        elif self.view == "backup":
            self.table.add_column("date" if self._history_mode else "status", key="status", width=10)
            # In history mode "name"/"kind" hold host/summary instead of an item's
            # name/type, so the width that fits short content flips too — the long
            # delta summary needs the unrestricted column, not the fixed-width one.
            self.table.add_column("name", key="name", width=22 if self._history_mode else None)
            self.table.add_column("kind", key="kind", width=None if self._history_mode else 10)
        else:
            self.table.add_column("cask" if self.view == "casks" else "formula",
                                  key="name", width=28)
            self.table.add_column("installed", key="installed", width=22)
            self.table.add_column("latest", key="latest", width=22)
            self.table.add_column("status", key="status")

    async def refresh_state(self) -> None:
        self.selected.clear()
        self.table.loading = True  # spinner overlay so the wait is visibly "working"
        try:
            if self.view == "reconcile":
                self.log_widget.write("[dim]scanning…[/]")
                self._missing, self._untracked, self._unknown = \
                    await asyncio.to_thread(compute_state)
                self._populate()
            elif self.view == "casks":
                self.log_widget.write("[dim]checking cask versions…[/]")
                rows = await asyncio.to_thread(compute_upgrades, "cask", self.greedy)
                self._populate_upgrades(rows, "c", "casks")
            elif self.view == "formulae":
                self.log_widget.write("[dim]checking formula versions…[/]")
                rows = await asyncio.to_thread(compute_upgrades, "formula")
                self._populate_upgrades(rows, "f", "formulae")
            else:  # backup
                await self._refresh_backup()
        finally:
            self.table.loading = False

    async def _refresh_backup(self) -> None:
        self._configure_columns()  # header (date vs. status) depends on _history_mode
        if self._history_mode:
            self.log_widget.write("[dim]loading snapshot history…[/]")
            try:
                rows = await asyncio.to_thread(compute_history)
            except core.BrewCheckerError as exc:  # load_backup raises this on bad/missing files
                self._history_mode = False
                self._configure_columns()
                self.log_widget.write(f"[red]{exc}[/]")
                self.sub_title = "backup — history failed"
                return
            self._history_rows = rows
            self._history_drill = None
            self._populate_history(rows)
            return
        if self._compare_path is not None:
            self.log_widget.write("[dim]comparing snapshots…[/]")
            try:
                meta_a, meta_b, a, b, diff = await asyncio.to_thread(
                    compute_compare, self.backup_path, self._compare_path)
            except core.BrewCheckerError as exc:  # load_backup raises this on bad/missing files
                self._compare_path = None
                self.log_widget.write(f"[red]{exc}[/]")
                self.sub_title = "backup — compare failed"
                return
            self._populate_compare(meta_a, meta_b, a, b, diff)
            return
        if not self.backup_path:
            self._backup_diff = None
            self.sub_title = "backup — none loaded"
            saved = await asyncio.to_thread(core.list_backups)
            if saved:
                self.log_widget.write(f"[dim]{len(saved)} saved backup(s)[/] — "
                                      "opening picker ([dim]l[/] to reopen, "
                                      "[dim]e[/] to snapshot this machine).")
                self.call_after_refresh(self.action_load)
            else:
                self.log_widget.write("[yellow]no saved backups[/] — press [b]e[/] "
                                      f"to snapshot this machine into {core.BACKUP_DIR}.")
            return
        self.log_widget.write(f"[dim]loading backup {self.backup_path}…[/]")
        try:
            meta, backup, diff = await asyncio.to_thread(compute_backup_diff, self.backup_path)
        except core.BrewCheckerError as exc:  # load_backup raises this on bad/missing files
            self._backup_diff = None
            self.log_widget.write(f"[red]{exc}[/]")
            self.sub_title = "backup — load failed"
            return
        self._backup_diff = diff
        self._populate_backup(meta, backup, diff)

    def _mark(self, key: str) -> str:
        return "[green]✔[/]" if key in self.selected else ""

    @staticmethod
    def _strip_markup(text: str) -> str:
        import re
        return re.sub(r"\[/?[a-zA-Z_ ]*\]", "", text)

    def _populate(self) -> None:
        """Build row data from the cached scan, honouring the visibility flags."""
        self._all_rows = []
        if self.show["m"]:
            for token, apps in self._missing:
                key = f"m:{token}"
                detail = f"[dim]→ {', '.join(apps)}[/]"
                self._all_rows.append((key, (self._mark(key), "[red]MISSING[/]", token, detail),
                                       f"{token} {' '.join(apps)} missing"))
        if self.show["u"]:
            for app in self._untracked:
                key = f"u:{app}"
                self._all_rows.append((key, (self._mark(key), "[yellow]UNTRACKED[/]", app, ""),
                                       f"{app} untracked"))

        def part(count: int, label: str, visible: bool) -> str:
            hidden = "" if visible else " [dim](hidden)[/]"
            return f"[b]{count}[/] {label}{hidden}"

        note = f"{part(len(self._missing), 'missing', self.show['m'])} · " \
               f"{part(len(self._untracked), 'untracked', self.show['u'])}"
        if self._unknown:
            note += f" · {len(self._unknown)} uninspectable"
        self.log_widget.write(note)
        self.sub_title = self._strip_markup(note)
        self._render_table()

    def _populate_upgrades(self, rows, prefix, noun) -> None:
        self._all_rows = []
        outdated = 0
        for name, installed, latest, is_outdated in rows:
            key = f"{prefix}:{name}"
            if is_outdated:
                outdated += 1
                self._all_rows.append((key, (self._mark(key), name, installed,
                                   f"[green]{latest}[/]", "[yellow]outdated[/]"),
                                   f"{name} {installed} {latest} outdated"))
            else:
                self._all_rows.append((key, (self._mark(key), name, installed,
                                   "[dim]—[/]", "[dim]up to date[/]"),
                                   f"{name} {installed} up to date"))
        note = f"[b]{outdated}[/] upgradeable · {len(rows)} {noun}"
        if self.view == "casks" and self.greedy:
            note += " [dim](greedy)[/]"
        self.log_widget.write(note)
        self.sub_title = self._strip_markup(note)
        self._render_table()

    def _populate_backup(self, meta, backup, diff) -> None:
        """Show the full backup inventory, one row per item, with its status:
        MISSING (in backup, not here — selectable+installable), INSTALLED (in both,
        info-only), or EXTRA (here, not in backup — info-only). Even a backup that
        matches this machine shows its whole list, all marked INSTALLED.

        Untracked apps (schema-2 backups) are appended as a read-only log: they
        reuse the MISSING/INSTALLED/EXTRA labels but are never selectable, since
        brew can't install or remove them."""
        self._all_rows = []
        # key prefixes: formulae "bf:", casks "bc:" (taps shown but not selectable)
        prefixes = {"formulae": "bf", "casks": "bc"}
        n_installed = n_missing = n_extra = 0
        for kind in ("taps", "formulae", "casks"):
            missing, extra = diff[kind]
            missing_set = set(missing)
            singular = kind[:-1]
            # MISSING first (the actionable rows), then INSTALLED, then EXTRA.
            for name in missing:
                n_missing += 1
                if kind in prefixes:
                    key = f"{prefixes[kind]}:{name}"
                    self._all_rows.append((key, (self._mark(key), "[red]MISSING[/]",
                                       name, singular), f"{name} {singular} missing"))
                else:  # taps: shown for context, auto-added on restore
                    self._all_rows.append((None, ("", "[red]MISSING[/]", f"[dim]{name}[/]", "tap"),
                                           f"{name} tap missing"))
            for name in backup.get(kind, []):
                if name in missing_set:
                    continue
                n_installed += 1
                self._all_rows.append((None, ("", "[green]INSTALLED[/]", f"[dim]{name}[/]", singular),
                                       f"{name} {singular} installed"))
            for name in extra:
                n_extra += 1
                self._all_rows.append((None, ("", "[yellow]EXTRA[/]", f"[dim]{name}[/]", singular),
                                       f"{name} {singular} extra"))
        # Untracked apps: a read-only log. Rows are never selectable (key None),
        # and "gone" apps don't count toward "to install" — they can't be. There's
        # no EXTRA here: the machine's full app set includes cask-owned apps that
        # were never in this untracked list, so we only mark each recorded app as
        # still-present or gone.
        n_apps_gone = n_apps_here = 0
        if "apps" in backup:
            app_missing = diff["apps"][0]  # recorded but no longer on disk (sorted)
            app_missing_set = set(app_missing)
            for name in app_missing:  # gone first
                n_apps_gone += 1
                self._all_rows.append((None, ("", "[red]MISSING[/]", f"[dim]{name}[/]", "app"),
                                       f"{name} app missing gone"))
            for name in backup.get("apps", []):  # recorded and still present
                if name in app_missing_set:
                    continue
                n_apps_here += 1
                self._all_rows.append((None, ("", "[green]INSTALLED[/]", f"[dim]{name}[/]", "app"),
                                       f"{name} app installed"))

        tag = f"{meta.get('host', '?')} · {meta.get('date', '?')}"
        note = (f"[green]{n_installed} installed[/] · [red]{n_missing} to install[/] · "
                f"[yellow]{n_extra} extra[/] · backup: [dim]{tag}[/]")
        if "apps" in backup:
            note += (f"\n[dim]apps log: {n_apps_here} on disk · "
                     f"{n_apps_gone} recorded but gone (read-only)[/]")
        self.log_widget.write(note)
        self.sub_title = f"backup — {tag}"
        self._render_table()

    @staticmethod
    def _format_date(date_str) -> str:
        """Render a snapshot's stored isoformat() timestamp as a compact,
        human-scannable date instead of the raw ISO string."""
        try:
            return datetime.datetime.fromisoformat(date_str).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return date_str or "?"

    @staticmethod
    def _snapshot_tag(meta) -> str:
        return f"{meta.get('host', '?')} · {BrewCheckerTUI._format_date(meta.get('date', '?'))}"

    def _populate_compare(self, meta_a, meta_b, a, b, diff) -> None:
        """Show only the differences between two snapshots (neither is the machine).

        `a` is the loaded backup, `b` the one picked to compare against. Rows are
        framed chronologically by meta.date: the newer snapshot's exclusives are
        ADDED (green), the older's are REMOVED (red). When either date is missing
        or unparseable, fall back to neutral 'only loaded' / 'only picked' labels.
        Every row is info-only (key None) — comparing snapshots installs nothing.
        """
        def parse_date(meta):
            try:
                return datetime.datetime.fromisoformat(meta.get("date", ""))
            except (TypeError, ValueError):
                return None

        da, db = parse_date(meta_a), parse_date(meta_b)
        # diff[kind] = (only_in_a, only_in_b); a is loaded, b is picked.
        if da is not None and db is not None:
            # Chronological: whichever snapshot is newer supplies the ADDED items.
            a_is_newer = da >= db
            added_label, removed_label = "[green]ADDED[/]", "[red]REMOVED[/]"
        else:
            a_is_newer = True  # neutral labelling, loaded == "A" side
            added_label, removed_label = "[green]only loaded[/]", "[red]only picked[/]"

        self._all_rows = []
        n_added = n_removed = 0
        for kind in ("taps", "formulae", "casks", "apps"):
            if kind not in diff:
                continue  # apps absent when either snapshot is schema-1
            only_a, only_b = diff[kind]
            added, removed = (only_a, only_b) if a_is_newer else (only_b, only_a)
            singular = kind[:-1]
            for name in added:
                n_added += 1
                self._all_rows.append((None, ("", added_label, f"[dim]{name}[/]", singular),
                                       f"{name} {singular} added"))
            for name in removed:
                n_removed += 1
                self._all_rows.append((None, ("", removed_label, f"[dim]{name}[/]", singular),
                                       f"{name} {singular} removed"))

        tag_a, tag_b = self._snapshot_tag(meta_a), self._snapshot_tag(meta_b)
        if da is not None and db is not None:
            before, after = (tag_b, tag_a) if a_is_newer else (tag_a, tag_b)
            arrow = f"[dim]{before}[/]  →  [dim]{after}[/]"
        else:
            arrow = f"loaded [dim]{tag_a}[/]  vs  picked [dim]{tag_b}[/]"
        if n_added or n_removed:
            note = f"[green]{n_added} added[/] · [red]{n_removed} removed[/] · {arrow}"
        else:
            note = f"[green]snapshots are identical[/] · {arrow}"
        self.log_widget.write(note)
        self.sub_title = f"compare — {tag_a} vs {tag_b}"
        self._render_table()

    def _populate_history(self, rows) -> None:
        """Show every stored snapshot, newest first, with per-snapshot counts
        and the delta from the one before it in time. `rows` is the output of
        compute_history(): [(meta, backup, delta_or_None), …], oldest first; only
        the display is reversed, so `idx` stays an index into `rows`.
        Rows are keyed `hist:<idx>` (not INSTALLED/MISSING/EXTRA-selectable —
        see the action_toggle_select guard) so Enter can drill into that step's
        item-level diff via on_data_table_row_selected/_populate_history_detail.
        """
        self._all_rows = []
        for idx, (meta, backup, delta) in reversed(list(enumerate(rows))):
            counts = {kind: len(backup.get(kind, [])) for kind in
                      ("taps", "formulae", "casks", "apps")}
            summary = (f"{counts['taps']}t {counts['formulae']}f "
                       f"{counts['casks']}c {counts['apps']}a")
            if delta is not None:
                deltas = []
                for kind, short in (("taps", "t"), ("formulae", "f"),
                                    ("casks", "c"), ("apps", "a")):
                    if kind not in delta:
                        continue  # absent when either side is schema-1
                    removed, added = delta[kind]
                    if added:
                        deltas.append(f"[green]+{len(added)}{short}[/]")
                    if removed:
                        deltas.append(f"[red]-{len(removed)}{short}[/]")
                if deltas:
                    summary += "  " + " ".join(deltas)
            tag = self._snapshot_tag(meta)
            host = meta.get("host", "?")
            date = self._format_date(meta.get("date", "?"))
            self._all_rows.append(
                (f"hist:{idx}", ("", f"[dim]{date}[/]", host, summary), f"{tag} {host} {summary}"))

        self.sub_title = f"backup — history ({len(rows)} snapshots)"
        self._render_table()
        if rows:
            self._render_history_preview(len(rows) - 1)  # top row = newest
        else:
            self.log_widget.write("[yellow]no saved backups yet[/]")

    def _history_step_delta(self, idx: int) -> tuple[dict, str, str]:
        """Return (delta, prev_tag, tag) for history step `idx`: the diff of
        that snapshot against the one before it (already computed by
        compute_history()), synthesizing a baseline delta (whole inventory as
        "added") when `idx` is the earliest saved snapshot (delta is None)."""
        meta, backup, delta = self._history_rows[idx]
        if delta is None:
            delta = {kind: ([], backup.get(kind, [])) for kind in
                     ("taps", "formulae", "casks", "apps")}
            prev_tag = "(earliest saved snapshot)"
        else:
            prev_tag = self._snapshot_tag(self._history_rows[idx - 1][0])
        return delta, prev_tag, self._snapshot_tag(meta)

    def _render_history_preview(self, idx: int) -> None:
        """Live preview of one history step's item-level changes in the log
        panel, replacing its content (not appending) as the cursor moves —
        only used while browsing the history timeline overview."""
        delta, prev_tag, tag = self._history_step_delta(idx)
        lines = [f"[b]{tag}[/]", f"[dim]{prev_tag}[/] → [dim]{tag}[/]", ""]
        n_added = n_removed = 0
        for kind in ("taps", "formulae", "casks", "apps"):
            if kind not in delta:
                continue
            removed, added = delta[kind]
            singular = kind[:-1]
            for name in added:
                n_added += 1
                lines.append(f"  [green]+[/] {singular}: {name}")
            for name in removed:
                n_removed += 1
                lines.append(f"  [red]-[/] {singular}: {name}")
        if not (n_added or n_removed):
            lines.append("[dim]no changes[/]")
        lines += ["", f"[dim]{len(self._history_rows)} snapshot(s) · ↑/↓ to preview · "
                      "Enter to drill in[/]"]
        self.log_widget.clear()
        self.log_widget.write("\n".join(lines))

    def _populate_history_detail(self, idx: int) -> None:
        """Show the item-level ADDED/REMOVED diff for one history step (the
        snapshot at `idx` vs. the one before it), reusing the delta already
        computed by compute_history(). Every row is info-only (key None) —
        drilling into a step installs nothing."""
        delta, prev_tag, tag = self._history_step_delta(idx)

        self._all_rows = []
        n_added = n_removed = 0
        for kind in ("taps", "formulae", "casks", "apps"):
            if kind not in delta:
                continue
            removed, added = delta[kind]
            singular = kind[:-1]
            for name in added:
                n_added += 1
                self._all_rows.append((None, ("", "[green]ADDED[/]", f"[dim]{name}[/]", singular),
                                       f"{name} {singular} added"))
            for name in removed:
                n_removed += 1
                self._all_rows.append((None, ("", "[red]REMOVED[/]", f"[dim]{name}[/]", singular),
                                       f"{name} {singular} removed"))

        arrow = f"[dim]{prev_tag}[/]  →  [dim]{tag}[/]"
        if n_added or n_removed:
            note = f"[green]{n_added} added[/] · [red]{n_removed} removed[/] · {arrow}"
        else:
            note = f"[dim]no changes[/] · {arrow}"
        self.log_widget.write(note + "\n[dim]press h to return to the timeline[/]")
        self.sub_title = f"backup — history detail — {tag}"
        self._render_table()

    def _render_table(self) -> None:
        """Clear and re-add rows from _all_rows, applying the filter if active.

        The tick comes from the live selection, not the cached cell: a row that
        is still selected must never look unselected, or `d` could remove it
        unnoticed.
        """
        self.table.clear()
        query = self._filter_query.lower() if self._filter_active else ""
        shown = 0
        for key, cells, searchable in self._all_rows:
            if query and query not in searchable.lower():
                continue
            tick = self._mark(key) if key is not None else ""
            self.table.add_row(tick, *cells[1:], key=key)
            shown += 1
        if self._filter_active and query and shown == 0:
            self.log_widget.write(f"[dim]no matches for \"{self._filter_query}\"[/]")

    # --- selection ---------------------------------------------------------
    def _current_key(self) -> str | None:
        if self.table.row_count == 0:
            return None
        cell = self.table.coordinate_to_cell_key(Coordinate(self.table.cursor_row, 0))
        return cell.row_key.value

    def action_toggle_select(self) -> None:
        key = self._current_key()
        if key is None or key.startswith("hist:"):
            return  # history rows aren't selectable — Enter drills in instead
        if key in self.selected:
            self.selected.remove(key)
            self.table.update_cell(key, "sel", "")
        else:
            self.selected.add(key)
            self.table.update_cell(key, "sel", "[green]✔[/]")

    def _selected(self, prefix: str) -> list[str]:
        return [k.split(":", 1)[1] for k in self.selected if k.startswith(prefix)]

    # --- actions -----------------------------------------------------------
    _VIEW_SUBTITLES = {
        "reconcile": "cask ⇄ Applications",
        "casks": "cask versions & upgrades",
        "formulae": "formula versions & upgrades",
        "backup": "backup & restore",
    }

    def action_switch_view(self) -> None:
        self.view = self._VIEWS[(self._VIEWS.index(self.view) + 1) % len(self._VIEWS)]
        self._switch_to_view(self.view)

    def action_goto_reconcile(self) -> None:
        self.action_goto_view("reconcile")

    def action_goto_casks(self) -> None:
        self.action_goto_view("casks")

    def action_goto_formulae(self) -> None:
        self.action_goto_view("formulae")

    def action_goto_backup(self) -> None:
        self.action_goto_view("backup")

    def action_goto_view(self, view: str) -> None:
        if view == self.view:
            return
        self.view = view
        self._switch_to_view(view)

    def _switch_to_view(self, view: str) -> None:
        self.selected.clear()
        self._reset_backup_mode()  # compare/history are backup-view-only
        self._clear_filter()
        self.sub_title = self._VIEW_SUBTITLES[view]
        self._configure_columns()
        self.refresh_bindings()  # update the footer for the new view
        self.run_worker(self.refresh_state(), exclusive=True)

    # --- search / filter ---------------------------------------------------
    def action_search(self) -> None:
        search = self.query_one("#search", Input)
        search.display = True
        search.focus()
        self._filter_active = True

    def _clear_filter(self) -> None:
        self._filter_query = ""
        self._filter_active = False
        search = self.query_one("#search", Input)
        search.value = ""
        search.display = False

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "search":
            return
        self._filter_query = event.value
        self._render_table()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search":
            return
        # Enter: keep the filter, just unfocus and hide the bar
        event.input.display = False
        self.table.focus()

    def on_key(self, event: Key) -> None:
        search = self.query_one("#search", Input)
        if search.has_focus and event.key == "escape":
            self._clear_filter()
            self.table.focus()
            event.prevent_default()
            event.stop()

    def action_toggle_greedy(self) -> None:
        if self.view != "casks":
            return
        self.greedy = not self.greedy
        self.run_worker(self.refresh_state(), exclusive=True)

    def action_upgrade(self) -> None:
        # `U` applies the current view's action: upgrade (casks/formulae) or
        # install-from-backup (backup view).
        if self.view == "backup":
            self._run_restore()
        else:
            self._run_upgrade()

    @work(exclusive=True)
    async def _run_upgrade(self) -> None:
        prefix, flag, noun = ("c:", "--cask", "casks") if self.view == "casks" \
            else ("f:", "--formula", "formulae")
        names = self._selected(prefix)
        if not names:
            self.notify(f"Select one or more {noun} to upgrade first (space).",
                        severity="warning")
            return
        cmds = [["brew", "upgrade", flag, n] for n in names]
        ok = await self.push_screen_wait(
            ConfirmScreen([" ".join(c) for c in cmds], header="brew upgrade?"))
        if not ok:
            self.log_widget.write("[dim]cancelled[/]")
            return
        self.log_widget.write("[dim]running in terminal (handles sudo/password prompts)…[/]")
        for cmd, rc in await self._run_in_terminal(cmds):
            self._log_exit(cmd, rc)
        await self.refresh_state()

    @work(exclusive=True)
    async def _run_restore(self) -> None:
        formulae = self._selected("bf:")
        casks = self._selected("bc:")
        if not (formulae or casks):
            self.notify("Select one or more MISSING items to install first (space).",
                        severity="warning")
            return
        # Add any taps the backup needs but this machine lacks, before installing.
        cmds = [["brew", "tap", t] for t in self._backup_diff["taps"][0]]
        cmds += [["brew", "install", "--formula", n] for n in formulae]
        cmds += [["brew", "install", "--cask", n] for n in casks]
        ok = await self.push_screen_wait(
            ConfirmScreen([" ".join(c) for c in cmds], header="install from backup?"))
        if not ok:
            self.log_widget.write("[dim]cancelled[/]")
            return
        self.log_widget.write("[dim]running in terminal (handles sudo/password prompts)…[/]")
        for cmd, rc in await self._run_in_terminal(cmds):
            self._log_exit(cmd, rc)
        await self.refresh_state()

    def action_load(self) -> None:
        if self.view == "backup":
            self._pick_backup()

    @work(exclusive=True)
    async def _pick_backup(self) -> None:
        entries = await asyncio.to_thread(core.list_backups)
        if not entries:
            self.notify(f"No saved backups in {core.BACKUP_DIR} — press e to create one.",
                        severity="warning")
            return
        path = await self.push_screen_wait(BackupPickerScreen(entries))
        if path is None:
            return  # cancelled
        self.backup_path = path
        self._reset_backup_mode()  # loading a fresh backup exits comparison modes
        self.refresh_bindings()
        await self.refresh_state()

    def action_compare(self) -> None:
        if self.view != "backup":
            return
        if not self.backup_path:
            self.notify("Load a backup first (l), then compare another against it.",
                        severity="warning")
            return
        self._pick_compare()

    @work(exclusive=True)
    async def _pick_compare(self) -> None:
        entries = await asyncio.to_thread(core.list_backups)
        entries = [e for e in entries if e[0] != self.backup_path]  # exclude loaded
        if not entries:
            self.notify("No other saved backups to compare against.", severity="warning")
            return
        path = await self.push_screen_wait(
            BackupPickerScreen(entries, title="Compare against…"))
        if path is None:
            return  # cancelled
        self._reset_backup_mode()  # compare & history modes are mutually exclusive
        self._compare_path = path
        self.refresh_bindings()  # hide U — nothing is installable while comparing
        await self.refresh_state()

    def action_history(self) -> None:
        if self.view != "backup":
            return
        if self._history_mode and self._history_drill is not None:
            # already drilled into one step's diff — step back to the timeline,
            # reusing the cached rows rather than re-hitting disk.
            self._history_drill = None
            self._populate_history(self._history_rows)
            return
        self._reset_backup_mode()  # history and compare modes are mutually exclusive
        self._history_mode = True
        self.refresh_bindings()  # hide U — nothing is installable while browsing history
        self.run_worker(self.refresh_state(), exclusive=True)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Enter on a history-timeline row drills into that step's item diff."""
        if not (self.view == "backup" and self._history_mode and self._history_drill is None):
            return
        key = event.row_key.value
        if not key or not key.startswith("hist:"):
            return
        self._history_drill = int(key.split(":", 1)[1])
        self._populate_history_detail(self._history_drill)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Arrow-key navigation on the history timeline live-previews that
        step's changes in the log panel — no Enter needed."""
        if not (self.view == "backup" and self._history_mode and self._history_drill is None):
            return
        key = event.row_key.value
        if not key or not key.startswith("hist:"):
            return
        self._render_history_preview(int(key.split(":", 1)[1]))

    def action_export(self) -> None:
        if self.view != "backup":
            return
        self._do_export()

    @work(exclusive=True)
    async def _do_export(self) -> None:
        # store_snapshot dedupes against the latest same-host backup: unchanged
        # runs refresh that file instead of piling up duplicates. Building the
        # snapshot hits brew, so it runs in a thread to keep the UI responsive.
        self.log_widget.write("[dim]saving snapshot…[/]")
        try:
            path, created = await asyncio.to_thread(core.store_snapshot)
        except OSError as exc:
            self.log_widget.write(f"[red]export failed: {exc}[/]")
            return
        self.backup_path = path
        self._reset_backup_mode()  # showing the fresh snapshot, not a comparison
        self.refresh_bindings()
        if created:
            self.log_widget.write(f"[green]saved[/] new snapshot → [b]{path}[/]")
        else:
            self.log_widget.write(f"[dim]no changes — refreshed[/] [b]{path}[/]")
        await self.refresh_state()

    def action_reinstall(self) -> None:
        self._run_package_action("reinstall")

    def action_remove(self) -> None:
        self._run_package_action("uninstall")

    def action_install(self) -> None:
        self._install_untracked()

    @work(exclusive=True)
    async def _run_package_action(self, verb: str) -> None:
        """Reinstall/uninstall the rows selected in the current package view."""
        prefix, flag, noun = self._PACKAGE_VIEWS[self.view]
        names = sorted(self._selected(prefix))
        if not names:
            self.notify(f"Select one or more {noun} first (space).",
                        severity="warning")
            return
        if verb == "uninstall" and flag == "--formula":
            # one command, so a formula and its dependency can go together; brew
            # refuses if a formula outside the selection still needs one of them
            cmds = [["brew", verb, flag, *names]]
        else:
            cmds = [["brew", verb, flag, n] for n in names]
        note = ("brew also removes dependencies nothing else needs."
                if verb == "uninstall" else "")
        ok = await self.push_screen_wait(
            ConfirmScreen([" ".join(c) for c in cmds], header=f"brew {verb}?", note=note))
        if not ok:
            self.log_widget.write("[dim]cancelled[/]")
            return
        self.log_widget.write("[dim]running in terminal (handles sudo/password prompts)…[/]")
        for cmd, rc in await self._run_in_terminal(cmds):
            self._log_exit(cmd, rc)
        await self.refresh_state()

    @work(exclusive=True)
    async def _install_untracked(self) -> None:
        apps = self._selected("u:")
        if not apps:
            self.notify("Select one or more UNTRACKED apps first (space).",
                        severity="warning")
            return
        to_install: list[list[str]] = []
        for app in apps:
            term = (app[:-4] if app.endswith(".app") else app).strip().lower().replace(" ", "-")
            self.log_widget.write(f"[b]$ brew search --cask {term}[/]")
            proc = await asyncio.create_subprocess_exec(
                "brew", "search", "--cask", term, stdout=PIPE, stderr=STDOUT)
            out = (await proc.communicate())[0].decode(errors="replace")
            self.log_widget.write(out.rstrip() or "[dim](no output)[/]")
            candidates = [ln.strip() for ln in out.splitlines()
                          if ln.strip() and not ln.startswith("==>")]
            if not candidates:
                self.log_widget.write(f"[yellow]No cask match for {app}; skipping.[/]")
                continue
            top = candidates[0]
            ok = await self.push_screen_wait(ConfirmScreen(
                [f"brew install --cask {top}"],
                header=f"Install best match for {app}?"))
            if ok:
                to_install.append(["brew", "install", "--cask", top])
            else:
                self.log_widget.write("[dim]skipped[/]")
        if to_install:
            self.log_widget.write("[dim]running installs in terminal…[/]")
            for cmd, rc in await self._run_in_terminal(to_install):
                self._log_exit(cmd, rc)
        await self.refresh_state()

    def _toggle_group(self, prefix: str) -> None:
        self.show[prefix] = not self.show[prefix]
        if not self.show[prefix]:
            # dropping now-hidden rows keeps actions from touching invisible items
            self.selected = {k for k in self.selected if not k.startswith(f"{prefix}:")}
        self._populate()

    def action_toggle_missing(self) -> None:
        self._toggle_group("m")

    def action_toggle_untracked(self) -> None:
        self._toggle_group("u")

    def action_rescan(self) -> None:
        self.run_worker(self.refresh_state(), exclusive=True)

    # --- command runner ----------------------------------------------------
    def _log_exit(self, cmd: list[str], rc: int) -> None:
        colour = "green" if rc == 0 else "red"
        self.log_widget.write(f"[b]$ {' '.join(cmd)}[/] [{colour}][exit {rc}][/]")

    def _run_batch_blocking(self, cmds: list[list[str]]) -> list[tuple[list[str], int]]:
        """Run each command with the real terminal attached, so brew's sudo/password
        prompts work. Blocking — runs off the event loop via asyncio.to_thread."""
        results: list[tuple[list[str], int]] = []
        for cmd in cmds:
            print(f"\n\033[1m$ {' '.join(cmd)}\033[0m", flush=True)
            try:
                rc = subprocess.run(cmd).returncode  # inherits stdin/stdout/stderr
            except FileNotFoundError:
                print("brew not found on PATH", flush=True)
                rc = 127
            print(f"\033[2m[exit {rc}]\033[0m", flush=True)
            results.append((cmd, rc))
        try:
            input("\n[finished — press Enter to return to brew-checker] ")
        except EOFError:
            pass
        return results

    async def _run_in_terminal(self, cmds: list[list[str]]) -> list[tuple[list[str], int]]:
        """Suspend the TUI and run brew in the real terminal, then resume.

        brew casks can invoke sudo (e.g. removing a launchctl helper), which reads
        the password straight from the terminal. Piping stdout the way the scan
        does would leave that prompt with nowhere to go and hang, so for anything
        that changes state we give brew the actual terminal instead.
        """
        if not cmds:
            return []
        try:
            with self.suspend():
                return await asyncio.to_thread(self._run_batch_blocking, cmds)
        except Exception as exc:  # e.g. SuspendNotSupported outside a real terminal
            self.log_widget.write(f"[red]could not run in terminal: {exc}[/]")
            return []


def main() -> None:
    if "--version" in sys.argv:
        print(f"brew-checker-tui {core.VERSION}")
        return
    # Optional positional arg: a backup file to load in the backup/restore view.
    backup_path = sys.argv[1] if len(sys.argv) > 1 else None
    BrewCheckerTUI(backup_path).run()


if __name__ == "__main__":
    main()
