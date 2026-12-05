from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNTIME.parent))

from runtime.evidence import EvidenceError, EvidenceSession, Freshness, snapshot_candidate


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        git = shutil.which("git")
        if git is None:
            self.skipTest("trusted Git fixture executable unavailable")
        self.git = Path(git).resolve()
        self.git_hash = file_hash(self.git)
        self.python = Path(sys.executable).resolve()
        self.session = EvidenceSession()
        folder = tempfile.TemporaryDirectory(prefix="ec evidence ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.bindings = {key: f"{key}.txt" for key in ("spec", "policy", "check_config", "oracle")}
        self.command("init", "--quiet")
        for destination in self.bindings.values():
            (self.root / destination).write_bytes(destination.encode("utf-8"))
        self.source = self.root / "modified.bin"
        self.source.write_bytes(b"\x00\x01\n")
        (self.root / ".gitignore").write_text("*.cache\n", encoding="utf-8")
        self.command("add", "--all")
        self.command("-c", "user.name=Local Test", "-c", "user.email=local@example.invalid",
                     "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture")

    def command(self, *args: str) -> None:
        subprocess.run([str(self.git), *args], cwd=self.root, capture_output=True, timeout=5, check=True)

    def snapshot(self):
        return snapshot_candidate(self.root, git=self.git, git_sha256=self.git_hash, bindings=self.bindings)

    def test_git_snapshot_survives_denied_group_signal(self):
        expected = self.snapshot()
        with patch("runtime.evidence._group_termination_available", return_value=True), patch(
            "runtime.runner._exited", side_effect=lambda child, group: child.poll() is not None,
        ), patch("runtime.runner.signal.SIGKILL", getattr(signal, "SIGKILL", 9), create=True), patch(
            "runtime.runner.os.killpg", side_effect=PermissionError, create=True,
        ) as kill_group:
            actual = self.snapshot()
        self.assertGreater(kill_group.call_count, 0)
        self.assertEqual(actual, expected)

    def collect(self, script: str):
        return self.session.collect(
            self.root, self.root, (str(self.python), "-I", "-c", script),
            git=self.git, git_sha256=self.git_hash, bindings=self.bindings,
            trusted_tools={self.python: file_hash(self.python)}, authorize=lambda invocation: True,
            requirement_ids=("r1",), actor_id="local-test", role="fixture",
        )

    def test_same_head_does_not_hide_staged_unstaged_binary_rename_or_untracked(self):
        baseline = self.snapshot()
        self.source.write_bytes(b"\x00\x01\r\n")
        changed = self.snapshot()
        self.assertEqual(changed.head, baseline.head)
        self.assertEqual(changed.index_sha256, baseline.index_sha256)
        self.assertNotEqual(changed.worktree_sha256, baseline.worktree_sha256)
        self.command("add", "modified.bin")
        staged = self.snapshot()
        self.assertNotEqual(staged.index_sha256, changed.index_sha256)
        self.source.rename(self.root / "renamed.bin")
        renamed = self.snapshot()
        self.assertNotEqual(renamed.worktree_sha256, staged.worktree_sha256)
        self.assertEqual(renamed.path_count, staged.path_count + 1)
        (self.root / "renamed.bin").unlink()
        removed = self.snapshot()
        self.assertNotEqual(removed.worktree_sha256, renamed.worktree_sha256)
        self.assertEqual(removed.path_count, staged.path_count)

    def test_ignored_file_is_outside_scope_unless_explicitly_bound(self):
        baseline = self.snapshot()
        ignored = self.root / "local.cache"
        ignored.write_bytes(b"outside scope")
        self.assertEqual(self.snapshot(), baseline)
        self.bindings["oracle"] = ignored.name
        bound = self.snapshot()
        ignored.write_bytes(b"new oracle")
        self.assertNotEqual(self.snapshot().bindings, bound.bindings)

    def test_snapshot_rejects_wrong_tool_digest_and_escaping_binding(self):
        with self.assertRaises(EvidenceError):
            snapshot_candidate(self.root, git=self.git, git_sha256="0" * 64, bindings=self.bindings)
        self.bindings["oracle"] = "../oracle.txt"
        with self.assertRaises(EvidenceError):
            self.snapshot()

    def test_inherited_git_configuration_is_not_used(self):
        baseline = self.snapshot()
        with patch.dict(os.environ, {"GIT_DIR": os.fspath(self.root / "absent"), "GIT_INDEX_FILE": "absent"}):
            self.assertEqual(self.snapshot(), baseline)

    def test_worktree_ignores_external_excludes_and_rejects_config_includes(self):
        initial = self.snapshot()
        excludes = self.root / ".git" / "external-excludes"
        excludes.write_text("additional.dat\n", encoding="utf-8")
        self.command("config", "core.excludesFile", str(excludes))
        (self.root / "additional.dat").write_bytes(b"in scope")
        self.assertEqual(self.snapshot().path_count, initial.path_count + 1)
        self.command("config", "include.path", "nonexistent-config")
        with self.assertRaisesRegex(EvidenceError, "configuration includes"):
            self.snapshot()

    def test_redirected_git_metadata_is_outside_local_evidence_scope(self):
        direct_dir = self.root / ".git"
        direct_dir.rename(self.root / "separate-metadata")
        direct_dir.write_text("gitdir: separate-metadata\n", encoding="utf-8")
        with self.assertRaisesRegex(EvidenceError, "redirected and linked"):
            self.snapshot()

    def test_snapshot_records_symlink_without_hashing_its_target_bytes(self):
        target = self.root / "link.cache"
        target.write_bytes(b"initial")
        try:
            (self.root / "link").symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest("symlink fixture unavailable")
        linked = self.snapshot()
        target.write_bytes(b"updated")
        self.assertEqual(self.snapshot(), linked)
        (self.root / "link").unlink()
        (self.root / "link").write_bytes(b"ordinary file")
        self.assertNotEqual(self.snapshot().worktree_sha256, linked.worktree_sha256)

    def test_same_session_observation_records_real_exit_and_artifact(self):
        observed = self.collect("import sys; print('local diagnostic'); sys.exit(7)")
        receipt = observed.receipt
        current = self.snapshot()
        self.assertEqual(receipt.exit_code, 7)
        self.assertIn(b"local diagnostic", observed.artifact)
        self.assertEqual(self.session.validate_observation(receipt, current, observed.artifact), Freshness.CURRENT)
        for fake in (replace(receipt, exit_code=0), {"exit_code": 7}):
            with self.subTest(fake=type(fake)):
                self.assertEqual(self.session.validate_observation(fake, current, observed.artifact), Freshness.BLOCKED)
        self.assertEqual(EvidenceSession().validate_observation(receipt, current, observed.artifact), Freshness.BLOCKED)
        for artifact in (None, observed.artifact + b"changed"):
            self.assertEqual(self.session.validate_observation(receipt, current, artifact), Freshness.BLOCKED)

    def test_run_that_changes_the_candidate_is_stale(self):
        observed = self.collect("from pathlib import Path; Path('modified.bin').write_bytes(b'changed')")
        self.assertEqual(observed.receipt.exit_code, 0)
        self.assertNotEqual(observed.receipt.before, observed.receipt.after)
        self.assertEqual(self.session.validate_observation(observed.receipt, self.snapshot(), observed.artifact),
                         Freshness.STALE)

    def test_source_or_oracle_edits_after_execution_invalidate_it(self):
        observed = self.collect("print('local output')")
        (self.root / self.bindings["oracle"]).write_bytes(b"new oracle")
        self.assertEqual(self.session.validate_observation(observed.receipt, self.snapshot(), observed.artifact),
                         Freshness.STALE)


if __name__ == "__main__":
    unittest.main()
