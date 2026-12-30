"""Drive the Textual TUI headlessly against the fake `brew` machine.

The CLI tests (test_cli.py) cover the engine through the real subprocess CLI.
These cover the TUI's own boundary: the actual App bootstrap, its compute
helpers going straight through `core.reconcile()` (the shared single home), and
a Textual Pilot session rendering the Reconcile view against the fake machine.

Skips cleanly when `textual` isn't installed, so the plain
`python3 -m unittest discover`-style default run still works without it
(CLI/tests test_cli.py require only the stdlib).
"""

import importlib.util
import json
import os
import pathlib
import shutil
import tempfile
import unittest

from . import fakebrew

try:
    import textual  # noqa: F401
except ImportError:
    textual = None  # type: ignore

_HERE = pathlib.Path(__file__).resolve().parent.parent
_TUI = _HERE / "brew-checker-tui.py"


@unittest.skipIf(textual is None, "textual not installed; skipping TUI tests")
class TUIBoundaryTest(unittest.IsolatedAsyncioTestCase):
    """Imports the real TUI against the fake-brew environment and drives it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.apps_dir = fakebrew.make_apps_dir(self.tmp)
        env = fakebrew.make_env(self.tmp, self.apps_dir)

        # The TUI imports the engine by path; core reads APP_DIRS/BACKUP_DIR/PATH
        # at import time, so the fake env must be in os.environ before importing.
        self._saved = {k: os.environ.get(k)
                       for k in ("BREW_CHECKER_APP_DIRS", "HOME", "PATH")}
        os.environ["BREW_CHECKER_APP_DIRS"] = env["BREW_CHECKER_APP_DIRS"]
        os.environ["HOME"] = env["HOME"]
        os.environ["PATH"] = env["PATH"]

        spec = importlib.util.spec_from_file_location("brew_checker_tui_test", _TUI)
        assert spec is not None and spec.loader is not None
        self.tui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tui)

    def tearDown(self):
        for key, val in self._saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val

    def test_compute_state_delegates_to_core_reconcile(self):
        # The TUI's scan helper must go through the engine's single reconcile().
        missing, untracked, unknown = self.tui.compute_state()
        self.assertEqual(missing, [("misscask", ["MissingGame.app"])])
        self.assertEqual(untracked, ["UntrackedApp.app"])
        self.assertEqual(unknown, ["untrustedcask"])

    def test_compute_upgrades_casks_all_up_to_date(self):
        # Fake brew reports no outdated casks, so every row is "up to date".
        rows = self.tui.compute_upgrades("cask")
        self.assertEqual(len(rows), len(fakebrew.CASKS))
        names = {r[0] for r in rows}
        self.assertEqual(names, set(fakebrew.CASKS))
        for row in rows:
            self.assertFalse(row[3], f"{row[0]} should not be outdated")

    async def test_pilot_export_snapshot_in_backup_view(self):
        """Exporting from the backup view writes a snapshot through the engine."""
        app = self.tui.BrewCheckerTUI()
        async with app.run_test(size=(110, 30)) as pilot:
            for _ in range(30):
                await pilot.pause()
                if app.table.loading is False:
                    break

            app.action_goto_view("backup")
            for _ in range(30):
                await pilot.pause()
                if app.view == "backup" and app.table.loading is False:
                    break
            self.assertEqual(app.view, "backup")

            app.action_export()  # _do_export is a @work
            for _ in range(50):
                await pilot.pause()
                if app.backup_path is not None:
                    break

            self.assertIsNotNone(app.backup_path)
            backup_dir = os.path.join(self.tmp, ".brew-checker", "backups")
            self.assertEqual(
                len([f for f in os.listdir(backup_dir) if f.endswith(".json")]), 1)
            with open(app.backup_path) as fh:
                data = json.load(fh)
            self.assertEqual(sorted(data["casks"]), sorted(fakebrew.CASKS))
            self.assertEqual(data["apps"], ["UntrackedApp.app"])

    async def test_pilot_renders_reconcile_view(self):
        app = self.tui.BrewCheckerTUI()

        def row_count(table):
            try:
                return table.row_count
            except Exception:
                return -1

        async with app.run_test(size=(110, 30)) as pilot:
            # Default initial view is "casks"; it should populate via fake brew.
            self.assertEqual(app.view, "casks")
            for _ in range(30):
                await pilot.pause()
                if app.table.loading is False and row_count(app.table) > 0:
                    break
            self.assertGreater(row_count(app.table), 0)

            # Drive to the Reconcile view and wait for its worker to finish.
            app.action_goto_reconcile()
            for _ in range(30):
                await pilot.pause()
                if app.view == "reconcile" and app.table.loading is False:
                    break

            self.assertEqual(app.view, "reconcile")
            # The real reconcile path (TUI -> core.reconcile -> fake brew).
            self.assertEqual(app._missing, [("misscask", ["MissingGame.app"])])
            self.assertEqual(app._untracked, ["UntrackedApp.app"])
            self.assertEqual(app._unknown, ["untrustedcask"])
            self.assertGreater(row_count(app.table), 0)

    async def _started(self, app, pilot):
        """Wait for the initial load: it runs inside on_mount, not in a worker,
        and the app handles no key presses until it finishes."""
        for _ in range(500):
            await pilot.pause(0.02)
            if app._all_rows and not app.table.loading:
                app.table.focus()  # headless startup can focus the hidden search box
                await pilot.pause()
                return
        self.fail("initial view never loaded")

    async def _settle(self, app, pilot):
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        if len(app.screen_stack) == 1:
            app.table.focus()
            await pilot.pause()

    def _record_commands(self, app):
        """Stand in for the terminal runner so no brew command is executed."""
        ran = []

        async def fake_run(cmds):
            ran.extend(cmds)
            return [(cmd, 0) for cmd in cmds]

        app._run_in_terminal = fake_run
        return ran

    async def _press_and_answer(self, app, pilot, key, answer):
        await pilot.press(key)
        for _ in range(50):
            await pilot.pause()
            if isinstance(app.screen, self.tui.ConfirmScreen):
                break
        self.assertIsInstance(app.screen, self.tui.ConfirmScreen)
        notes = len(app.screen.query("#dialog-note"))
        await pilot.press(answer)
        await self._settle(app, pilot)
        return notes

    async def test_pilot_reinstall_and_remove_commands_per_view(self):
        cases = [
            ("casks", ["c:noapp", "c:basecask"], "r",
             [["brew", "reinstall", "--cask", "basecask"],
              ["brew", "reinstall", "--cask", "noapp"]]),
            ("casks", ["c:noapp", "c:basecask"], "d",
             [["brew", "uninstall", "--cask", "basecask"],
              ["brew", "uninstall", "--cask", "noapp"]]),
            ("formulae", ["f:formula2", "f:formula1"], "r",
             [["brew", "reinstall", "--formula", "formula1"],
              ["brew", "reinstall", "--formula", "formula2"]]),
            ("formulae", ["f:formula2", "f:formula1"], "d",
             [["brew", "uninstall", "--formula", "formula1", "formula2"]]),
            ("reconcile", ["m:misscask"], "r",
             [["brew", "reinstall", "--cask", "misscask"]]),
            ("reconcile", ["m:misscask"], "d",
             [["brew", "uninstall", "--cask", "misscask"]]),
        ]
        app = self.tui.BrewCheckerTUI()
        ran = self._record_commands(app)
        async with app.run_test(size=(110, 30)) as pilot:
            await self._started(app, pilot)
            for view, keys, key, expected in cases:
                with self.subTest(view=view, key=key):
                    app.action_goto_view(view)
                    await self._settle(app, pilot)
                    app.selected.update(keys)
                    ran.clear()
                    notes = await self._press_and_answer(app, pilot, key, "y")
                    self.assertEqual(ran, expected)
                    # only removal carries the dependency warning
                    self.assertEqual(notes, 1 if key == "d" else 0)

    async def test_pilot_remove_cancelled_or_empty_runs_nothing(self):
        app = self.tui.BrewCheckerTUI()
        ran = self._record_commands(app)
        async with app.run_test(size=(110, 30)) as pilot:
            await self._started(app, pilot)
            await pilot.press("d")  # nothing selected: a hint, no dialog
            await self._settle(app, pilot)
            self.assertNotIsInstance(app.screen, self.tui.ConfirmScreen)

            app.selected.add("c:basecask")
            await self._press_and_answer(app, pilot, "d", "n")
            self.assertEqual(ran, [])
            self.assertFalse(app.check_action("remove", ()) is None)
            app.action_goto_view("backup")
            self.assertIsNone(app.check_action("remove", ()))
            self.assertIsNone(app.check_action("reinstall", ()))

    async def test_pilot_ticks_survive_filtering(self):
        app = self.tui.BrewCheckerTUI()
        async with app.run_test(size=(110, 30)) as pilot:
            await self._started(app, pilot)
            await pilot.press("space")
            (key,) = app.selected
            await pilot.press("slash", *key.split(":", 1)[1])
            await pilot.pause()
            self.assertEqual(app.table.row_count, 1)
            self.assertIn("✔", app.table.get_cell(key, "sel"))
            await pilot.press("escape")
            await pilot.pause()
            app._render_table()
            self.assertIn("✔", app.table.get_cell(key, "sel"))

    async def test_pilot_history_newest_first(self):
        backup_dir = os.path.join(self.tmp, ".brew-checker", "backups")
        os.makedirs(backup_dir)
        for name, date, casks in [
            ("undated", None, []),
            ("old", "2026-01-01T10:00:00", ["a"]),
            ("new", "2026-03-01T10:00:00", ["a", "b", "c"]),
            ("mid", "2026-02-01T10:00:00", ["a", "b"]),
        ]:
            meta = {"schema": 2, "host": name}
            if date:
                meta["date"] = date
            with open(os.path.join(backup_dir, f"{name}.json"), "w") as fh:
                json.dump({"meta": meta, "taps": [], "formulae": [],
                           "casks": casks, "apps": []}, fh)

        app = self.tui.BrewCheckerTUI()
        previewed = []
        async with app.run_test(size=(110, 30)) as pilot:
            await self._started(app, pilot)
            app.view = "backup"  # direct, so the backup picker doesn't open
            render = app._render_history_preview
            app._render_history_preview = lambda i: (previewed.append(i), render(i))
            app.action_history()
            await self._settle(app, pilot)

            hosts = [str(app.table.get_row_at(i)[2]) for i in range(app.table.row_count)]
            self.assertEqual(hosts, ["new", "mid", "old", "undated"])
            self.assertEqual(app.table.cursor_row, 0)
            self.assertEqual(set(previewed), {3})  # the newest, never the oldest
            # the delta is still against the snapshot before it in time
            self.assertEqual(app._history_step_delta(3)[0]["casks"], ([], ["c"]))

            await pilot.press("enter")  # drill into the top row = newest
            await pilot.pause()
            self.assertEqual(app._history_drill, 3)


if __name__ == "__main__":
    unittest.main()