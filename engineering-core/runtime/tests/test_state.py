from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACKAGE))

from runtime.state import MAX_STATE_BYTES, SCHEMA_VERSION, StateError, StateStore


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ec state ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.base = self.root / "private state #"
        self.store = StateStore(self.base, self.project)
        self.payload = {"objective": "complete the feature", "work_units": {"one": {"status": "ready"}, "two": {}}}

    def assert_code(self, code, action, *args, **kwargs):
        with self.assertRaises(StateError) as error:
            action(*args, **kwargs)
        self.assertEqual(error.exception.code, code)
        self.assertNotIn(str(self.root), str(error.exception))

    def test_read_missing_creates_no_directories(self):
        self.assert_code("MISSING", self.store.show)
        self.assert_code("MISSING", self.store.update, 0, self.payload)
        self.assertFalse(self.base.exists())

    def test_cas_rejects_stale_revision_and_invalid_state_rolls_back(self):
        initial = self.store.initialize(self.payload)
        self.assertEqual(initial.revision, 0)
        self.assert_code("CONFLICT", self.store.initialize, self.payload)
        self.assert_code("INVALID", self.store.update, 0, {"objective": "a" * MAX_STATE_BYTES})
        self.assert_code("INVALID", self.store.update, 0, {"work_units": {"one": []}})
        self.assert_code("INVALID", self.store.update, 0, {"authority": {"limit": float("nan")}})
        self.assertEqual(self.store.show(), initial)
        updated = self.store.update(0, {**self.payload, "phase": "one"})
        self.assertEqual(updated.revision, 1)
        self.assert_code("CONFLICT", self.store.update, 0, self.payload)
        self.assertEqual(self.store.show(), updated)

    def test_two_processes_cannot_commit_the_same_revision(self):
        self.store.initialize(self.payload)
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from runtime.state import StateStore, StateError
store = StateStore(Path(sys.argv[2]), Path(sys.argv[3]))
try:
    store.update(0, {"objective": sys.argv[4]})
except StateError as exc:
    print(exc.code)
else:
    print("COMMITTED")
"""
        command = [sys.executable, "-I", "-c", script, str(PACKAGE), str(self.base), str(self.project)]
        first = subprocess.Popen([*command, "first"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        second = subprocess.Popen([*command, "second"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        results = []
        try:
            for process in (first, second):
                output, errors = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, errors)
                results.append(output.strip())
        finally:
            for process in (first, second):
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertCountEqual(results, [b"COMMITTED", b"CONFLICT"])
        self.assertEqual(self.store.show().revision, 1)

    def test_monotonic_fence_and_owned_scope(self):
        self.store.initialize(self.payload)
        first = self.store.claim("one", "builder-a")
        self.assert_code("OWNERSHIP", self.store.claim, "one", "builder-b")
        self.assert_code("INVALID", self.store.claim, "undeclared", "builder-b")
        revision = self.store.show().revision
        self.assert_code("OWNERSHIP", self.store.update, revision, self.payload)
        changed = {**self.payload, "work_units": {"one": {"status": "running"}, "two": {}}}
        self.assert_code("OWNERSHIP", self.store.update, revision, {**changed, "objective": "different"},
                         ownership=first)
        self.assert_code("OWNERSHIP", self.store.update, revision,
                         {**changed, "work_units": {"one": {}, "two": {"status": "changed"}}}, ownership=first)
        saved = self.store.update(revision, changed, ownership=first)
        self.assertEqual(saved.payload, changed)
        second = self.store.transfer(first, "builder-b")
        self.assertGreater(second.fence, first.fence)
        revision = self.store.show().revision
        self.assert_code("STALE_OWNER", self.store.update, revision, changed, ownership=first)
        self.assert_code("STALE_OWNER", self.store.release, first)
        self.store.release(second)
        reused = self.store.claim("one", "builder-a")
        self.assertGreater(reused.fence, second.fence)

    def test_reader_observes_committed_state_and_busy_writer_fails_closed(self):
        initial = self.store.initialize(self.payload)
        with sqlite3.connect(self.store.path) as locking:
            locking.execute("BEGIN IMMEDIATE")
            locking.execute("UPDATE state SET revision = revision + 1")
            self.assertEqual(self.store.show(), initial)
            self.assert_code("BUSY", self.store.update, initial.revision, self.payload)
            locking.rollback()
        locking.close()
        self.assertEqual(self.store.show(), initial)

    def test_abrupt_process_exit_discards_uncommitted_revision(self):
        initial = self.store.initialize(self.payload)
        script = """
