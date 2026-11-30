from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import gitfleet


def _force_rmtree(path: Path) -> None:
    def _handle_ro(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_ro)
    else:
        shutil.rmtree(path, onerror=_handle_ro)


class _TempDirCase(unittest.TestCase):
    def make_tempdir(self) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="gitfleet_test_"))
        self.addCleanup(_force_rmtree, tmp)
        return tmp


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_committed_repo(repo: Path, filename: str = "README.md", body: str = "hello\n") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / filename).write_text(body, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", "init")


class TestParsersAndSecurity(_TempDirCase):
    def test_porcelain_counts_and_unmerged_disjoint(self) -> None:
        raw = (
            "# branch.oid 1234567890abcdef\n"
            "# branch.head main\n"
            "# branch.upstream origin/main\n"
            "# branch.ab +2 -1\n"
            "# stash 3\n"
            "1 M. N... 100644 100644 100644 a b staged.py\n"
            "1 .M N... 100644 100644 100644 a b modified.py\n"
            "1 MM N... 100644 100644 100644 a b both.py\n"
            "2 R. N... 100644 100644 100644 a b R100 new.py\told.py\n"
            "u UU N... 100644 100644 100644 100644 a b c conflict.py\n"
            "? untracked.txt\n"
        )
        p = gitfleet.parse_porcelain_v2(raw)
        self.assertEqual(p.branch, "main")
        self.assertEqual(p.commit, "1234567")
        self.assertEqual((p.ahead, p.behind, p.stashes), (2, 1, 3))
        self.assertEqual((p.staged, p.unstaged, p.untracked, p.unmerged), (3, 2, 1, 1))

    def test_porcelain_unborn_detached_gone_and_no_upstream(self) -> None:
        unborn = gitfleet.parse_porcelain_v2("# branch.oid (initial)\n# branch.head main\n")
        self.assertTrue(unborn.unborn)
        self.assertIsNone(unborn.commit)
        self.assertFalse(unborn.upstream_gone)

        detached = gitfleet.parse_porcelain_v2("# branch.oid abcdef123456\n# branch.head (detached)\n")
        self.assertTrue(detached.detached)
        self.assertEqual(detached.branch, "HEAD (detached)")

        gone = gitfleet.parse_porcelain_v2(
            "# branch.oid abcdef123456\n# branch.head feat\n# branch.upstream origin/feat\n"
        )
        self.assertTrue(gone.upstream_gone)

        local_only = gitfleet.parse_porcelain_v2("# branch.oid abcdef123456\n# branch.head local\n")
        self.assertIsNone(local_only.upstream)
        self.assertFalse(local_only.upstream_gone)

    def test_gitdir_pointer_valid_and_malformed(self) -> None:
        tmp = self.make_tempdir()
        real_git = tmp / "actual.git"
        real_git.mkdir()
        repo = tmp / "wt"
        repo.mkdir()
        (repo / ".git").write_text("gitdir: ../actual.git\n", encoding="utf-8")
        resolved, err = gitfleet.parse_gitdir_pointer(repo)
        self.assertIsNone(err)
        self.assertEqual(resolved, real_git.resolve())

        for bad_bytes, expected_sub in (
            (b"not a gitdir", "missing 'gitdir:'"),
            (b"gitdir: a\x00b", "NUL"),
            (b"\xff\xfe\xfd", "UTF-8"),
            (b"gitdir: " + b"x" * 4100, "4096"),
            (b"gitdir: ./missing_dir", "not a directory"),
        ):
            (repo / ".git").write_bytes(bad_bytes)
            gdir, gerr = gitfleet.parse_gitdir_pointer(repo)
            self.assertIsNone(gdir)
            self.assertIn(expected_sub, gerr or "")

    def test_classify_git_markers_priority_and_am(self) -> None:
        tmp = self.make_tempdir()
        gdir = tmp / ".git"
        gdir.mkdir()
        self.assertIsNone(gitfleet.classify_git_markers(gdir))

        (gdir / "BISECT_LOG").write_text("", encoding="utf-8")
        self.assertEqual(gitfleet.classify_git_markers(gdir), "bisect")
        (gdir / "REVERT_HEAD").write_text("", encoding="utf-8")
        self.assertEqual(gitfleet.classify_git_markers(gdir), "revert")
        (gdir / "CHERRY_PICK_HEAD").write_text("", encoding="utf-8")
        self.assertEqual(gitfleet.classify_git_markers(gdir), "cherry-pick")
        (gdir / "MERGE_HEAD").write_text("", encoding="utf-8")
        self.assertEqual(gitfleet.classify_git_markers(gdir), "merge")
        (gdir / "rebase-apply").mkdir()
        self.assertEqual(gitfleet.classify_git_markers(gdir), "rebase")
        (gdir / "rebase-apply" / "applying").write_text("", encoding="utf-8")
        self.assertEqual(gitfleet.classify_git_markers(gdir), "am")
        (gdir / "rebase-merge").mkdir()
        self.assertEqual(gitfleet.classify_git_markers(gdir), "rebase")

    def test_redact_credentials_preserves_ssh(self) -> None:
        msg = "fatal: unable to access 'https://user:ghp_secret123@github.com/org/repo.git/' and git@github.com:org/repo.git"
        redacted = gitfleet.redact_credentials(msg)
        self.assertNotIn("ghp_secret123", redacted)
        self.assertIn("https://***@github.com/org/repo.git/", redacted)
        self.assertIn("git@github.com:org/repo.git", redacted)

    def test_parse_identity_null_precedence(self) -> None:
        raw = "user.name\nGlobal Name\0user.email\nglobal@example.com\0user.name\nLocal Name\0user.email\n\0"
        name, email = gitfleet.parse_identity_null(raw)
        self.assertEqual(name, "Local Name")
        self.assertIsNone(email)


class TestDiscoveryAndWindowsSafety(_TempDirCase):
    def test_depth_skip_dirs_non_descent_and_posix_sort(self) -> None:
        tmp = self.make_tempdir()
        for rel in ("zeta", "alpha", "group/beta", "deep/a/b/too_deep", "node_modules/ignored_pkg"):
            (tmp / rel / ".git").mkdir(parents=True)
        # Nested submodule inside alpha must not be discovered as a separate repo
        (tmp / "alpha" / "sub" / ".git").mkdir(parents=True)

        found_d2 = [p.relative_to(tmp).as_posix() for p in gitfleet.discover_repos(tmp, max_depth=2)]
        self.assertEqual(found_d2, ["alpha", "group/beta", "zeta"])

        found_d0 = [p.relative_to(tmp / "alpha").as_posix() for p in gitfleet.discover_repos(tmp / "alpha", max_depth=0)]
        self.assertEqual(found_d0, ["."])

    def test_reparse_tags_skip_junction_allow_onedrive(self) -> None:
        class _FakeEntry:
            def __init__(self, tag: int) -> None:
                self._tag = tag

            def is_symlink(self) -> bool:
                return False

            def is_junction(self) -> bool:
                return False

            def stat(self, follow_symlinks: bool = False):
                return mock.Mock(st_reparse_tag=self._tag)

        self.assertTrue(gitfleet._is_link_or_junction(_FakeEntry(0xA0000003)))
        self.assertTrue(gitfleet._is_link_or_junction(_FakeEntry(0xA000000C)))
        self.assertFalse(gitfleet._is_link_or_junction(_FakeEntry(0x9000001A)))

    def test_junction_or_symlink_loop_skipped(self) -> None:
        tmp = self.make_tempdir()
        real_repo = tmp / "real"
        (real_repo / ".git").mkdir(parents=True)
        link_path = tmp / "loop_link"
        if os.name == "nt":
            res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(tmp)], capture_output=True)
            if res.returncode != 0:
                raise unittest.SkipTest("mklink /J unavailable")
        else:
            os.symlink(tmp, link_path)

        found = [p.relative_to(tmp).as_posix() for p in gitfleet.discover_repos(tmp, max_depth=3)]
        self.assertEqual(found, ["real"])


