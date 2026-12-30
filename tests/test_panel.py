import builtins
import contextlib
import io
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.config import Config  # noqa: E402
from yoho.ui import Panel, run_panel  # noqa: E402


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config()
        self.cfg.log.file = str(pathlib.Path(self.tmp.name) / "panel.log")
        self.config_path = str(pathlib.Path(self.tmp.name) / "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_panel_draws_the_status_and_the_menu(self):
        panel = Panel(self.config_path, self.cfg)
        drawn = panel.render() + panel.render_menu()
        self.assertIn("YoHo", drawn)
        self.assertIn("السيرفر", drawn)
        for key, _ in __import__("yoho.ui", fromlist=["MENU"]).MENU:
            self.assertIn(f"[{key}]", drawn)

    def test_the_panel_exits_on_zero_and_ignores_an_unknown_key(self):
        answers = iter(["9", "0"])
        panel = Panel(self.config_path, self.cfg)
        original = builtins.input
        builtins.input = lambda prompt="": next(answers, "0")
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = panel.run()
        finally:
            builtins.input = original
        self.assertEqual(code, 0)
        self.assertIn("رقم غير معروف", out.getvalue())

    def test_the_panel_reports_the_scan_command_with_nothing_listening(self):
        answers = iter(["3", "", "0"])
        panel = Panel(self.config_path, self.cfg)
        original = builtins.input
        builtins.input = lambda prompt="": next(answers, "0")
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                panel.run()
        finally:
            builtins.input = original
        self.assertTrue(out.getvalue())

    def test_run_panel_starts_and_returns(self):
        answers = iter(["0"])
        original = builtins.input
        builtins.input = lambda prompt="": next(answers, "0")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = run_panel(self.config_path, self.cfg)
        finally:
            builtins.input = original
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
