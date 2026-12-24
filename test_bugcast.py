"""Tests build small real git repositories with controlled commit dates."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "skills", "bugcast", "scripts")
sys.path.insert(0, os.path.abspath(SCRIPTS))
import bugcast  # noqa: E402

TODAY = "2026-12-01"
NOW = int(datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp())


class Repo:
    def __init__(self, path):
        self.path = path
        self.counter = 0
        self.git("init", "-q")

    def git(self, *args, days_ago=0):
        stamp = f"{NOW - int(days_ago * bugcast.DAY)} +0000"
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
                   GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp,
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-C", self.path, "-c", "commit.gpgsign=false", *args],
                              env=env, check=True, capture_output=True, text=True).stdout

    def write(self, name, text=None):
        self.counter += 1
        full = os.path.join(self.path, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text if text is not None else f"version {self.counter}\n")

    def commit(self, message, *names, days_ago=1):
        for name in names:
            self.write(name)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, days_ago=days_ago)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = Repo(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def report(self):
        return bugcast.Report(self.tmp, as_of=NOW)

    def filler(self, count=30, days_ago=400):
        """Enough quiet history to get out of the fog."""
        for i in range(count):
            self.repo.commit(f"add part {i}", f"src/part{i % 10}.py", days_ago=days_ago - i)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bugcast.main(list(args))
        return code, out.getvalue(), err.getvalue()


class Words(unittest.TestCase):
    def test_which_commit_messages_are_bug_fixes(self):
        for message in ["fix: crash on login", "Fixed the date parser", "fix(auth): refresh token",
                        "Revert \"add cache\"", "hotfix payment rounding", "Resolve crash on start",
                        "رفع باگ ورود", "fix: formatting of dates crashes"]:
            self.assertTrue(bugcast.is_fix(message), message)
        for message in ["Add login", "Fix typo in README", "docs: fix broken link", "fix lint",
                        "chore: fix ci", "fix(docs): example", "update prefix handling",
                        "add test fixtures", "fix the flaky tests", "style: fix spacing"]:
            self.assertFalse(bugcast.is_fix(message), message)

    def test_which_files_get_a_forecast(self):
        expected = {"src/app.py": "code", "web/Login.tsx": "code", "tests/test_app.py": "test",
                    "web/Login.test.tsx": "test", "pkg/user_test.go": "test", "README.md": "other",
                    "node_modules/x/index.js": "skip", "static/app.min.js": "skip",
                    "package-lock.json": "skip"}
        for path, kind in expected.items():
            self.assertEqual(bugcast.classify(path), kind, path)


class Forecast(Case):
    def test_repeatedly_fixed_file_is_a_storm(self):
        self.filler()
        for i in range(5):
            self.repo.commit("fix: session expiry", "src/auth.py", days_ago=50 - i * 7)
        rows = self.report().rows(5)
        self.assertEqual((rows[0]["path"], rows[0]["weather"]), ("src/auth.py", "storm"))
        self.assertIn("5 fixes in the last year", rows[0]["why"])

    def test_old_quiet_file_is_sunny(self):
        self.filler()
        self.assertEqual(self.report().stats["src/part0.py"].level, "sunny")

    def test_files_that_change_together(self):
        self.filler()
        for i in range(4):
            self.repo.commit("improve login", "src/auth.py", "tests/test_auth.py", days_ago=20 - i)
        companions = self.report().check(os.path.join(self.tmp, "src/auth.py"))["usually_changes_with"]
        self.assertEqual(companions, [{"path": "tests/test_auth.py", "together": 4, "of": 4}])

    def test_history_follows_a_rename(self):
        self.filler()
        body = "\n".join(f"line {i}" for i in range(40))
        self.repo.write("src/old.py", body)
        self.repo.commit("add module", days_ago=60)
        self.repo.write("src/old.py", body + "\nfixed")
        self.repo.commit("fix: rounding", days_ago=50)
        self.repo.git("mv", "src/old.py", "src/new.py")
        self.repo.commit("rename module", days_ago=40)
        stats = self.report().stats
        self.assertEqual(stats["src/new.py"].fixes_year, 1)
        self.assertNotIn("src/old.py", stats)

    def test_deleted_file_is_not_listed(self):
        self.filler()
        self.repo.commit("fix: a", "src/gone.py", days_ago=20)
        self.repo.git("rm", "-q", "src/gone.py")
        self.repo.commit("remove gone", days_ago=10)
        self.assertNotIn("src/gone.py", [r["path"] for r in self.report().rows(50)])

    def test_huge_commits_are_ignored(self):
        self.filler()
        self.repo.commit("fix everything", *[f"src/bulk{i}.py" for i in range(40)], days_ago=5)
        self.assertEqual(self.report().stats["src/bulk0.py"].fixes_year, 0)


class Accuracy(Case):
    def build_two_years(self):
        for i in range(12):
            self.repo.commit(f"add cold {i}", f"src/cold{i}.py", days_ago=900 - i)
        for i in range(126):
            self.repo.commit("fix: again", f"src/hot{i % 3}.py", days_ago=880 - i * 7)

    def test_backtest_measures_the_hot_files(self):
        self.build_two_years()
        result = self.report().backtest
        self.assertGreaterEqual(result["seasons"], 6)
        self.assertGreater(result["levels"]["storm"]["rate"], 0.9)
        self.assertGreater(result["storm_lift"], 2)

    def test_no_boast_without_enough_cases(self):
        self.filler()
        report = self.report()
        self.assertIsNone(report.backtest["storm_lift"])
        self.repo.commit("fix: one", "src/part1.py", days_ago=3)
        self.assertIn("past storm case", self.report().track_record())

    def test_backtest_skips_files_that_no_longer_existed(self):
        """A deletion inside a merge commit is invisible to `log --no-merges`."""
        self.filler()
        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.commit("side work", "src/side.py", days_ago=300)
        self.repo.git("checkout", "-q", "-")
        self.repo.commit("main work", "src/main.py", days_ago=299)
        self.repo.git("merge", "-q", "--no-commit", "--no-ff", "side", days_ago=298)
        self.repo.git("rm", "-q", "-f", "src/part0.py")
        self.repo.git("commit", "-q", "-m", "merge side, drop part0", days_ago=298)
        files = self.report().files_at(NOW - 100 * bugcast.DAY)
        self.assertNotIn("src/part0.py", files)
        self.assertIn("src/part1.py", files)

    def test_companion_backtest_counts(self):
        self.filler()
        for i in range(6):
            self.repo.commit("fix: pair", "src/a.py", "src/b.py", days_ago=60 - i)
        report = self.report()
        result = report.history.companion_backtest(report.end, 90)
        self.assertGreater(result["with_suggestion"], 0)
        self.assertEqual(result["suggestion_was_right"], result["with_suggestion"])


class Fog(Case):
    def test_no_fix_messages(self):
        self.filler()
        report = self.report()
        self.assertIn("mentions a fix", report.fog)
        self.assertEqual(report.rows(5), [])
        self.assertIn("Fog.", bugcast.render_forecast(report, 5))

    def test_young_repository(self):
        self.repo.commit("fix: first", "src/a.py")
        self.assertIn("Only 1 commit", self.report().fog)

    def test_shallow_clone_is_flagged(self):
        self.filler()
        clone = tempfile.mkdtemp()
        try:
            subprocess.run(["git", "clone", "-q", "--depth=1", "file://" + self.tmp, clone],
                           check=True, capture_output=True)
            self.assertIn("shallow", bugcast.Report(clone).warnings[0])
        finally:
            shutil.rmtree(clone, ignore_errors=True)


class CommandLine(Case):
    def test_check_new_and_test_files(self):
        self.filler()
        self.repo.commit("fix: x", "src/a.py", "tests/test_a.py")
        code, out, _ = self.run_cli("check", "nope.py", "tests/test_a.py", "--repo", self.tmp,
                                    "--as-of", TODAY)
        self.assertEqual(code, 0)
        self.assertIn("no history", out)
        self.assertIn("test file, so it gets no weather", out)

    def test_forecast_is_the_default_and_json_parses(self):
        self.filler()
        self.repo.commit("fix: x", "src/part1.py")
        code, out, _ = self.run_cli("--repo", self.tmp, "--as-of", TODAY, "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["files"][0]["path"], "src/part1.py")

    def test_card_is_valid_svg_even_with_odd_names(self):
        self.filler()
        names = ["src/ورود.py"] if os.name == "nt" else ["src/ورود.py", 'src/<a&"b>.py']
        self.repo.commit("fix: names", *names)
        card = os.path.join(self.tmp, "card.svg")
        code, _, _ = self.run_cli("forecast", "--repo", self.tmp, "--as-of", TODAY, "--svg", card)
        self.assertEqual(code, 0)
        texts = [t.text for t in ET.parse(card).getroot().iter("{http://www.w3.org/2000/svg}text")]
        for name in names:
            self.assertIn(name, texts)

    def test_control_characters_in_commit_messages_are_removed(self):
        self.filler()
        self.repo.commit("fix: red \x1b[31mtext", "src/a.py")
        _, out, _ = self.run_cli("check", "src/a.py", "--repo", self.tmp, "--as-of", TODAY)
        self.assertNotIn("\x1b", out)
        self.assertIn("fix: red", out)

    def test_not_a_repository(self):
        plain = tempfile.mkdtemp()
        try:
            code, _, err = self.run_cli("forecast", "--repo", plain)
            self.assertEqual(code, 2)
            self.assertIn("Not a git repository", err)
        finally:
            shutil.rmtree(plain, ignore_errors=True)

    def test_repository_without_commits(self):
        code, _, err = self.run_cli("forecast", "--repo", self.tmp)
        self.assertEqual(code, 2)
        self.assertIn("no commits yet", err)

    def test_script_only_reads(self):
        self.filler()
        self.repo.commit("fix: x", "src/a.py")
        before = self.repo.git("status", "--porcelain")
        self.run_cli("forecast", "--repo", self.tmp)
        self.run_cli("check", "src/a.py", "--repo", self.tmp)
        self.run_cli("backtest", "--repo", self.tmp)
        self.assertEqual(self.repo.git("status", "--porcelain"), before)


if __name__ == "__main__":
    unittest.main()