import os
import sqlite3
import sys
connection = sqlite3.connect(sys.argv[1])
connection.execute("BEGIN IMMEDIATE")
connection.execute("UPDATE state SET revision = revision + 1")
os._exit(0)
"""
        interrupted = subprocess.run([sys.executable, "-I", "-c", script, str(self.store.path)],
                                     capture_output=True, timeout=10, check=False)
        self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
        self.assertEqual(self.store.show(), initial)
        self.assertEqual(self.store.update(initial.revision, self.payload).revision, 1)

    def test_worktrees_are_isolated_and_foreign_database_is_rejected(self):
        first = self.store.initialize(self.payload)
        worktree = self.root / "worktree"
        worktree.mkdir()
        second = StateStore(self.base, self.project, worktree)
        self.assertNotEqual(second.project_id, first.project_id)
        self.assert_code("MISSING", second.show)
        second.path.parent.mkdir()
        shutil.copyfile(self.store.backup("copy"), second.path)
        self.assert_code("FOREIGN", second.show)

    def test_checkpoint_export_and_backup_are_bounded_and_consistent(self):
        self.store.initialize(self.payload)
        revision = self.store.show().revision
        self.assertEqual(self.store.checkpoint(revision, label="first").revision, revision)
        self.assert_code("CONFLICT", self.store.checkpoint, revision, label="first")
        self.assert_code("CONFLICT", self.store.checkpoint, revision + 1, label="later")
        exported = self.store.export()
        self.assertEqual(self.store.export(), exported)
        self.assertEqual(json.loads(exported)["payload"], self.payload)
        self.store.update(revision, {**self.payload, "objective": "new"})
        self.assertEqual(self.store.read_checkpoint(revision, "first").payload, self.payload)
        self.assert_code("MISSING", self.store.read_checkpoint, revision, "other")
        path = self.store.backup("snapshot")
        with sqlite3.connect(path) as snapshot:
            self.assertEqual(snapshot.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(snapshot.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0], 1)
        snapshot.close()
        self.assert_code("CONFLICT", self.store.backup, "snapshot")

    def test_corrupt_and_unsupported_databases_are_preserved(self):
        self.store.path.parent.mkdir(parents=True)
        original = b"malformed state artifact"
        self.store.path.write_bytes(original)
        self.assert_code("CORRUPT", self.store.show)
        self.assert_code("CORRUPT", self.store.initialize, self.payload)
        self.assertEqual(self.store.path.read_bytes(), original)
        self.store.path.unlink()
        with sqlite3.connect(self.store.path) as conn:
            conn.execute("PRAGMA user_version = 32767")
        conn.close()
        self.assert_code("VERSION", self.store.show)
        self.assert_code("VERSION", self.store.initialize, self.payload)
        with sqlite3.connect(self.store.path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 32767)
        conn.close()

    def test_version_one_migration_preserves_state_and_checks_exact_schema(self):
        initial = self.store.initialize(self.payload)
        self.store.checkpoint(initial.revision, label="before-migration")
        with sqlite3.connect(self.store.path) as conn:
            conn.execute("DROP TABLE observations")
            conn.execute("PRAGMA user_version = 1")
        conn.close()

        self.assertEqual(self.store.show(), initial)
        self.assertEqual(json.loads(self.store.export())["schema_version"], 1)
        backup = self.store.backup("version-one")
        with sqlite3.connect(backup) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        conn.close()
        self.assert_code("MISSING", self.store.read_observation_claim, "unrecorded")
        self.assert_code("CONFLICT", self.store.update, 1, self.payload)
        with sqlite3.connect(self.store.path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            conn.execute("CREATE TABLE unknown (value TEXT)")
        conn.close()
        self.assert_code("VERSION", self.store.update, 0, self.payload)
        with sqlite3.connect(self.store.path) as conn:
            conn.execute("DROP TABLE unknown")
        conn.close()
        self.assertEqual(self.store.update(0, {**self.payload, "phase": "migrated"}).revision, 1)
        self.assertEqual(self.store.read_checkpoint(0, "before-migration"), initial)
        with sqlite3.connect(self.store.path) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)
        conn.close()

    def test_persist_observation_requires_current_same_session_and_matching_artifact(self):
        from runtime.evidence import BINDINGS, EvidenceSession, snapshot_candidate

        git = shutil.which("git")
        if git is None:
            self.skipTest("trusted local Git fixture requires Git")
        git = Path(git).resolve()
        git_hash = hashlib.sha256(git.read_bytes()).hexdigest()
        fixture = self.project / "fixture.txt"
        fixture.write_text("initial\n", encoding="utf-8")
        for args in (("init", "-q"), ("add", "fixture.txt"), (
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "test fixture",
        )):
            proc = subprocess.run([git, *args], cwd=self.project, capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        bindings = dict.fromkeys(BINDINGS, fixture.name)
        executable = Path(sys.executable).resolve()
        session = EvidenceSession()
        collection = session.collect(
            self.project, self.project, (str(executable), "-I", "-S", "-c", "print('fixture-output')"),
            git=git, git_sha256=git_hash, bindings=bindings,
            trusted_tools={executable: hashlib.sha256(executable.read_bytes()).hexdigest()},
            authorize=lambda invocation: True, requirement_ids=("R31",), actor_id="builder", role="writer",
        )
        current = snapshot_candidate(self.project, git=git, git_sha256=git_hash, bindings=bindings)
        self.store.initialize(self.payload)
        self.assert_code("INVALID", self.store.persist_observation, 0, EvidenceSession(), collection, current)
        self.assert_code("INVALID", self.store.persist_observation, 0, session,
                         replace(collection, artifact=b"changed"), current)
        self.assert_code("INVALID", self.store.persist_observation, 0, session, collection,
                         replace(current, worktree_sha256="0" * 64))
        self.assertEqual(self.store.show().revision, 0)

        other = self.root / "other"
        other.mkdir()
        foreign = StateStore(self.base, other)
        foreign.initialize(self.payload)
        self.assert_code("FOREIGN", foreign.persist_observation, 0, session, collection, current)
        ownership = self.store.claim("one", "other-actor")
        self.assert_code("OWNERSHIP", self.store.persist_observation, 1, session, collection, current,
                         ownership=ownership)
        ownership = self.store.transfer(ownership, "builder")
        self.assert_code("OWNERSHIP", self.store.persist_observation, 2, session, collection, current)
        with patch("runtime.state.MAX_OBSERVATIONS", 0):
            self.assert_code("LIMIT", self.store.persist_observation, 2, session, collection, current,
                             ownership=ownership)
        claim = self.store.persist_observation(2, session, collection, current, ownership=ownership)
        self.assertEqual(claim.state_revision, 3)
        self.assertEqual(claim.trust, "STORED_CLAIM")
        self.assertEqual(claim.artifact_sha256, hashlib.sha256(collection.artifact).hexdigest())
        self.assertEqual(StateStore(self.base, self.project).read_observation_claim(claim.evidence_id), claim)
        self.assert_code("CONFLICT", self.store.persist_observation, 3, session, collection, current,
                         ownership=ownership)
        self.assertEqual(self.store.show().revision, 3)
        self.assertNotIn(b"fixture-output", self.store.path.read_bytes())
        self.assertNotIn(collection.receipt.authenticator.encode("ascii"), self.store.path.read_bytes())
        with sqlite3.connect(self.store.path) as conn:
            conn.execute("UPDATE observations SET requirement_ids = ?", ('["R31","R31"]',))
        conn.close()
        self.assert_code("CORRUPT", self.store.read_observation_claim, claim.evidence_id)

    def test_state_inside_checkout_or_through_link_is_rejected(self):
        self.assert_code("UNSAFE_PATH", StateStore, self.project / "db", self.project)
        destination = self.root / "actual"
        destination.mkdir()
        try:
            self.base.symlink_to(destination, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("directory symlinks unavailable")
        self.assert_code("UNSAFE_PATH", self.store.initialize, self.payload)
        self.assertFalse(any(destination.iterdir()))

    def test_reported_reparse_point_blocks_state_creation(self):
        self.base.mkdir()
        actual_lstat = Path.lstat

        def lstat(path):
            if path == self.base:
                return type("ReparsePoint", (), {
                    "st_mode": stat.S_IFDIR, "st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT,
                })()
            return actual_lstat(path)

        with patch.object(Path, "lstat", lstat):
            self.assert_code("UNSAFE_PATH", self.store.initialize, self.payload)
        self.assertFalse(any(self.base.iterdir()))

    def test_resolved_alias_cannot_put_state_inside_checkout(self):
        alias = self.root / "checkout-alias"
        alias.mkdir()
        resolve_path = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == alias:
                return self.project
            return resolve_path(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve):
            self.assert_code("UNSAFE_PATH", StateStore, alias / "new-state", self.project)
        self.assertFalse(any(self.project.iterdir()))

    @unittest.skipUnless(os.name == "nt", "Windows drive metadata")
    def test_windows_remote_drive_is_rejected_before_filesystem_access(self):
        import ctypes

        with patch.object(ctypes.windll.kernel32, "GetDriveTypeW", return_value=4), patch.object(
            Path, "lstat", side_effect=AssertionError("remote filesystem accessed")
        ):
            self.assert_code("UNSAFE_PATH", self.store.initialize, self.payload)
        self.assertFalse(self.base.exists())


if __name__ == "__main__":
    unittest.main()