class TestGitIntegration(_TempDirCase):
    def test_clean_repo_with_identity_and_no_upstream(self) -> None:
        tmp = self.make_tempdir()
        repo = tmp / "app"
        _init_committed_repo(repo)
        status = gitfleet.inspect_repo(repo, tmp)
        self.assertEqual(status.state, "clean")
        self.assertFalse(status.needs_attention)
        self.assertEqual(status.user_name, "Test User")
        self.assertEqual(status.user_email, "test@example.com")
        self.assertIsNone(status.upstream)

    def test_dirty_vs_stash_only_clean(self) -> None:
        tmp = self.make_tempdir()
        repo = tmp / "stashrepo"
        _init_committed_repo(repo)
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        dirty = gitfleet.inspect_repo(repo, tmp)
        self.assertEqual(dirty.state, "dirty")
        self.assertTrue(dirty.needs_attention)
        self.assertEqual(dirty.unstaged, 1)

        _git(repo, "stash", "push", "-m", "wip")
        stashed = gitfleet.inspect_repo(repo, tmp)
        self.assertEqual(stashed.state, "clean")
        self.assertFalse(stashed.needs_attention)
        self.assertEqual(stashed.stashes, 1)

    def test_worktree_gitdir_detached_and_rebase_marker(self) -> None:
        tmp = self.make_tempdir()
        main_repo = tmp / "main"
        _init_committed_repo(main_repo)
        wt_repo = tmp / "wt_detached"
        _git(main_repo, "worktree", "add", "--detach", str(wt_repo))

        wt_status = gitfleet.inspect_repo(wt_repo, tmp)
        self.assertTrue(wt_status.detached)
        self.assertEqual(wt_status.state, "detached")

        gdir, _ = gitfleet.parse_gitdir_pointer(wt_repo)
        assert gdir is not None
        (gdir / "rebase-merge").mkdir()
        wt_rebase = gitfleet.inspect_repo(wt_repo, tmp)
        self.assertEqual(wt_rebase.operation, "rebase")
        self.assertEqual(wt_rebase.state, "op:rebase")

    def test_real_merge_conflict(self) -> None:
        tmp = self.make_tempdir()
        repo = tmp / "conflict"
        _init_committed_repo(repo, "file.txt", "base\n")
        _git(repo, "checkout", "-b", "side")
        (repo / "file.txt").write_text("side\n", encoding="utf-8")
        _git(repo, "commit", "-am", "side")
        _git(repo, "checkout", "main")
        (repo / "file.txt").write_text("main\n", encoding="utf-8")
        _git(repo, "commit", "-am", "main")
        _git(repo, "merge", "side", check=False)

        status = gitfleet.inspect_repo(repo, tmp)
        self.assertEqual(status.state, "conflict")
        self.assertEqual(status.unmerged, 1)
        self.assertEqual(status.operation, "merge")

    def test_bare_remote_ahead_behind_fetch_and_gone(self) -> None:
        tmp = self.make_tempdir()
        bare = tmp / "remote.git"
        _git(tmp, "init", "--bare", "-b", "main", str(bare))

        repo_a = tmp / "clone_a"
        _git(tmp, "clone", str(bare), str(repo_a))
        _git(repo_a, "config", "user.name", "A")
        _git(repo_a, "config", "user.email", "a@example.com")
        (repo_a / "a.txt").write_text("1\n", encoding="utf-8")
        _git(repo_a, "add", "a.txt")
        _git(repo_a, "commit", "-m", "c1")
        _git(repo_a, "push", "-u", "origin", "main")

        repo_b = tmp / "clone_b"
        _git(tmp, "clone", str(bare), str(repo_b))
        _git(repo_b, "config", "user.name", "B")
        _git(repo_b, "config", "user.email", "b@example.com")

        # Ahead in repo_a
        (repo_a / "a.txt").write_text("2\n", encoding="utf-8")
        _git(repo_a, "commit", "-am", "c2")
        self.assertEqual(gitfleet.inspect_repo(repo_a, tmp).state, "ahead")
        _git(repo_a, "push")

        # Behind in repo_b after --fetch
        st_b = gitfleet.inspect_repo(repo_b, tmp, fetch=True)
        self.assertEqual(st_b.state, "behind")
        self.assertEqual(st_b.behind, 1)

        # Gone upstream after deleting remote branch and pruning
        _git(repo_a, "checkout", "-b", "feat")
        _git(repo_a, "push", "-u", "origin", "feat")
        _git(repo_a, "push", "origin", "--delete", "feat")
        st_gone = gitfleet.inspect_repo(repo_a, tmp, fetch=True)
        self.assertTrue(st_gone.upstream_gone)
        self.assertEqual(st_gone.state, "gone")

    def test_corrupt_repo_isolated_from_healthy_sibling(self) -> None:
        tmp = self.make_tempdir()
        healthy = tmp / "healthy"
        _init_committed_repo(healthy)
        broken = tmp / "broken"
        broken.mkdir()
        (broken / ".git").write_text("corrupt pointer", encoding="utf-8")

        statuses = gitfleet.scan_fleet(gitfleet.discover_repos(tmp), tmp)
        by_path = {s.path: s for s in statuses}
        self.assertEqual(by_path["healthy"].state, "clean")
        self.assertEqual(by_path["broken"].state, "error")
        self.assertIsNotNone(by_path["broken"].error)


