import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.capabilities import CapabilityStatus, capabilities
from runtime.contract import OperationStatus, VerificationStatus, make_request


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.project = self.root / "project-with-private-name"
        self.project.mkdir()
        self.executable = "git.exe" if os.name == "nt" else "git"

    def make_candidate(self, directory):
        directory.mkdir()
        candidate = directory / self.executable
        candidate.write_text("metadata test fixture", encoding="utf-8")
        candidate.chmod(0o700)

    def probe(self, path, project=None):
        args = {} if project is None else {"project_root": str(project)}
        with mock.patch.dict(os.environ, {"PATH": path}):
            with mock.patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
                return capabilities(make_request("capabilities", args))

    def test_reports_observed_local_capabilities_and_unknown_host_authority(self):
        result = self.probe("", self.project)
        self.assertEqual(result.operation_status, OperationStatus.OK)
        self.assertEqual(result.verification_status, VerificationStatus.UNVERIFIED)
        self.assertEqual(result.data["python"]["status"], CapabilityStatus.AVAILABLE)
        self.assertEqual(result.data["sqlite"]["status"], CapabilityStatus.AVAILABLE)
        self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.AVAILABLE)
        self.assertEqual(set(result.data["host_tools"].values()), {CapabilityStatus.UNKNOWN})
        self.assertNotIn(self.project.name, result.to_bytes().decode("ascii"))

    def test_git_match_is_advisory_and_repeated_entries_are_deduplicated(self):
        directory = self.root / "git-candidate"
        self.make_candidate(directory)
        path = os.pathsep.join([str(directory), str(directory)])
        result = json.loads(self.probe(path, self.project).to_bytes())
        self.assertEqual(result["data"]["git"], {
            "status": "UNKNOWN", "source": "PATH_METADATA", "candidate_count": 1,
        })
        self.assertNotIn(directory.name, json.dumps(result))

    def test_relative_and_project_paths_have_no_advisory_candidate(self):
        directory = self.project / "fixture"
        self.make_candidate(directory)
        path = os.pathsep.join(["relative", "", str(directory)])
        result = self.probe(path, self.project).data["git"]
        self.assertEqual(result["status"], CapabilityStatus.UNKNOWN)
        self.assertEqual(result["candidate_count"], 0)

    def test_missing_project_and_git_are_unavailable(self):
        result = self.probe(str(self.root / "missing-bin"), self.root / "missing-project")
        self.assertEqual(result.data["git"]["status"], CapabilityStatus.UNAVAILABLE)
        self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.UNAVAILABLE)

    def test_no_project_reports_unknown(self):
        result = self.probe("")
        self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.UNKNOWN)

    def test_host_denial_and_absent_sqlite_are_distinct(self):
        with (mock.patch.object(Path, "lstat", side_effect=PermissionError),
              mock.patch.dict(sys.modules, {"sqlite3": None})):
            result = self.probe(str(self.root / "bin"), self.project)
        self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.DENIED)
        self.assertEqual(result.data["git"]["status"], CapabilityStatus.DENIED)
        self.assertEqual(result.data["sqlite"]["status"], CapabilityStatus.UNAVAILABLE)

    def test_unsupported_current_interpreter_is_unavailable(self):
        with mock.patch.object(sys, "version_info", (3, 9, 9)):
            result = self.probe("")
        self.assertEqual(result.data["python"]["status"], CapabilityStatus.UNAVAILABLE)

    @unittest.skipUnless(os.name == "nt", "Windows UNC and device paths")
    def test_windows_unc_and_device_paths_are_not_accessed(self):
        for path in (r"\\server\share\project", r"\\.\C:\project", r"\\?\C:\project"):
            with self.subTest(path=path), mock.patch.object(
                Path, "lstat", side_effect=AssertionError("non-local metadata read")
            ):
                result = self.probe("", Path(path))
            self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.UNKNOWN)

    @unittest.skipUnless(os.name == "nt", "Windows drive mapping")
    def test_non_local_windows_mapping_is_not_statted(self):
        with (mock.patch("runtime.capabilities._local_windows_anchor", return_value=False),
              mock.patch.object(Path, "lstat", side_effect=AssertionError("non-local metadata read"))):
            result = self.probe("", self.project)
        self.assertEqual(result.data["project_root"]["status"], CapabilityStatus.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
