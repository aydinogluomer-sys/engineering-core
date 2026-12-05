from __future__ import annotations

import hashlib
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.contract import OperationStatus, VerificationStatus
from runtime.runner import MAX_OUTPUT_BYTES, Invocation, _local_path, run


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.executable = Path(sys.executable).resolve()
        cls.digest = hashlib.sha256(cls.executable.read_bytes()).hexdigest()

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="ec runner örnek ")
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name).resolve()
        self.calls = []

    def authorize(self, action: Invocation):
        self.calls.append(action)
        return True

    def invoke(self, code, *args, **kwargs):
        options = {"trusted_tools": {self.executable: self.digest}, "authorize": self.authorize}
        options.update(kwargs)
        return run(self.project, self.project, (str(self.executable), "-I", "-S", "-c", code, *args), **options)

    @unittest.skipUnless(os.name == "nt", "Windows drive mappings")
    def test_remote_drive_is_rejected_before_path_metadata(self):
        with patch("runtime.runner._local_windows_anchor", return_value=False), patch.object(Path, "lstat") as inspect:
            with self.assertRaisesRegex(ValueError, "unsupported Windows path"):
                _local_path(Path("Z:/fixture"))
            inspect.assert_not_called()

    def test_redacts_standard_basic_auth_and_query_credentials(self):
        outcome = self.invoke(
            "print('Authorization: Basic dXNlcjpwYXNz'); "
            "print('https://example.invalid/?access_token=query-fixture-secret&keep=visible')"
        )
        self.assertEqual(outcome.process_exit_code, 0)
        self.assertNotIn(b"dXNlcjpwYXNz", outcome.redacted_output)
        self.assertNotIn(b"query-fixture-secret", outcome.redacted_output)
        self.assertIn(b"keep=visible", outcome.redacted_output)

    def test_preserves_explicit_argv_and_predictable_invocation_fingerprint(self):
        argument = "a & example"
        for _ in range(2):
            outcome = self.invoke("import sys; print(sys.argv[1])", argument)
            self.assertEqual(outcome.operation_status, OperationStatus.OK, outcome)
            self.assertEqual(outcome.verification_status, VerificationStatus.UNVERIFIED)
            self.assertEqual(outcome.process_exit_code, 0)
            self.assertIn(argument.encode(), outcome.redacted_output)
            self.assertEqual(outcome.output_sha256, hashlib.sha256(outcome.redacted_output).hexdigest())
        self.assertEqual(self.calls[0].fingerprint, self.calls[1].fingerprint)
        self.invoke("import sys; print(sys.argv[1])", "changed")
        self.assertNotEqual(self.calls[0].fingerprint, self.calls[-1].fingerprint)

    def test_denied_before_launch_and_missing_authority_cannot_create_output(self):
        statement = "from pathlib import Path; Path('created').touch()"
        for authorization in (lambda action: False, lambda action: 1):
            outcome = self.invoke(statement, authorize=authorization)
            self.assertEqual(outcome.operation_status, OperationStatus.DENIED)
            self.assertEqual(outcome.verification_status, VerificationStatus.BLOCKED)
            self.assertIsNone(outcome.process_exit_code)
        self.assertFalse((self.project / "created").exists())
        outcome = self.invoke(statement, require_tree_termination=True)
        self.assertEqual(outcome.operation_status, OperationStatus.DENIED)
        self.assertFalse(self.calls)

    def test_project_fake_and_path_discovery_are_rejected(self):
        name = "git.exe" if os.name == "nt" else "git"
        fake = self.project / name
        fake.write_bytes(b"disallowed")
        fake.chmod(0o700)
        with patch.dict(os.environ, {"PATH": os.fspath(self.project)}):
            for executable in (name, str(fake)):
                outcome = run(self.project, self.project, (executable, "--version"),
                              trusted_tools={fake: hashlib.sha256(fake.read_bytes()).hexdigest()},
                              authorize=self.authorize)
                self.assertEqual(outcome.operation_status, OperationStatus.DENIED)
        self.assertFalse(self.calls)

    def test_escapes_and_wrong_executable_hash_are_rejected(self):
        result = run(self.project, self.project.parent, (str(self.executable), "--version"),
                     trusted_tools={self.executable: self.digest}, authorize=self.authorize)
        self.assertEqual(result.operation_status, OperationStatus.DENIED)
        self.assertEqual(self.invoke("pass", trusted_tools={self.executable: "0" * 64}).operation_status,
                         OperationStatus.DENIED)
        self.assertFalse(self.calls)

    def test_missing_binary_and_windows_batch_wrapper_are_rejected(self):
        for name in ("missing.exe", "wrapper.cmd"):
            tool = self.project.parent / name
            result = run(self.project, self.project, (str(tool),),
                         trusted_tools={tool: self.digest}, authorize=self.authorize)
            self.assertEqual(result.operation_status, OperationStatus.DENIED)

    def test_symlink_path_is_rejected_when_supported(self):
        link = self.project / "link"
        try:
            link.symlink_to(self.project.parent, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("directory symlink unavailable in this host")
        result = run(self.project, link, (str(self.executable), "--version"),
                     trusted_tools={self.executable: self.digest}, authorize=self.authorize)
        self.assertEqual(result.operation_status, OperationStatus.DENIED)

    def test_nonzero_exit_and_mixed_output_are_observations(self):
        outcome = self.invoke("import sys; print('normal'); print('Error: issue', file=sys.stderr); sys.exit(17)")
        self.assertEqual(outcome.operation_status, OperationStatus.OK, outcome)
        self.assertEqual(outcome.verification_status, VerificationStatus.UNVERIFIED)
        self.assertEqual(outcome.process_exit_code, 17)
        self.assertIn("normal", outcome.summary)
        self.assertIn("Error: issue", outcome.summary)

    def test_redacts_reassembled_secrets_and_does_not_inherit_environment(self):
        statement = (
            "import os, time; os.write(1, b'Authorization: Bearer private'); time.sleep(0.04); "
            r"os.write(1, b'ExampleToken\nhttps://sample:usersecret@example.invalid\n'); "
            "print('customPrivateValue'); print(os.environ.get('EC_SECRET_TEST', 'absent'))"
        )
        with patch.dict(os.environ, {"EC_SECRET_TEST": "customPrivateValue"}):
            outcome = self.invoke(statement)
        self.assertEqual(outcome.process_exit_code, 0, outcome)
        for secret in (b"privateExampleToken", b"usersecret", b"customPrivateValue"):
            self.assertNotIn(secret, outcome.redacted_output)
        self.assertIn(b"[REDACTED]", outcome.redacted_output)
        self.assertIn(b"absent", outcome.redacted_output)

    def test_deduplicates_repeated_lines_and_keeps_a_tail_failure(self):
        outcome = self.invoke(r"print('repeated\n' * 20000, end=''); print('CRITICAL: tail failure')")
        self.assertEqual(outcome.process_exit_code, 0, outcome)
        self.assertTrue(outcome.truncated)
        self.assertGreaterEqual(outcome.omitted_lines, 19999)
        self.assertTrue(any("20000" in line for line in outcome.summary))
        self.assertIn("CRITICAL: tail failure", outcome.summary)

    def test_combined_output_overflow_discards_partial_secret(self):
        outcome = self.invoke(
            "import os; os.write(1, b'x' * 600000); os.write(2, b'y' * 600000);",
        )
        self.assertLess(MAX_OUTPUT_BYTES, 1200000)
        self.assertEqual(outcome.operation_status, OperationStatus.ERROR, outcome)
        self.assertEqual(outcome.redacted_output, b"")
        self.assertIsNone(outcome.output_sha256)
        self.assertTrue(outcome.truncated)
        self.assertIn("combined output limit exceeded", outcome.limitations)

    def test_invalid_output_encoding_is_bounded(self):
        small = self.invoke(r"import os; os.write(1, b'\xff\n')")
        self.assertEqual(small.process_exit_code, 0, small)
        self.assertIn("�".encode(), small.redacted_output)
        large = self.invoke(r"import os; os.write(1, b'\xff' * 400000)")
        self.assertEqual(large.operation_status, OperationStatus.ERROR, large)
        self.assertEqual(large.redacted_output, b"")
        self.assertIn("sanitized output limit exceeded", large.limitations)

    def test_cancellation_stops_the_active_process(self):
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            return calls >= 4

        result = self.invoke("import time; time.sleep(5)", cancelled=cancel)
        self.assertEqual(result.operation_status, OperationStatus.ERROR, result)
        self.assertIsNotNone(result.process_exit_code)
        self.assertIn("cancelled", result.limitations)

    def test_timeout_is_bounded(self):
        start = time.monotonic()
        outcome = self.invoke("import time; time.sleep(5)", timeout=0.15)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(outcome.operation_status, OperationStatus.TIMEOUT, outcome)
        self.assertIsNotNone(outcome.process_exit_code)

    def test_posix_without_group_wait_uses_direct_process_timeout(self):
        with patch("runtime.runner._group_termination_available", return_value=False), patch(
            "runtime.runner.os.killpg", create=True,
        ) as kill_group:
            outcome = self.invoke("import time; time.sleep(5)", timeout=0.15)
        self.assertEqual(outcome.operation_status, OperationStatus.TIMEOUT, outcome)
        self.assertIsNotNone(outcome.process_exit_code)
        self.assertEqual(outcome.termination_scope, "DIRECT_PROCESS")
        kill_group.assert_not_called()

    def test_group_signal_denial_preserves_exit_and_bounds_timeout(self):
        cases = (
            ("print('completed')", 5, OperationStatus.OK),
            ("import time; time.sleep(5)", 0.15, OperationStatus.TIMEOUT),
        )
        for code, timeout, expected in cases:
            with self.subTest(expected=expected), patch(
                "runtime.runner._group_termination_available", return_value=True,
            ), patch(
                "runtime.runner._exited", side_effect=lambda child, group: child.poll() is not None,
            ), patch("runtime.runner.signal.SIGKILL", getattr(signal, "SIGKILL", 9), create=True), patch(
                "runtime.runner.os.killpg", side_effect=PermissionError, create=True,
            ) as kill_group:
                outcome = self.invoke(code, timeout=timeout)
                kill_group.assert_called_once()
                self.assertEqual(outcome.operation_status, expected, outcome)
                self.assertIsNotNone(outcome.process_exit_code)
                self.assertEqual(outcome.termination_scope, "DIRECT_PROCESS")
                if expected == OperationStatus.OK:
                    self.assertEqual(outcome.process_exit_code, 0)
                    self.assertIn(b"completed", outcome.redacted_output)
                else:
                    self.assertIn("timeout", outcome.limitations)

    def test_child_retaining_pipes_does_not_stall_capture(self):
        finished = self.project / "descendant-finished"
        start = time.monotonic()
        outcome = self.invoke(
            "import os, subprocess, sys; subprocess.Popen([sys.executable, '-I', '-S', '-c', "
            "'from pathlib import Path; import sys, time; time.sleep(1); Path(sys.argv[1]).touch()', "
            "sys.argv[1]], close_fds=False, cwd=os.path.dirname(os.getcwd()))",
            str(finished), timeout=1,
        )
        self.assertLess(time.monotonic() - start, 1.8)
        self.assertEqual(outcome.operation_status, OperationStatus.ERROR, outcome)
        self.assertIn("output pipes remained open after process exit", outcome.limitations)
        if outcome.termination_scope == "DIRECT_PROCESS":
            deadline = time.monotonic() + 3
            while not finished.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(finished.exists())
        else:
            self.assertEqual(outcome.termination_scope, "PROCESS_GROUP")
            self.assertFalse(finished.exists())


if __name__ == "__main__":
    unittest.main()