class TestCLIAndContracts(_TempDirCase):
    def test_exit_0_1_and_dirty_preserves_full_summary(self) -> None:
        tmp = self.make_tempdir()
        _init_committed_repo(tmp / "clean_repo")
        buf0 = io.StringIO()
        with contextlib.redirect_stdout(buf0):
            rc0 = gitfleet.main([str(tmp)])
        self.assertEqual(rc0, 0)
        self.assertIn("Summary: 1 repos (1 clean, 0 attention)", buf0.getvalue())

        (tmp / "dirty_repo").mkdir()
        _init_committed_repo(tmp / "dirty_repo")
        (tmp / "dirty_repo" / "new.txt").write_text("x", encoding="utf-8")
        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc1 = gitfleet.main([str(tmp), "--dirty"])
        self.assertEqual(rc1, 1)
        out1 = buf1.getvalue()
        self.assertIn("dirty_repo", out1)
        self.assertNotIn("clean_repo", out1)
        self.assertIn("Summary: 2 repos (1 clean, 1 attention)", out1)

    def test_json_v1_schema_across_exit_codes(self) -> None:
        tmp = self.make_tempdir()
        _init_committed_repo(tmp / "r1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = gitfleet.main([str(tmp), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["schema_version"], "1.0")
        self.assertEqual(data["tool_version"], "0.1.0")
        self.assertIsNone(data["error"])
        self.assertEqual(data["summary"]["total"], 1)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = gitfleet.main([str(tmp / "missing"), "--json"])
        self.assertEqual(rc2, 2)
        err_data = json.loads(buf2.getvalue())
        self.assertEqual(err_data["schema_version"], "1.0")
        self.assertIsNotNone(err_data["error"])

    def test_fail_fast_exit_2_validations(self) -> None:
        tmp = self.make_tempdir()
        f = tmp / "file.txt"
        f.write_text("x", encoding="utf-8")

        for argv in (
            [str(tmp / "nope")],
            [str(f)],
            [str(tmp), "--depth", "-1"],
            ["--unknown-flag"],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gitfleet.main(argv), 2)

        with mock.patch("gitfleet.shutil.which", return_value=None):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gitfleet.main([str(tmp)]), 2)

    def test_ascii_table_cp437_safe_and_redacts_errors(self) -> None:
        statuses = [
            gitfleet.RepoStatus(
                path="repo-\u2014-\U0001f680",
                branch="feat/\u00e9",
                state="error",
                needs_attention=True,
                error=gitfleet.redact_credentials("https://tok:supersecret@github.com/a/b.git"),
            )
        ]
        rendered = gitfleet.format_table(statuses, gitfleet.summarize(statuses))
        rendered.encode("cp437")
        self.assertNotIn("supersecret", rendered)
        self.assertIn("https://***@github.com/a/b.git", rendered)


if __name__ == "__main__":
    unittest.main()
