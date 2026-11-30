#!/usr/bin/env python3
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import NamedTuple

TOOL_VERSION = "0.1.0"
SCHEMA_VERSION = "1.0"
MAX_WORKERS = 8
LOCAL_TIMEOUT = 15
FETCH_TIMEOUT = 30
MAX_GITDIR_BYTES = 4096

SKIP_DIRS = frozenset(
    {
        ".git", "node_modules", ".venv", "venv", "__pycache__",
        ".tox", ".mypy_cache", ".pytest_cache", "dist", "build",
        "target", ".next", ".nuxt",
    }
)

# Skip Windows symlinks and NTFS junctions while allowing OneDrive cloud placeholders (0x9000001A).
REPARSE_SKIP_TAGS = (0xA0000003, 0xA000000C)
CRED_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@]+)@")


class _Porcelain(NamedTuple):
    branch: str
    commit: str | None
    detached: bool
    unborn: bool
    upstream: str | None
    ahead: int | None
    behind: int | None
    upstream_gone: bool
    staged: int
    unstaged: int
    untracked: int
    unmerged: int
    stashes: int


@dataclass(frozen=True, slots=True)
class RepoStatus:
    path: str
    branch: str = "-"
    commit: str | None = None
    detached: bool = False
    unborn: bool = False
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None
    upstream_gone: bool = False
    staged: int = 0
    unstaged: int = 0
    untracked: int = 0
    unmerged: int = 0
    stashes: int = 0
    operation: str | None = None
    user_name: str | None = None
    user_email: str | None = None
    state: str = "error"
    needs_attention: bool = True
    error: str | None = None
    fetch_error: str | None = None


@dataclass(frozen=True, slots=True)
class ScanSummary:
    total: int
    clean: int
    attention: int
    errors: int
    missing_identity: int


def redact_credentials(text: str) -> str:
    return CRED_URL_RE.sub(r"\1***@", text)


def _is_link_or_junction(entry: os.DirEntry[str]) -> bool:
    try:
        if entry.is_symlink():
            return True
        is_junc = getattr(entry, "is_junction", None)
        if is_junc is not None and is_junc():
            return True
        st = entry.stat(follow_symlinks=False)
        if getattr(st, "st_reparse_tag", 0) in REPARSE_SKIP_TAGS:
            return True
    except OSError:
        return True
    return False


def discover_repos(root: Path, max_depth: int = 3) -> list[Path]:
    repos: list[Path] = []
    root_resolved = root.resolve()

    def walk(cur: Path, depth: int, ancestors: set[tuple[int, int]]) -> None:
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            return

        if any(e.name == ".git" for e in entries):
            repos.append(cur)
            return
        if depth >= max_depth:
            return

        for entry in entries:
            if entry.name.lower() in SKIP_DIRS or _is_link_or_junction(entry):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if st.st_ino != 0 and key in ancestors:
                continue
            next_anc = ancestors | {key} if st.st_ino != 0 else ancestors
            walk(Path(entry.path), depth + 1, next_anc)

    try:
        st_root = os.stat(root)
        init_anc = {(st_root.st_dev, st_root.st_ino)} if st_root.st_ino != 0 else set()
    except OSError:
        init_anc = set()

    walk(root, 0, init_anc)

    def sort_key(p: Path) -> tuple[int, str]:
        try:
            rel = p.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel = p.as_posix()
        return (0, "") if rel == "." else (1, rel.lower())

    return sorted(repos, key=sort_key)


def parse_gitdir_pointer(repo_path: Path) -> tuple[Path | None, str | None]:
    dot_git = repo_path / ".git"
    try:
        st = os.lstat(dot_git)
    except OSError as exc:
        return None, f"cannot stat .git: {exc}"

    if stat.S_ISDIR(st.st_mode):
        return dot_git, None
    if not stat.S_ISREG(st.st_mode):
        return None, ".git is not a regular file or directory"

    try:
        with dot_git.open("rb") as fh:
            raw = fh.read(MAX_GITDIR_BYTES + 1)
    except OSError as exc:
        return None, f"cannot read .git pointer: {exc}"

    if len(raw) > MAX_GITDIR_BYTES:
        return None, ".git pointer exceeds 4096 bytes"
    if b"\x00" in raw:
        return None, ".git pointer contains NUL byte"
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, ".git pointer is not valid UTF-8"

    if not text.lower().startswith("gitdir:"):
        return None, "missing 'gitdir:' prefix in .git file"
    raw_target = text[7:].strip()
    if not raw_target:
        return None, "empty gitdir target"

    target = Path(raw_target)
    resolved = target if target.is_absolute() else (repo_path / target)
    try:
        resolved = resolved.resolve()
    except OSError as exc:
        return None, f"cannot resolve gitdir target: {exc}"
    if not resolved.is_dir():
        return None, f"gitdir target is not a directory: {raw_target}"
    return resolved, None


