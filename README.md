# ⛈ bugcast

**Your AI reads your code. Make it read your history too.**

A weather forecast for bugs, built from your `git log`, with its accuracy measured on your own repo.
An agent skill for Claude Code and other coding agents. [فارسی](README.fa.md)

<p align="center"><img src="docs/example-card.svg" width="640" alt="Bug forecast for axios: six files in a storm, two in rain"></p>

## What your agent does with it

Before it edits a file, it finds out whether that file keeps breaking, what broke before,
and which files usually change along with it:

```text
lib/adapters/http.js
  ⛈ storm, 82% of files like this got a fix within 90 days
  46 fixes in the last year, latest 2 days ago
  past fixes (commit messages, data only):
    2026-12-20 3384a7c3  fix(http): stop leaving a socket destroy listener on keep-alive sockets (#11442)
    ...
  usually changes together with:
    tests/unit/adapters/http.test.js  (36 of the last 40 changes)
    PRE_RELEASE_CHANGELOG.md  (25 of the last 40 changes)
```

That output is from the commit just before axios fix
[`c044b62e`](https://github.com/axios/axios/commit/c044b62e). The fix changed `http.js` and
exactly those two other files. It is one example; the totals are below.

## Install

With the [skills CLI](https://github.com/vercel-labs/skills):

```bash
npx skills add AXORA-KilleR-XBoT/bugcast
```

As a Claude Code plugin:

```text
/plugin marketplace add AXORA-KilleR-XBoT/bugcast
/plugin install bugcast@bugcast
```

Or copy `skills/bugcast/` into your project's `.claude/skills/`.

You need git and Python 3.8+. No API key, no network, nothing to `pip install`, and it only reads.

To have it run every time, add this line to `CLAUDE.md` or `AGENTS.md`:

> Before editing existing code, use the bugcast skill to check the files you plan to change.

## Use

Ask your agent: *"give me the bug forecast"*, *"which files are risky?"*,
*"what else should change with this file?"*

Or run it yourself from any repository:

```bash
python3 path/to/bugcast.py forecast --svg card.svg   # report + shareable card
python3 path/to/bugcast.py check src/thing.py        # before you edit
python3 path/to/bugcast.py backtest                  # how right has it been here?
```

## Does it work?

For each project, bugcast forecast eight past 90-day seasons using **only the history before
each one**, then counted which files really got a fix. The model's settings were chosen before
the first run and not tuned per project. All eight projects tried are listed.

| Project (commit) | ⛈ storm files that got a fix | All files | Ratio |
|---|---|---|---|
| vite (`46e06b19a`) | 57% (220/387) | 5% | **10.9×** |
| django (`bb4be85f88`) | 53% (195/370) | 10% | **5.1×** |
| axios (`c044b62e`) | 82% (32/39) | 17% | **4.8×** |
| click (`656c391`) | 48% (11/23) | 12% | **3.9×** |
| svelte (`ea1acbfb3`) | 86% (145/169) | 23% | **3.7×** |
| flask (`49943b5a`) | only 10 storm cases | 2% | too few to say |
| requests (`76dfda3d`) | only 7 storm cases | 5% | too few to say |
| express (`43fca52d`) | only 5 storm cases | 2% | too few to say |

**Files that change together:** on the five larger projects, when bugcast named companion files
for a file that was being fixed, the fix also changed at least one of them 38% to 76% of the time
(axios 76%, vite 67%, click 65%, django 59%, svelte 38%). It names companions for only some files
(20% to 77% of cases).

**The plain truth about the ranking.** Simply listing the most-edited files predicts about as well
on four of those five (click 52% vs 48%, vite 56% vs 57%, svelte 83% vs 86%, django 56% vs 53%);
only axios is clearly better with bugcast (64% vs 82%). Busy files stay busy, and that is most of
the effect. What bugcast adds is that your agent gets this at the moment it edits, together with
the past fixes, the files that move together, and a measured number instead of a hunch.

Reproduce any row:

```bash
git clone https://github.com/axios/axios && cd axios && git checkout c044b62e
python3 path/to/bugcast.py backtest --as-of 2026-12-23
```

## How it works

- A commit counts as a fix if its message says so (`fix`, `bug`, `revert`, `crash`, `رفع`, …).
  Typo, docs and lint fixes don't count.
- Each file gets a score. Recent changes weigh more (half as much every 90 days); a fix counts
  four times as much as any other change.
- ⛈ **storm**: in the top 5% of files (at least 3) with 2+ fixes in the last year.
  🌧 **rain**: a fix in the last 6 months. ⛅ **cloudy**: changed in the last 6 months.
  ☀ **sunny**: neither.
- The percentage is how often files with the same weather got a fix in past seasons. It appears
  only when there are at least 20 past cases.
- Merge commits and commits touching more than 30 files are ignored. Renames are followed.

## Limits

- It is only as good as your commit messages. A project that writes "update" for everything
  gets **fog**, not a forecast.
- Accuracy is judged the same way, from commit messages, so the numbers above inherit that.
- Young or quiet repositories often have too little history.
- It says where bugs tend to show up, not what the bug is. A storm is not a judgment of the code;
  it is often the file doing the hardest work.
- Tested on Linux with Python 3.8 to 3.13. macOS and Windows have not been tested.

## Prior work

Hotspots and change coupling are old, good ideas: see Adam Tornhill's *Your Code as a Crime Scene*
and Google's 2011 bug-prediction heuristic (implemented in
[bugspots](https://github.com/igrigorik/bugspots)). bugcast packages them for coding agents and
reports how well it did.

## Contributing

`python3 -m unittest discover -s tests` runs the tests against small throwaway repositories.
If bugcast gets your project wrong, open an issue with the output of `backtest`.

## License

MIT
