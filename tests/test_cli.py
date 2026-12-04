import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from nm_reclaim.cli import main  # noqa: E402


def make_project(root: Path, name: str, age_days: float = 0, nm_bytes: int = 2048) -> Path:
    p = root / name
    (p / "node_modules" / "pkg").mkdir(parents=True)
    (p / "node_modules" / "pkg" / "index.js").write_bytes(b"x" * nm_bytes)
    (p / "package.json").write_text('{"name": "%s"}' % name)
    (p / "src.js").write_text("console.log(1)")
    if age_days:
        t = time.time() - age_days * 86400
        for f in (p / "package.json", p / "src.js"):
            os.utime(f, (t, t))
    return p


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "report.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return main([str(self.root), "--log", str(self.log), "-q", *args])

    def report(self):
        return {Path(r["project"]).name: r for r in json.loads(self.log.read_text())}

    def test_dry_run_changes_nothing(self):
        p = make_project(self.root, "a")
        self.assertEqual(self.run_cli(), 0)
        self.assertTrue((p / "node_modules").exists())
        self.assertEqual(self.report()["a"]["status"], "planned")

    def test_auto_mode_classifies_by_age(self):
        make_project(self.root, "fresh")
        make_project(self.root, "old", age_days=400)
        self.run_cli()
        r = self.report()
        self.assertEqual(r["fresh"]["action"], "convert+install")
        self.assertEqual(r["old"]["action"], "delete")

    def test_delete_mode_apply_removes_node_modules_only(self):
        p = make_project(self.root, "a")
        self.run_cli("--mode", "delete", "--apply", "-y")
        self.assertFalse((p / "node_modules").exists())
        self.assertTrue((p / "package.json").exists())
        self.assertTrue((p / "src.js").exists())

    def test_exclude_and_min_size(self):
        make_project(self.root, "keep-me")
        make_project(self.root, "tiny", nm_bytes=10)
        make_project(self.root, "big", nm_bytes=2 * 1024 * 1024)
        self.run_cli("--exclude", "*/keep-*", "--min-size", "1")
        self.assertEqual(set(self.report()), {"big"})

    def test_nested_node_modules_not_scanned(self):
        p = make_project(self.root, "a")
        inner = p / "node_modules" / "dep"
        (inner / "node_modules").mkdir(parents=True)
        (inner / "package.json").write_text("{}")
        self.run_cli()
        self.assertEqual(set(self.report()), {"a"})

    def test_config_file_and_flag_override(self):
        make_project(self.root, "a")
        cfg = self.root / "cfg.toml"
        cfg.write_text('[nm-reclaim]\nmode = "delete"\nactive_days = 5\n')
        self.run_cli("--config", str(cfg))
        self.assertEqual(self.report()["a"]["action"], "delete")
        self.run_cli("--config", str(cfg), "--mode", "convert", "--no-install")
        self.assertEqual(self.report()["a"]["action"], "convert")

    def test_parse_selection(self):
        from nm_reclaim.cli import parse_selection
        self.assertEqual(parse_selection("1,3,5-6", 6), [0, 2, 4, 5])
        self.assertEqual(parse_selection("all", 3), [0, 1, 2])
        self.assertEqual(parse_selection("", 3), [])
        self.assertEqual(parse_selection("2 9", 3), [1])       # out-of-range ignored
        with self.assertRaises(ValueError):
            parse_selection("x", 3)

    def test_interactive_only_touches_picked(self):
        from unittest import mock
        make_project(self.root, "big", nm_bytes=4096)
        small = make_project(self.root, "small", nm_bytes=1024)
        with mock.patch("builtins.input", return_value="1"):   # list is sorted biggest first
            self.run_cli("--mode", "delete", "--apply", "-y", "-i")
        self.assertFalse((self.root / "big" / "node_modules").exists())
        self.assertTrue((small / "node_modules").exists())

    def test_parallel_jobs(self):
        projects = [make_project(self.root, f"p{i}") for i in range(6)]
        self.run_cli("--mode", "delete", "--apply", "-y", "--jobs", "4")
        self.assertFalse(any((p / "node_modules").exists() for p in projects))
        self.assertEqual(len(self.report()), 6)

    def test_trash_option_uses_trash(self):
        from unittest import mock
        p = make_project(self.root, "a")
        with mock.patch("nm_reclaim.cli.move_to_trash") as trash:
            self.run_cli("--mode", "delete", "--apply", "-y", "--trash")
        trash.assert_called_once()
        self.assertTrue((p / "node_modules").exists())      # mocked: not actually moved
        self.assertIn("trash", self.report()["a"]["status"])

    def test_confirmation_no_cancels(self):
        from unittest import mock
        p = make_project(self.root, "a")
        with mock.patch("builtins.input", return_value="n"):
            self.assertEqual(self.run_cli("--mode", "delete", "--apply"), 1)
        self.assertTrue((p / "node_modules").exists())


if __name__ == "__main__":
    unittest.main()