def classify_git_markers(git_dir: Path) -> str | None:
    if (git_dir / "rebase-merge").is_dir():
        return "rebase"
    rebase_apply = git_dir / "rebase-apply"
    if rebase_apply.is_dir():
        return "am" if (rebase_apply / "applying").is_file() else "rebase"
    for fname, label in (
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("BISECT_LOG", "bisect"),
    ):
        if (git_dir / fname).is_file():
            return label
    return None


def parse_porcelain_v2(output: str) -> _Porcelain:
    oid = head = ""
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None
    stashes = staged = unstaged = untracked = unmerged = 0

    for line in output.splitlines():
        if line.startswith("# branch.oid "):
            oid = line[13:].strip()
        elif line.startswith("# branch.head "):
            head = line[14:].strip()
        elif line.startswith("# branch.upstream "):
            upstream = line[18:].strip() or None
        elif line.startswith("# branch.ab "):
            for tok in line[12:].split():
                if tok.startswith("+"):
                    ahead = int(tok[1:])
                elif tok.startswith("-"):
                    behind = int(tok[1:])
        elif line.startswith("# stash "):
            stashes = int(line[8:].strip())
        elif line.startswith(("1 ", "2 ")):
            xy = line[2:4]
            if len(xy) == 2:
                staged += int(xy[0] != ".")
                unstaged += int(xy[1] != ".")
        elif line.startswith("u "):
            unmerged += 1
        elif line.startswith("? "):
            untracked += 1

    unborn = oid == "(initial)"
    detached = head == "(detached)"
    commit = None if unborn or not oid else oid[:7]
    branch = "HEAD (detached)" if detached else (head or "HEAD (unborn)")
    upstream_gone = bool(upstream) and ahead is None and behind is None and not unborn
    return _Porcelain(branch, commit, detached, unborn, upstream, ahead, behind, upstream_gone, staged, unstaged, untracked, unmerged, stashes)


def parse_identity_null(output: str) -> tuple[str | None, str | None]:
    name = email = None
    for rec in output.split("\0"):
        if not rec:
            continue
        key, _, val = rec.partition("\n")
        cleaned = val.strip() or None
        if key == "user.name":
            name = cleaned
        elif key == "user.email":
            email = cleaned
    return name, email


def compute_state_label(
    *,
    error: str | None,
    unmerged: int,
    operation: str | None,
    fetch_error: str | None,
    staged: int,
    unstaged: int,
    untracked: int,
    detached: bool,
    ahead: int | None,
    behind: int | None,
    upstream_gone: bool,
) -> tuple[str, bool]:
    if error:
        return "error", True
    if unmerged > 0:
        return "conflict", True
    if operation:
        return f"op:{operation}", True
    if fetch_error:
        return "fetch-err", True
    if staged + unstaged + untracked > 0:
        return "dirty", True
    if detached:
        return "detached", True
    a, b = ahead or 0, behind or 0
    if a > 0 and b > 0:
        return "diverged", True
    if a > 0:
        return "ahead", True
    if b > 0:
        return "behind", True
    if upstream_gone:
        return "gone", True
    return "clean", False


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    # Prevent git or Windows GCM from hanging on stdin/UI auth prompts during --fetch.
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ASKPASS="", SSH_ASKPASS="", SSH_ASKPASS_REQUIRE="never", DISPLAY="")
    return env


def run_git(repo_path: Path, args: list[str], *, timeout: int = LOCAL_TIMEOUT, read_only: bool = True) -> tuple[int, str, str]:
    cmd = ["git"]
    if read_only:
        cmd.append("--no-optional-locks")
    cmd.extend(["-c", "core.quotepath=false", *args])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_path),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_git_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"git timed out after {timeout}s"
    except OSError as exc:
        return -1, "", f"git failed: {exc}"


