# GitFleet

Zero-dependency Python 3.10+ CLI that scans a folder of local git repositories in parallel and reports dirty working trees, sync drift, missing git identity, and stuck rebase/merge/cherry-pick states.

Companion to [repofresh](https://github.com/liferes/repofresh): `repofresh` audits GitHub metadata; `GitFleet` audits your local repos.

<img src="docs/demo.gif" alt="GitFleet scanning local git repositories for dirty state, sync drift, and stuck operations" width="880">

See [docs/gitfleet-architecture.excalidraw](docs/gitfleet-architecture.excalidraw) for the architecture diagram.

## Usage

```bash
python gitfleet.py
python gitfleet.py ~/projects --depth 2
python gitfleet.py ~/projects --dirty
python gitfleet.py ~/projects --fetch
python gitfleet.py ~/projects --json
```

Example output:

```text
REPO          BRANCH  STATE      CHANGES          SYNC
disk-cleaner  main    clean      -                =
envguard      main    dirty      ~1 ?2            +1
everyagent    main    op:rebase  +1               +2/-1
snapfind      main    clean      -                -

Note: 1 repo(s) missing git user.name or user.email.

Summary: 4 repos (2 clean, 2 attention)
```

## Flags

- `path`: Root directory to scan (default: `.`)
- `--depth N`: Maximum directory depth to scan (default: `3`)
- `--dirty`: Show only repositories needing attention (summary still counts the full fleet)
- `--fetch`: Run non-interactive `git fetch --all --prune --quiet` before checking sync
- `--json`: Output JSON (`schema_version: "1.0"`, `tool_version: "0.1.0"`)
- `--version`: Print version (`gitfleet 0.1.0`)

## States and columns

- `STATE`: `clean`, `dirty`, `ahead`, `behind`, `diverged`, `gone`, `detached`, `op:rebase`, `op:am`, `op:merge`, `op:cherry-pick`, `op:revert`, `op:bisect`, `conflict`, `fetch-err`, or `error`
- `CHANGES`: `!<unmerged> +<staged> ~<unstaged> ?<untracked> stash:<n>`
- `SYNC`: `=` up to date, `+A` ahead, `-B` behind, `+A/-B` diverged, `gone` missing upstream, `-` no upstream

Read-only by default (`--no-optional-locks` on status/config; network runs only with `--fetch`). Stashes, unborn clean repos, local branches without an upstream, and missing `user.name`/`user.email` are informational and do not fail the run.

## Exit codes

- `0`: All scanned repositories are clean (or none found)
- `1`: One or more repositories need attention or errored
- `2`: Invalid CLI usage, missing/unreadable path, negative `--depth`, or `git` missing from `PATH`

## Tests

```bash
python -m unittest discover -s . -v
```
