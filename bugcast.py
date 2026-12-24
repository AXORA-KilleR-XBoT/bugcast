#!/usr/bin/env python3
"""bugcast: a bug forecast from your git history.

Reads `git log` and `git ls-files`, nothing else.
No network, no API keys, no third-party packages.

    bugcast.py forecast [--svg card.svg]   weather report for the whole repo
    bugcast.py check FILE [FILE ...]       look at files before you edit them
    bugcast.py backtest                    how often was the forecast right here?
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from xml.sax.saxutils import escape

__version__ = "1.0.0"

DAY = 86400
HALF_LIFE_DAYS = 90        # a change this old counts half as much
CHURN_WEIGHT = 0.25        # a non-fix change counts a quarter of a fix
MASS_COMMIT_FILES = 30     # bigger commits are reformatting/moves, not signal
COUPLING_WINDOW = 40       # look at the last N changes of a file
COUPLING_MIN_COUNT = 3
COUPLING_MIN_RATIO = 0.4
MIN_COMMITS = 30           # below this there is no forecast
MIN_SAMPLES = 20           # below this many past cases a percentage is not shown
MIN_STORM_HITS = 5         # below this "N times more often" would be noise
SEASONS = 8                # past periods used to measure accuracy

LEVELS = ("storm", "rain", "cloudy", "sunny")
ICONS = {"storm": "⛈", "rain": "🌧", "cloudy": "⛅", "sunny": "☀"}

CODE_EXTENSIONS = frozenset("""
.py .pyi .js .jsx .mjs .cjs .ts .tsx .mts .cts .go .rs .java .kt .kts .swift .rb
.php .c .cc .cpp .cxx .h .hh .hpp .cs .scala .vue .svelte .astro .dart .ex .exs
.lua .m .mm .sql .sh .r .jl .clj .hs .elm .sol .zig .nim .pl .fs
""".split())

SKIP_RE = re.compile(
    r"(^|/)(node_modules|vendor|third_party|dist|build|target|coverage|__generated__|generated)/"
    r"|\.min\.(js|css)$|_pb2(_grpc)?\.py$|\.pb\.go$|\.generated\."
    r"|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock"
    r"|Cargo\.lock|go\.sum|composer\.lock|Gemfile\.lock)$"
)
TEST_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testing|e2e)/"
    r"|(^|/)(test_[^/]*|conftest)\.py$"
    r"|(_test|\.test|\.spec|_spec)\.[A-Za-z0-9]+$"
    r"|(Test|Tests|Spec)\.(java|kt|cs|swift|scala|php)$"
)
FIX_RE = re.compile(
    r"\b(fix|fixes|fixed|fixing|bug|bugs|bugfix|bugfixes|hotfix|regression|regressions"
    r"|crash|crashes|crashed|defect|broken|revert|reverts|reverted)\b"
    r"|(?<!\S)(رفع|فیکس|باگ)",
    re.IGNORECASE,
)
NOT_BUG_RE = re.compile(
    r"^\s*(docs?|style|chore|ci|build|tests?|refactor)(\([^)]*\))?!?:"
    r"|^\s*fix\((docs?|ci|tests?|build|deps|lint|typos?|readme)[^)]*\)"
    r"|\btypos?\b|غلط املایی"
    r"|\bfix(es|ed|ing)?\s+((a|an|the|some|more|broken)\s+)*"
    r"(spelling|grammar|lint(ing)?|formatting|whitespace|indentation|docs?|documentation"
    r"|docstrings?|readme|changelog|comments?|links?|ci|tests?|flaky)\b",
    re.IGNORECASE,
)


class BugcastError(Exception):
    pass


def is_fix(subject):
    return bool(FIX_RE.search(subject)) and not NOT_BUG_RE.search(subject)


def classify(path):
    """'code', 'test', 'other' or 'skip'."""
    if SKIP_RE.search(path):
        return "skip"
    if os.path.splitext(path)[1].lower() not in CODE_EXTENSIONS:
        return "other"
    return "test" if TEST_RE.search(path) else "code"


# ---------------------------------------------------------------- git

def run_git(repo, *args):
    cmd = ["git", "-C", repo, "-c", "core.quotepath=off",
           "-c", "log.showSignature=false", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise BugcastError("git is not installed or not on PATH.")
    if proc.returncode != 0:
        raise BugcastError(proc.stderr.strip() or "git failed")
    return proc.stdout


def repo_root(path):
    if not os.path.isdir(path):
        raise BugcastError(f"No such directory: {path}")
    try:
        return run_git(path, "rev-parse", "--show-toplevel").strip()
    except BugcastError:
        raise BugcastError(f"Not a git repository: {os.path.abspath(path)}")


def read_log(root, max_commits):
    """Newest first: (sha, timestamp, subject, [(status, path, old_path)])."""
    try:
        run_git(root, "rev-parse", "--verify", "-q", "HEAD")
    except BugcastError:
        raise BugcastError("This repository has no commits yet, so there is nothing to forecast from.")
    # -z keeps odd file names (quotes, tabs) exactly as they are on disk
    out = run_git(root, "log", "-z", "--no-merges", "--topo-order", "-M", "--name-status",
                  f"--max-count={max_commits}", "--format=%x01%H%x1f%ct%x1f%s")
    tokens, commits, i = out.split("\0"), [], 0
    while i < len(tokens):
        token = tokens[i].lstrip("\n")
        i += 1
        if token.startswith("\x01"):
            sha, stamp, subject = token[1:].split("\x1f", 2)
            commits.append((sha, int(stamp), subject, []))
        elif token and commits:
            if token[0] in "RC":
                old, new = tokens[i], tokens[i + 1]
                commits[-1][3].append(("R", new, old) if token[0] == "R" else ("A", new, None))
                i += 2
            else:
                commits[-1][3].append((token[0], tokens[i], None))
                i += 1
    return commits


# ---------------------------------------------------------------- model

class Commit:
    __slots__ = ("sha", "ts", "subject", "fix", "files", "counted")

    def __init__(self, sha, ts, subject, files):
        self.sha, self.ts, self.subject, self.files = sha, ts, subject, files
        self.fix = is_fix(subject)
        self.counted = len(files) <= MASS_COMMIT_FILES


class Stats:
    __slots__ = ("score", "changes", "changes_half", "fixes_half", "fixes_year",
                 "last_fix", "level")

    def __init__(self):
        self.score = 0.0
        self.changes = self.changes_half = self.fixes_half = self.fixes_year = 0
        self.last_fix = None
        self.level = "sunny"


class History:
    """All commits, oldest first, with renames folded into the current name."""

    def __init__(self, raw_newest_first):
        alias, newest_first = {}, []
        for sha, ts, subject, files in raw_newest_first:
            resolved = []
            for status, path, old in files:
                current = alias.get(path, path)
                if status == "R":
                    alias[old] = current
                    status = "M"
                resolved.append((current, status))
            newest_first.append(Commit(sha, ts, subject, resolved))
        self.alias = alias                             # old name -> current name
        self.commits = sorted(reversed(newest_first), key=lambda c: c.ts)
        self.times = [c.ts for c in self.commits]
        self.touches = collections.defaultdict(list)   # path -> [(commit index, status)]
        for i, commit in enumerate(self.commits):
            for path, status in commit.files:
                self.touches[path].append((i, status))

    def alive(self, path, at=None):
        last = None
        for i, status in self.touches.get(path, ()):
            if at is not None and self.commits[i].ts > at:
                break
            last = status
        return last is not None and last != "D"

    def stats(self, path, at):
        s = Stats()
        for i, _ in self.touches.get(path, ()):
            c = self.commits[i]
            if c.ts > at:
                break
            if not c.counted:
                continue
            age = at - c.ts
            weight = 0.5 ** (age / (HALF_LIFE_DAYS * DAY))
            s.changes += 1
            s.changes_half += age <= 180 * DAY
            if c.fix:
                s.score += weight
                s.last_fix = c.ts
                s.fixes_year += age <= 365 * DAY
                s.fixes_half += age <= 180 * DAY
            else:
                s.score += CHURN_WEIGHT * weight
        return s

    def forecast(self, paths, at):
        """Weather for each path using only history up to `at`."""
        stats = {p: self.stats(p, at) for p in paths}
        ranked = sorted(stats, key=lambda p: (-stats[p].score, p))
        top = set(ranked[:max(3, math.ceil(0.05 * len(ranked)))])
        for path, s in stats.items():
            if path in top and s.score > 0 and s.fixes_year >= 2:
                s.level = "storm"
            elif s.fixes_half:
                s.level = "rain"
            elif s.changes_half:
                s.level = "cloudy"
        return stats

    def backtest(self, end, horizon_days, files_at):
        """Forecast past seasons without peeking, then count what really got fixed.

        `files_at(time)` returns the files that existed then, under today's names.
        """
        span = horizon_days * DAY
        counts = {level: [0, 0] for level in LEVELS}      # [files, got a fix]
        seasons = 0
        for k in range(1, SEASONS + 1):
            at = end - k * span
            seen = bisect.bisect_right(self.times, at)
            if seen < MIN_COMMITS or at - self.times[0] < 180 * DAY:
                break
            population = [p for p in files_at(at) if classify(p) == "code"]
            if len(population) < 5:
                continue
            fixed = set()
            for c in self.commits[seen:bisect.bisect_right(self.times, at + span)]:
                if c.fix and c.counted:
                    fixed.update(path for path, _ in c.files)
            for path, s in self.forecast(population, at).items():
                counts[s.level][0] += 1
                counts[s.level][1] += path in fixed
            seasons += 1

        files = sum(n for n, _ in counts.values())
        hits = sum(h for _, h in counts.values())
        base = hits / files if files else None
        levels = {lv: {"files": n, "fixed": h, "rate": h / n if n >= MIN_SAMPLES else None}
                  for lv, (n, h) in counts.items()}
        storm = levels["storm"]
        lift = None
        if storm["rate"] is not None and storm["fixed"] >= MIN_STORM_HITS and base:
            lift = storm["rate"] / base
        return {"seasons": seasons, "horizon_days": horizon_days, "files_checked": files,
                "average_rate": base, "levels": levels, "storm_lift": lift}

    def companions(self, path, before=None, limit=4):
        """Files that usually change in the same commit as `path`."""
        changes = [i for i, _ in self.touches.get(path, ())
                   if self.commits[i].counted
                   and (before is None or self.commits[i].ts < before)][-COUPLING_WINDOW:]
        total = len(changes)
        if total < COUPLING_MIN_COUNT:
            return []
        together = collections.Counter()
        for i in changes:
            together.update({p for p, _ in self.commits[i].files if p != path})
        found = []
        for other, n in sorted(together.items(), key=lambda kv: (-kv[1], kv[0])):
            if n < COUPLING_MIN_COUNT or n / total < COUPLING_MIN_RATIO:
                break
            if classify(other) == "skip" or not self.alive(other, None if before is None else before - 1):
                continue
            found.append({"path": other, "together": n, "of": total})
            if len(found) == limit:
                break
        return found

    def companion_backtest(self, end, horizon_days):
        """For past fixes: did the suggested companions include a file the fix touched?"""
        start = end - SEASONS * horizon_days * DAY
        cases = suggested = right = 0
        for c in self.commits:
            if not (c.fix and c.counted and start < c.ts <= end):
                continue
            changed = {p for p, _ in c.files}
            for path, status in c.files:
                if status == "A" or classify(path) != "code":
                    continue
                cases += 1
                found = self.companions(path, before=c.ts)
                if found:
                    suggested += 1
                    right += any(f["path"] in changed for f in found)
        return {"cases": cases, "with_suggestion": suggested, "suggestion_was_right": right}

    def past_fixes(self, path, at, limit=3):
        found = []
        for i, _ in reversed(self.touches.get(path, ())):
            c = self.commits[i]
            if c.fix and c.counted and c.ts <= at:
                found.append({"date": iso(c.ts), "commit": c.sha[:8],
                              "subject": clean(c.subject, 140)})
                if len(found) == limit:
                    break
        return found


# ---------------------------------------------------------------- report

def clean(text, limit=None):
    """Names and commit messages come from other people: no control characters in output."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)
    return text if limit is None or len(text) <= limit else text[:limit - 1] + "…"


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def reason(s, at):
    if s.fixes_year:
        days = max(0, int((at - s.last_fix) // DAY))
        when = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"
        return f"{plural(s.fixes_year, 'fix', 'fixes')} in the last year, latest {when}"
    if s.changes_half:
        return f"changed {plural(s.changes_half, 'time')} in 6 months, no recent fixes"
    return "no changes in 6 months" if not s.changes else "no recent fixes"


class Report:
    def __init__(self, repo=".", as_of=None, horizon=90, max_commits=20000):
        self.root = repo_root(repo)
        self.name = os.path.basename(self.root.rstrip("/\\")) or "repository"
        self.at = as_of or int(time.time())
        self.horizon = horizon
        raw = [c for c in read_log(self.root, max_commits) if c[1] <= self.at]
        if not raw:
            raise BugcastError("No commits on or before that date.")
        self.history = History(raw)
        self.end = min(self.at, self.history.times[-1])
        self.tracked = set(filter(None, run_git(self.root, "ls-files", "-z").split("\0")))
        code = [p for p in self.tracked if classify(p) == "code"]
        self.stats = self.history.forecast(code, self.at)
        self.backtest = self.history.backtest(self.end, horizon, self.files_at)

        self.warnings = []
        if run_git(self.root, "rev-parse", "--is-shallow-repository").strip() == "true":
            self.warnings.append("This is a shallow clone, so most history is missing. "
                                 "Run `git fetch --unshallow` for a real forecast.")
        commits = len(self.history.commits)
        self.fog = None
        if commits < MIN_COMMITS:
            self.fog = (f"Only {plural(commits, 'commit')} so far. bugcast needs at least "
                        f"{MIN_COMMITS} before it will forecast.")
        elif not any(c.fix for c in self.history.commits):
            self.fog = ("No commit message here mentions a fix, so there is no bug history "
                        "to forecast from.")

    def files_at(self, at):
        """The tree as it really was, so deleted files cannot flatter the accuracy."""
        moment = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sha = run_git(self.root, "rev-list", "-1", "--first-parent",
                      f"--before={moment}", "HEAD").strip()
        if not sha:
            return set()
        names = run_git(self.root, "ls-tree", "-r", "-z", "--name-only", sha).split("\0")
        return {self.history.alias.get(n, n) for n in names if n}

    def chance(self, level):
        return self.backtest["levels"][level]["rate"]

    def row(self, path):
        s = self.stats[path]
        return {"path": path, "weather": None if self.fog else s.level,
                "chance": None if self.fog else self.chance(s.level),
                "why": reason(s, self.at)}

    def rows(self, top):
        if self.fog:
            return []
        order = sorted((p for p, s in self.stats.items() if s.level != "sunny"),
                       key=lambda p: (LEVELS.index(self.stats[p].level), -self.stats[p].score, p))
        return [self.row(p) for p in order[:top]]

    def resolve(self, given):
        """Turn a path typed by a person or an agent into a repo-relative path."""
        root = os.path.realpath(self.root)
        absolute = os.path.realpath(given)
        inside = absolute == root or absolute.startswith(root + os.sep)
        if inside and (os.path.exists(absolute) or os.path.isabs(given)):
            return os.path.relpath(absolute, root).replace(os.sep, "/")
        path = given.replace("\\", "/")
        return path[2:] if path.startswith("./") else path

    def check(self, given):
        path = self.resolve(given)
        known = path in self.tracked and path in self.history.touches
        result = {"path": path, "known": known}
        if not known:
            return result
        if path in self.stats:
            result.update(self.row(path))
        else:
            result.update({"weather": None, "chance": None,
                           "why": "not a source file, so it gets no weather"
                           if classify(path) != "test" else "test file, so it gets no weather"})
        result["past_fixes"] = self.history.past_fixes(path, self.at)
        result["usually_changes_with"] = [
            f for f in self.history.companions(path, before=self.at + 1) if f["path"] in self.tracked]
        return result

    def track_record(self):
        bt = self.backtest
        storm, base, lift = bt["levels"]["storm"], bt["average_rate"], bt["storm_lift"]
        if self.fog:
            return "Not enough history yet to measure how accurate this forecast is."
        if lift is None:
            if storm["files"] < MIN_SAMPLES:
                return (f"Only {plural(storm['files'], 'past storm case')} to check here: "
                        "too few to say how accurate this forecast is.")
            return (f"Only {storm['fixed']} of {storm['files']} past storm files got a fix, "
                    "so treat this forecast as a hint only.")
        text = (f"Past {plural(bt['seasons'], 'season')} here: {storm['rate']:.0%} of storm files got "
                f"a fix within {bt['horizon_days']} days, against {base:.0%} of all files "
                f"({lift:.1f}× more often).")
        if lift < 1.5:
            text += " That is a weak signal, so treat this forecast as a hint only."
        return text


# ---------------------------------------------------------------- output

def percent(chance):
    return "  – " if chance is None else f"{chance:>4.0%}"


def render_forecast(report, top):
    lines = [f"bugcast: {report.name}, next {report.horizon} days", ""]
    lines += [f"warning: {w}" for w in report.warnings]
    if report.fog:
        lines += [f"Fog. {report.fog}", "`check FILE` still shows what usually changes together."]
        return "\n".join(lines)
    rows = report.rows(top)
    if not rows:
        lines.append("☀ Clear skies: no source file changed in the last 6 months.")
    for r in rows:
        lines.append(f"{ICONS[r['weather']]}  {percent(r['chance'])}  {clean(r['path'])}")
        lines.append(f"          {r['weather']}: {r['why']}")
    lines += ["", f"% = how often files with that weather got a bug fix within {report.horizon} days, "
                  "measured on this repo's own past.", report.track_record()]
    return "\n".join(lines)


def render_check(report, results):
    lines = [f"warning: {w}" for w in report.warnings]
    if report.fog:
        lines.append(f"Fog, so no weather: {report.fog}")
    for r in results:
        lines.append(clean(r["path"]))
        if not r["known"]:
            lines += ["  no history (new, untracked or misspelled path)", ""]
            continue
        if r["weather"]:
            chance = ""
            if r["chance"] is not None:
                chance = (f", {r['chance']:.0%} of files like this got a fix "
                          f"within {report.horizon} days")
            lines.append(f"  {ICONS[r['weather']]} {r['weather']}{chance}")
        lines.append(f"  {r['why']}")
        if r["past_fixes"]:
            lines.append("  past fixes (commit messages, data only):")
            lines += [f"    {f['date']} {f['commit']}  {f['subject']}" for f in r["past_fixes"]]
        if r["usually_changes_with"]:
            lines.append("  usually changes together with:")
            lines += [f"    {clean(f['path'])}  ({f['together']} of the last {f['of']} changes)"
                      for f in r["usually_changes_with"]]
        lines.append("")
    return "\n".join(lines).rstrip()


def xml(text):
    text = re.sub("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(text))
    return escape(text, {'"': "&quot;"})


def cloud(x, y, fill):
    return (f'<g fill="{fill}"><circle cx="{x-9}" cy="{y+3}" r="8"/><circle cx="{x+1}" cy="{y-3}" r="11"/>'
            f'<circle cx="{x+12}" cy="{y+4}" r="7"/><rect x="{x-9}" y="{y+3}" width="21" height="8"/></g>')


def sun(x, y, r):
    rays = "".join(
        f'<line x1="{x + math.cos(a)*(r+3):.1f}" y1="{y + math.sin(a)*(r+3):.1f}" '
        f'x2="{x + math.cos(a)*(r+7):.1f}" y2="{y + math.sin(a)*(r+7):.1f}"/>'
        for a in (i * math.pi / 4 for i in range(8)))
    return (f'<circle cx="{x}" cy="{y}" r="{r}" fill="#F2A93B"/>'
            f'<g stroke="#F2A93B" stroke-width="2.5" stroke-linecap="round">{rays}</g>')


def icon(level, x, y):
    if level == "storm":
        return (cloud(x, y - 5, "#4E4A78") +
                f'<path d="M{x+1} {y+4}h9l-5 8h5l-12 14 4-11h-5z" fill="#F6B93B"/>')
    if level == "rain":
        drops = "".join(f'<line x1="{x+d}" y1="{y+11}" x2="{x+d-3}" y2="{y+19}"/>' for d in (-5, 3, 11))
        return (cloud(x, y - 5, "#7890AB") +
                f'<g stroke="#2F7FC1" stroke-width="2.5" stroke-linecap="round">{drops}</g>')
    if level == "cloudy":
        return sun(x - 5, y - 6, 7) + cloud(x + 2, y, "#B4C0CF")
    return sun(x, y, 9)


def shorten(path, limit=50):
    return path if len(path) <= limit else "…" + path[-(limit - 1):]


def render_svg(report, top):
    rows = report.rows(top)
    width, head, row_h, foot = 760, 128, 60, 92
    body = max(1, len(rows)) * row_h
    height = head + body + foot
    sans = "system-ui,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
    mono = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
    summary = f"Bug forecast for {report.name}, next {report.horizon} days"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{xml(summary)}" font-family="{sans}">',
        f'<clipPath id="card"><rect width="{width}" height="{height}" rx="16"/></clipPath>',
        '<g clip-path="url(#card)">',
        f'<rect width="{width}" height="{height}" fill="#FFFFFF"/>',
        f'<rect width="{width}" height="{head}" fill="#24487A"/>',
        '<g transform="translate(668 62) scale(1.9)">', sun(-9, -8, 9), cloud(5, 0, "#E4EBF5"),
        '<path d="M2 11h9l-5 7h5l-12 13 4-10h-5z" fill="#F6B93B"/></g>',
        f'<text x="32" y="56" font-size="34" font-weight="700" fill="#FFFFFF">Bug forecast</text>',
        f'<text x="32" y="86" font-size="18" fill="#D5E2F5">{xml(shorten(report.name, 40))}, '
        f'next {report.horizon} days</text>',
        f'<text x="32" y="110" font-size="14" fill="#A9BEDD">issued {iso(report.at)}</text>',
    ]
    if not rows:
        message = "Fog: not enough bug history yet" if report.fog else "Clear skies: nothing has changed lately"
        out.append(f'<text x="32" y="{head + 37}" font-size="18" fill="#17243A">{message}</text>')
    for n, r in enumerate(rows):
        y = head + n * row_h
        if n % 2:
            out.append(f'<rect y="{y}" width="{width}" height="{row_h}" fill="#F2F5FA"/>')
        big = f"{r['chance']:.0%}" if r["chance"] is not None else r["weather"]
        out += [
            icon(r["weather"], 46, y + 28),
            f'<text x="86" y="{y+28}" font-family="{mono}" font-size="16" fill="#17243A">'
            f'{xml(shorten(r["path"]))}</text>',
            f'<text x="86" y="{y+47}" font-size="13" fill="#5A687D">{xml(r["why"])}</text>',
            f'<text x="728" y="{y+34}" text-anchor="end" font-size="{28 if r["chance"] is not None else 18}" '
            f'font-weight="700" fill="#17243A">{big}</text>',
        ]
        if r["chance"] is not None:     # the number belongs to the group, so name the group
            out.append(f'<text x="728" y="{y+50}" text-anchor="end" font-size="12" fill="#5A687D">'
                       f'{r["weather"]} files</text>')
    y = head + body
    record = report.track_record()
    words, wrapped = record.split(), [""]
    for word in words:
        if len(wrapped[-1]) + len(word) > 92:
            wrapped.append("")
        wrapped[-1] = (wrapped[-1] + " " + word).strip()
    out.append(f'<rect y="{y}" width="{width}" height="1" fill="#D5DDEA"/>')
    out += [f'<text x="32" y="{y + 30 + i*19}" font-size="14" fill="#17243A">{xml(line)}</text>'
            for i, line in enumerate(wrapped[:2])]
    out.append(f'<text x="32" y="{y+76}" font-size="12" fill="#5A687D">'
               f'Made with bugcast from git history. % = share of similar files that got a fix.</text>')
    out.append(f'</g><rect x="0.5" y="0.5" width="{width-1}" height="{height-1}" rx="16" '
               f'fill="none" stroke="#C6D0E0"/></svg>')
    return "\n".join(out)


# ---------------------------------------------------------------- cli

def day_end(text):
    try:
        d = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    return int(d.timestamp()) + DAY - 1


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="path inside the repository (default: .)")
    common.add_argument("--as-of", type=day_end, help="ignore history after YYYY-MM-DD")
    common.add_argument("--horizon", type=positive, default=90, help="forecast period in days (default: 90)")
    common.add_argument("--max-commits", type=positive, default=20000)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    p = argparse.ArgumentParser(prog="bugcast", description="A bug forecast from your git history.")
    p.add_argument("--version", action="version", version=f"bugcast {__version__}")
    sub = p.add_subparsers(dest="command")
    f = sub.add_parser("forecast", parents=[common], help="weather report for the repo")
    f.add_argument("--top", type=positive, default=8, help="files to list (default: 8)")
    f.add_argument("--svg", metavar="FILE", help="also save a shareable card")
    c = sub.add_parser("check", parents=[common], help="look at files before editing them")
    c.add_argument("files", nargs="+")
    sub.add_parser("backtest", parents=[common], help="measure past accuracy")
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "forecast")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args(argv)
    try:
        report = Report(args.repo, args.as_of, args.horizon, args.max_commits)
        if args.command == "check":
            results = [report.check(f) for f in args.files]
            data = {"files": results, "fog": report.fog, "warnings": report.warnings}
            print(json.dumps(data, indent=2, ensure_ascii=False) if args.json
                  else render_check(report, results))
        elif args.command == "backtest":
            data = {"repo": report.name, "history_until": iso(report.end),
                    "forecast": report.backtest,
                    "companions": report.history.companion_backtest(report.end, report.horizon)}
            print(json.dumps(data, indent=2) if args.json else render_backtest(data))
        else:
            if args.svg:
                try:
                    with open(args.svg, "w", encoding="utf-8") as handle:
                        handle.write(render_svg(report, args.top))
                except OSError as error:
                    raise BugcastError(f"Could not write {args.svg}: {error.strerror}")
            if args.json:
                print(json.dumps({"repo": report.name, "as_of": iso(report.at), "fog": report.fog,
                                  "warnings": report.warnings, "files": report.rows(args.top),
                                  "track_record": report.track_record(), "backtest": report.backtest},
                                 indent=2, ensure_ascii=False))
            else:
                print(render_forecast(report, args.top))
                if args.svg:
                    print(f"\nCard saved to {args.svg}")
    except BugcastError as error:
        print(f"bugcast: {error}", file=sys.stderr)
        return 2
    return 0


def render_backtest(data):
    bt, co = data["forecast"], data["companions"]
    lines = [f"bugcast backtest: {data['repo']}, history until {data['history_until']}", "",
             f"{plural(bt['seasons'], 'past season')} of {bt['horizon_days']} days, "
             "each forecast using only older history:"]
    for level in LEVELS:
        row = bt["levels"][level]
        rate = "too few to say" if row["rate"] is None else f"{row['rate']:.0%} got a fix"
        lines.append(f"  {ICONS[level]} {level:<7} {row['files']:>6} file forecasts, {rate}")
    if bt["average_rate"] is not None:
        lines.append(f"  average file: {bt['average_rate']:.0%}")
    if bt["storm_lift"] is not None:
        lines.append(f"  storm files were fixed {bt['storm_lift']:.1f}× more often than average")
    lines += ["", "Files that change together, tested on the same period's fixes:"]
    if co["with_suggestion"]:
        lines.append(f"  suggestions for {co['with_suggestion']} of {co['cases']} fixed files; "
                     f"{co['suggestion_was_right'] / co['with_suggestion']:.0%} of those named a file "
                     "the fix really touched")
    else:
        lines.append("  not enough history for suggestions")
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main())