def _rel_label(repo_path: Path, root: Path) -> str:
    try:
        rel = repo_path.resolve().relative_to(root.resolve()).as_posix()
        return "." if rel == "." else rel
    except (OSError, ValueError):
        return repo_path.as_posix()


def inspect_repo(repo_path: Path, root: Path, fetch: bool = False) -> RepoStatus:
    rel = _rel_label(repo_path, root)
    git_dir, ptr_err = parse_gitdir_pointer(repo_path)
    if git_dir is None:
        return RepoStatus(path=rel, error=redact_credentials(ptr_err or "invalid .git directory"))

    fetch_error: str | None = None
    if fetch:
        frc, _, ferr = run_git(repo_path, ["fetch", "--all", "--prune", "--quiet"], timeout=FETCH_TIMEOUT, read_only=False)
        if frc != 0:
            msg = ferr.strip() or f"fetch exited {frc}"
            fetch_error = redact_credentials(msg.splitlines()[0])

    src, sout, serr = run_git(repo_path, ["status", "--porcelain=v2", "--branch", "--show-stash"])
    if src != 0:
        msg = serr.strip() or f"git status exited {src}"
        return RepoStatus(path=rel, error=redact_credentials(msg.splitlines()[0]), fetch_error=fetch_error)

    porc = parse_porcelain_v2(sout)
    operation = classify_git_markers(git_dir)
    irc, iout, _ = run_git(repo_path, ["config", "--null", "--get-regexp", r"^user\.(name|email)$"])
    user_name, user_email = parse_identity_null(iout) if irc in (0, 1) else (None, None)

    state, needs_attention = compute_state_label(
        error=None,
        unmerged=porc.unmerged,
        operation=operation,
        fetch_error=fetch_error,
        staged=porc.staged,
        unstaged=porc.unstaged,
        untracked=porc.untracked,
        detached=porc.detached,
        ahead=porc.ahead,
        behind=porc.behind,
        upstream_gone=porc.upstream_gone,
    )
    return RepoStatus(
        path=rel,
        **porc._asdict(),
        operation=operation,
        user_name=user_name,
        user_email=user_email,
        state=state,
        needs_attention=needs_attention,
        fetch_error=fetch_error,
    )


def scan_fleet(repos: list[Path], root: Path, fetch: bool = False) -> list[RepoStatus]:
    if not repos:
        return []
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(repos))) as pool:
        return list(pool.map(lambda r: inspect_repo(r, root, fetch=fetch), repos))


def summarize(statuses: list[RepoStatus]) -> ScanSummary:
    total = len(statuses)
    attention = sum(1 for r in statuses if r.needs_attention)
    errors = sum(1 for r in statuses if r.error is not None or r.fetch_error is not None)
    missing_id = sum(1 for r in statuses if r.error is None and (not r.user_name or not r.user_email))
    return ScanSummary(total=total, clean=total - attention, attention=attention, errors=errors, missing_identity=missing_id)


