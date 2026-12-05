from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNTIME.parent))

from runtime.contract import (
    MAX_ARGUMENT_BYTES, MAX_DOCUMENT_BYTES, OperationStatus, RequestError, Response,
    VerificationStatus, make_request, parse_request,
)


class ContractTests(unittest.TestCase):
    def test_run_request_preserves_tokens_and_empty_non_executable_argument(self):
        root = str(RUNTIME.parent)
        args = ["test-tool", "--name", "ışık & örnek", ""]
        request = parse_request(json.dumps({
            "schema_version": 1, "operation": "run",
            "arguments": {"project_root": root, "cwd": root, "argv": args},
        }, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(request.operation, "run")
        self.assertEqual(request.arguments["argv"], tuple(args))
        with self.assertRaises(TypeError):
            request.arguments["argv"] = ()

    def test_rejects_invalid_documents(self):
        invalid = (
            b"\xff",
            b"[" * 1200 + b"]" * 1200,
            b" " * (MAX_DOCUMENT_BYTES + 1),
            b'{"schema_version":1,"operation":"gate"}',
            b'{"schema_version":true,"operation":"gate","arguments":{}}',
            b'{"schema_version":2,"operation":"gate","arguments":{}}',
            b'{"schema_version":1,"operation":"unknown","arguments":{}}',
            b'{"schema_version":1,"operation":"gate","arguments":{"extra":1}}',
            b'{"schema_version":1,"operation":"gate","operation":"run","arguments":{}}',
            b'{"schema_version":1,"operation":"gate","arguments":{"extra":{"x":1,"x":2}}}',
            b'{"schema_version":1,"operation":"gate","arguments":{"extra":NaN}}',
            b'{"schema_version":1,"operation":"gate","arguments":{"extra":1e9999}}',
        )
        for raw in invalid:
            with self.subTest(raw=raw[:100]), self.assertRaises(RequestError):
                parse_request(raw)

    def test_rejects_bad_paths_and_argv(self):
        root = str(RUNTIME.parent)
        invalid = (
            {"cwd": "relative"},
            {"project_root": None},
            {"argv": [""]},
            {"argv": ["tool", 3]},
            {"argv": ["tool", "\0"]},
            {"argv": ["tool", "\udcff"]},
            {"argv": ["tool", "a" * (MAX_ARGUMENT_BYTES + 1)]},
            {"argv": ["tool", *(["x" * MAX_ARGUMENT_BYTES] * 7)]},
            {"argv": ["tool"] * 129},
        )
        for update in invalid:
            with self.subTest(fields=tuple(update)), self.assertRaises(RequestError):
                make_request("run", {"project_root": root, "cwd": root, "argv": ["tool"]} | update)

    def test_gate_status_and_process_exit_code_are_distinct(self):
        cases = (
            (OperationStatus.OK, VerificationStatus.VERIFIED, 0),
            (OperationStatus.OK, VerificationStatus.UNVERIFIED, 5),
            (OperationStatus.OK, VerificationStatus.FAILED, 4),
            (OperationStatus.OK, VerificationStatus.BLOCKED, 3),
            (OperationStatus.UNAVAILABLE, VerificationStatus.UNVERIFIED, 5),
            (OperationStatus.TIMEOUT, VerificationStatus.UNVERIFIED, 5),
            (OperationStatus.DENIED, VerificationStatus.FAILED, 3),
            (OperationStatus.ERROR, VerificationStatus.UNVERIFIED, 6),
        )
        for status, verdict, code in cases:
            with self.subTest(status=status, verdict=verdict):
                child_code = 0 if verdict == VerificationStatus.VERIFIED else 17
                result = Response("gate", status, verdict, process_exit_code=child_code)
                self.assertEqual(result.exit_code, code)
                self.assertEqual(json.loads(result.to_bytes())["process_exit_code"], child_code)

    def test_verified_rejects_unsuccessful_observations(self):
        with self.assertRaisesRegex(ValueError, "verified"):
            Response("gate", OperationStatus.ERROR, VerificationStatus.VERIFIED)
        with self.assertRaisesRegex(ValueError, "verified"):
            Response("gate", OperationStatus.OK, VerificationStatus.VERIFIED, process_exit_code=1)


class CliTests(unittest.TestCase):
    def test_installed_launcher_from_another_directory(self):
        windows = sys.platform == "win32"
        shell = shutil.which("pwsh" if windows else "sh")
        if shell is None:
            self.skipTest("launcher shell is unavailable")
        launcher = "engineering-core.ps1" if windows else "engineering-core"
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary)
            package = cwd / "installed package \u00f6rnek"
            shutil.copytree(RUNTIME, package / "runtime", ignore=shutil.ignore_patterns("__pycache__", "tests"))
            shutil.copytree(RUNTIME.parent / "bin", package / "bin")
            command = [shell, *(["-NoProfile", "-File"] if windows else []), str(package / "bin" / launcher)]
            environment = {**os.environ, "ENGINEERING_CORE_PYTHON": sys.executable}
            completed = subprocess.run([*command, "capabilities"], cwd=cwd, env=environment,
                                       capture_output=True, timeout=20, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["operation_status"], "OK")
            blocked = subprocess.run([*command, "gate"], cwd=cwd, env=environment,
                                     capture_output=True, timeout=20, check=False)
            self.assertEqual(blocked.returncode, 3, blocked.stderr)
            self.assertEqual(json.loads(blocked.stdout)["verification_status"], "BLOCKED")

    def invoke(self, *args, data=None, entry=None, cwd=None):
        return subprocess.run(
            [sys.executable, "-I", str(entry or RUNTIME / "cli.py"), *args],
            input=data, capture_output=True, cwd=cwd, timeout=10, check=False,
        )

    def test_gate_without_host_returns_one_blocked_json_envelope(self):
        result = self.invoke("gate")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        document = json.loads(result.stdout)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["operation_status"], "DENIED")
        self.assertEqual(document["verification_status"], "BLOCKED")
        self.assertIsNone(document["process_exit_code"])

    def test_isolated_entrypoint_only_needs_the_installed_package(self):
        with tempfile.TemporaryDirectory(prefix="ec isolated ") as raw:
            work = Path(raw)
            installed = work / "installed" / "runtime"
            shutil.copytree(RUNTIME, installed, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            result = self.invoke(
                "--request", entry=installed / "cli.py", cwd=work,
                data=b'{"schema_version":1,"operation":"handoff import","arguments":{}}',
            )
        self.assertEqual(result.returncode, 5, result.stderr)
        self.assertEqual(json.loads(result.stdout)["operation"], "handoff import")

    def test_state_cli_has_read_only_discovery_and_compare_and_swap(self):
        with tempfile.TemporaryDirectory(prefix="ec-state-") as raw:
            work = Path(raw).resolve()
            project = work / "project"
            project.mkdir()
            state = work / "local-state"
            options = ("--project-root", str(project), "--state-root", str(state))
            missing = self.invoke("state", "show", *options)
            self.assertEqual(missing.returncode, 5, missing.stderr)
            self.assertFalse(state.exists())
            created = self.invoke("state", "init", *options)
            self.assertEqual(created.returncode, 0, created.stdout)
            revision = json.loads(created.stdout)["data"]["revision"]
            request = {"schema_version": 1, "operation": "state update", "arguments": {
                "project_root": str(project), "state_root": str(state), "expected_revision": revision,
                "payload": {"objective": "verify implementation"},
            }}
            data = json.dumps(request).encode("utf-8")
            updated = self.invoke("--request", data=data)
            self.assertEqual(updated.returncode, 0, updated.stdout)
            stale = self.invoke("--request", data=data)
            self.assertEqual(stale.returncode, 5, stale.stdout)
            self.assertEqual(json.loads(stale.stdout)["data"]["state_error"], "CONFLICT")
            shown = self.invoke("state", "show", *options)
            self.assertEqual(shown.returncode, 0, shown.stdout)
            self.assertEqual(json.loads(shown.stdout)["data"]["state"], {"objective": "verify implementation"})
            exported = self.invoke("handoff", "export", *options)
            self.assertEqual(exported.returncode, 0, exported.stdout)
            document = json.loads(exported.stdout)
            self.assertEqual(document["verification_status"], "UNVERIFIED")
            self.assertEqual(document["data"]["handoff"]["payload"], {"objective": "verify implementation"})

    def test_run_requires_separator_and_never_echoes_request_input(self):
        root = str(RUNTIME.parent)
        options = ["run", "--project-root", root, "--cwd", root]
        malformed = (self.invoke(*options, "private-token"),
                     self.invoke(*options, "--cwd", root, "--", "private-token"),
                     self.invoke("gate", "--unexpected", "private-token"),
                     self.invoke("--request", data=b'{"private-token"'))
        for result in malformed:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertNotIn(b"private-token", result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["operation_status"], "ERROR")
        blocked = self.invoke(*options, "--", "private-token", "--name", "örnek")
        self.assertEqual(blocked.returncode, 3, blocked.stderr)
        self.assertEqual(json.loads(blocked.stdout)["verification_status"], "BLOCKED")
        self.assertNotIn(b"private-token", blocked.stdout + blocked.stderr)


if __name__ == "__main__":
    unittest.main()