def _ascii(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def _changes_cell(r: RepoStatus) -> str:
    if r.error:
        return "-"
    parts = [tok for cond, tok in (
        (r.unmerged, f"!{r.unmerged}"),
        (r.staged, f"+{r.staged}"),
        (r.unstaged, f"~{r.unstaged}"),
        (r.untracked, f"?{r.untracked}"),
        (r.stashes, f"stash:{r.stashes}"),
    ) if cond]
    return " ".join(parts) if parts else "-"


def _sync_cell(r: RepoStatus) -> str:
    if r.error:
        return "-"
    if r.upstream_gone:
        return "gone"
    if not r.upstream:
        return "-"
    a, b = r.ahead or 0, r.behind or 0
    if a > 0 and b > 0:
        return f"+{a}/-{b}"
    if a > 0:
        return f"+{a}"
    if b > 0:
        return f"-{b}"
    return "="


def format_table(statuses: list[RepoStatus], summary: ScanSummary, dirty_only: bool = False) -> str:
    shown = [r for r in statuses if r.needs_attention] if dirty_only else statuses
    lines: list[str] = []
    if not statuses:
        lines.append("No git repositories found.")
    elif not shown:
        lines.append("All repositories clean.")
    else:
        rows = [(_ascii(r.path), _ascii(r.branch), _ascii(r.state), _changes_cell(r), _sync_cell(r)) for r in shown]
        headers = ("REPO", "BRANCH", "STATE", "CHANGES", "SYNC")
        widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(headers)]
        lines.append("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip())
        lines.extend("  ".join(row[i].ljust(widths[i]) for i in range(5)).rstrip() for row in rows)

    err_rows = [r for r in shown if r.error or r.fetch_error]
    if err_rows:
        lines.extend(["", "Errors:"])
        lines.extend(f"  {_ascii(r.path)}: {_ascii(r.error or r.fetch_error or '')}" for r in err_rows)

    if summary.missing_identity:
        lines.extend(["", f"Note: {summary.missing_identity} repo(s) missing git user.name or user.email."])

    err_note = f", incl. {summary.errors} error(s)" if summary.errors else ""
    lines.extend(["", f"Summary: {summary.total} repos ({summary.clean} clean, {summary.attention} attention{err_note})"])
    return "\n".join(lines)


def format_json(*, root: Path, max_depth: int, fetched: bool, dirty_only: bool, statuses: list[RepoStatus], summary: ScanSummary, error: str | None = None) -> str:
    shown = [r for r in statuses if r.needs_attention] if dirty_only else statuses
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "root": str(root),
        "max_depth": max_depth,
        "fetched": fetched,
        "dirty_only": dirty_only,
        "error": error,
        "summary": asdict(summary),
        "repos": [asdict(r) for r in shown],
    }
    return json.dumps(payload, indent=2, ensure_ascii=True)


class _CLIParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def build_parser() -> _CLIParser:
    parser = _CLIParser(prog="gitfleet", description="Scan a folder of local git repositories for dirty state, sync drift, and stuck operations.")
    parser.add_argument("path", nargs="?", default=".", help="Root folder to scan (default: .)")
    parser.add_argument("--depth", type=int, default=3, help="Max directory depth to scan (default: 3)")
    parser.add_argument("--dirty", action="store_true", help="Show only repositories needing attention")
    parser.add_argument("--fetch", action="store_true", help="Run non-interactive git fetch before checking sync")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON v1.0 output")
    parser.add_argument("--version", action="version", version=f"gitfleet {TOOL_VERSION}")
    return parser


def _fail_exit_2(msg: str, *, as_json: bool, root: Path, max_depth: int, fetched: bool, dirty_only: bool) -> int:
    if as_json:
        print(format_json(root=root, max_depth=max_depth, fetched=fetched, dirty_only=dirty_only, statuses=[], summary=ScanSummary(0, 0, 0, 0, 0), error=msg))
    else:
        print(f"gitfleet: error: {_ascii(msg)}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except OSError:
                pass

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    try:
        args = build_parser().parse_args(raw_argv)
    except ValueError as exc:
        return _fail_exit_2(str(exc), as_json=want_json, root=Path(".").resolve(), max_depth=3, fetched=False, dirty_only=False)

    root = Path(args.path).resolve()
    fail_ctx = {"as_json": args.as_json, "root": root, "max_depth": args.depth, "fetched": args.fetch, "dirty_only": args.dirty}
    if args.depth < 0:
        return _fail_exit_2("--depth must be >= 0", **fail_ctx)
    if not root.exists():
        return _fail_exit_2(f"path does not exist: {args.path}", **fail_ctx)
    if not root.is_dir():
        return _fail_exit_2(f"path is not a directory: {args.path}", **fail_ctx)
    try:
        with os.scandir(root):
            pass
    except OSError as exc:
        return _fail_exit_2(f"cannot read directory: {exc}", **fail_ctx)
    if shutil.which("git") is None:
        return _fail_exit_2("git executable not found in PATH", **fail_ctx)

    statuses = scan_fleet(discover_repos(root, max_depth=args.depth), root, fetch=args.fetch)
    summary = summarize(statuses)
    if args.as_json:
        print(format_json(root=root, max_depth=args.depth, fetched=args.fetch, dirty_only=args.dirty, statuses=statuses, summary=summary))
    else:
        print(format_table(statuses, summary, dirty_only=args.dirty))
    return 1 if summary.attention > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
