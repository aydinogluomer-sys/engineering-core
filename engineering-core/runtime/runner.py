"""Execute a tokenized local command after explicit host authorization.

The caller owns sandboxing and command policy. The runner has no authority
source of its own and accepts executable digests from the trusted caller.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time
from typing import Callable, Mapping

from runtime.capabilities import _local_windows_anchor
from runtime.contract import OperationStatus, RequestError, VerificationStatus, make_request


MAX_OUTPUT_BYTES = 1024 * 1024
MAX_EXECUTABLE_BYTES = 128 * 1024 * 1024
MAX_TIMEOUT_SECONDS = 300
MAX_SUMMARY_LINES = 40
MAX_LINE_BYTES = 240

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk-(?:ant-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"(?i)\bBearer[ \t]+[^\s,;]+"),
    re.compile(r"(?i)\b(?:Proxy-)?Authorization:[ \t]*Basic[ \t]+[A-Z0-9+/=]+"),
    re.compile(r"(?i)[?&](?:access_token|auth_token|token|api[_-]?key|password|client_secret|"
               r"signature|x-amz-signature|x-goog-signature)=[^&#\s]+"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@"),
    re.compile(r"-----BEGIN [^\r\n-]*PRIVATE KEY-----.*?(?:-----END [^\r\n-]*PRIVATE KEY-----|\Z)", re.S),
)
_SECRET_NAME = re.compile(r"(?i)(?:token|secret|password|passwd|credential|api.?key|private.?key)")
_DIAGNOSTIC = re.compile(r"(?i)\b(?:fail(?:ed|ure)?|error|denied|traceback|assert(?:ion)?|warning|critical)\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_WINDOWS_DEVICE = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)")


@dataclass(frozen=True)
class Invocation:
    """Sensitive in-process record for the host authority callback only."""

    project_root: Path
    cwd: Path
    argv: tuple[str, ...]
    executable_sha256: str
    environment_sha256: str
    timeout_seconds: float

    @property
    def fingerprint(self) -> str:
        fields = (str(self.project_root), str(self.cwd), self.argv, self.executable_sha256,
                  self.environment_sha256, self.timeout_seconds)
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class RunResult:
    operation_status: OperationStatus
    verification_status: VerificationStatus
    process_exit_code: int | None
    duration_ms: int
    termination_scope: str
    summary: tuple[str, ...] = ()
    omitted_lines: int = 0
    truncated: bool = False
    redacted_output: bytes = b""
    output_sha256: str | None = None
    limitations: tuple[str, ...] = ()


def _local_path(path: Path) -> tuple[Path, os.stat_result]:
    if not path.is_absolute() or ".." in path.parts or len(path.parts) > 64:
        raise ValueError("unsupported path")
    if os.name == "nt":
        if (not re.fullmatch(r"[A-Za-z]:", path.drive)
                or any(":" in part or part.rstrip(" .") != part or _WINDOWS_DEVICE.match(part)
                       for part in path.parts[1:])
                or not _local_windows_anchor(path.anchor)):
            raise ValueError("unsupported Windows path")
    current = Path(path.anchor)
    for index in range(len(path.parts)):
        if index:
            current /= path.parts[index]
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("path has a link or reparse point")
    canonical = current.resolve(strict=True)
    canonical_info = canonical.lstat()
    if not os.path.samestat(info, canonical_info):
        raise ValueError("canonical path identity changed")
    return canonical, canonical_info


def _tool_hash(tool: Path, info: os.stat_result) -> str:
    if (not stat.S_ISREG(info.st_mode) or not os.access(tool, os.X_OK)
            or (os.name == "nt" and tool.suffix.lower() != ".exe")
            or info.st_size > MAX_EXECUTABLE_BYTES):
        raise ValueError("unsupported executable")
    digest = hashlib.sha256()
    with tool.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if (not os.path.samestat(before, info)
                or (before.st_size, before.st_mtime_ns) != (info.st_size, info.st_mtime_ns)):
            raise ValueError("executable identity changed")
        remaining = MAX_EXECUTABLE_BYTES
        while chunk := stream.read(65536):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("executable exceeds size limit")
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ):
            raise ValueError("executable identity changed")
    return digest.hexdigest()


def _environment() -> dict[str, str]:
    # The supplied executable is absolute. Preserve only Windows loader basics.
    if os.name != "nt":
        return {}
    import ctypes
    from ctypes import wintypes

    get_root = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemWindowsDirectoryW
    get_root.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    get_root.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(4096)
    length = get_root(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError("system Windows directory is unavailable")
    return {"SystemRoot": buffer.value, "WINDIR": buffer.value}


def _start(tool: Path, invocation: Invocation, environment: Mapping[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        invocation.argv, executable=str(tool), cwd=invocation.cwd, env=environment,
        shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, close_fds=True, start_new_session=os.name != "nt",
    )


def _pipe_reader() -> Callable[[int, int], bytes | None]:
    if os.name != "nt":
        def read_posix(fd: int, size: int) -> bytes | None:
            try:
                return os.read(fd, size)
            except BlockingIOError:
                return None

        return read_posix

    # Python 3.10/3.11 cannot set Windows anonymous pipes nonblocking.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
                     wintypes.LPDWORD, wintypes.LPDWORD)
    peek.restype = wintypes.BOOL

    def read_windows(fd: int, size: int) -> bytes | None:
        available = wintypes.DWORD()
        if not peek(msvcrt.get_osfhandle(fd), None, 0, None, ctypes.byref(available), None):
            code = ctypes.get_last_error()
            if code in (109, 232):  # ERROR_BROKEN_PIPE / ERROR_NO_DATA
                return b""
            raise OSError("unable to inspect process output pipe")
        return os.read(fd, min(size, available.value)) if available.value else None

    return read_windows


def _group_termination_available() -> bool:
    return os.name != "nt" and all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT"))


def _exited(process: subprocess.Popen, group_scope: bool) -> bool:
    if not group_scope:
        return process.poll() is not None
    # Retain the unreaped leader until group cleanup so its ID cannot be reused.
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _terminate(process: subprocess.Popen, group_scope: bool) -> bool:
    """Stop the process and report whether group cleanup was available."""
    if group_scope:
        _exited(process, group_scope)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except PermissionError:
            # The kernel can deny the group signal even after the leader exits.
            # Fall back to the child without claiming descendant cleanup.
            pass
        else:
            return True
    try:
        if process.poll() is None:
            process.kill()
    except ProcessLookupError:
        pass
    return False


def _capture(
    process: subprocess.Popen, timeout: float, cancelled: Callable[[], bool], group_scope: bool,
) -> tuple[tuple[bytearray, bytearray], str]:
    deadline = time.monotonic() + timeout
    streams = {process.stdout.fileno(): 0, process.stderr.fileno(): 1}
    output = (bytearray(), bytearray())
    total = 0
    read = _pipe_reader()
    if os.name != "nt":
        for fd in streams:
            os.set_blocking(fd, False)
    exit_seen = None
    while True:
        exited = _exited(process, group_scope)
        if not streams and exited:
            break
        now = time.monotonic()
        if cancelled():
            return output, "cancelled"
        if now >= deadline:
            return output, "timeout"
        if exited:
            exit_seen = now if exit_seen is None else exit_seen
            if now - exit_seen > 0.25:
                return output, "output pipes remained open after process exit"
        progressed = False
        for fd, index in tuple(streams.items()):
            chunk = read(fd, min(65536, MAX_OUTPUT_BYTES - total + 1))
            if chunk is None:
                continue
            progressed = True
            if not chunk:
                del streams[fd]
                continue
            total += len(chunk)
            if total > MAX_OUTPUT_BYTES:
                return output, "combined output limit exceeded"
            output[index].extend(chunk)
        if not progressed:
            time.sleep(min(0.01, deadline - now))
    return output, ""


def _display_text(value: str) -> str:
    return _CONTROL.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))


def _redact(data: bytearray, secrets: tuple[str, ...]) -> str:
    value = _display_text(data.decode("utf-8", errors="replace"))
    for secret in secrets:
        value = value.replace(secret, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def _summarize(text: str) -> tuple[tuple[str, ...], int, bool]:
    lines = text.splitlines()
    counts = Counter(lines)
    unique = list(counts)
    interesting = [index for index, line in enumerate(unique) if _DIAGNOSTIC.search(line)]
    remaining = list(reversed(range(len(unique))))
    chosen = list(dict.fromkeys(reversed(interesting)))[:MAX_SUMMARY_LINES]
    selected_set = set(chosen)
    chosen.extend([index for index in remaining if index not in selected_set][:MAX_SUMMARY_LINES - len(chosen)])
    result = []
    clipped_line = False
    for index in sorted(chosen):
        line = unique[index]
        prefix = f"[{counts[line]}×] " if counts[line] > 1 else ""
        raw = line.encode("utf-8")
        clipped_line |= len(raw) > MAX_LINE_BYTES
        result.append(prefix + raw[:MAX_LINE_BYTES].decode("utf-8", errors="ignore")
                      + ("…" if len(raw) > MAX_LINE_BYTES else ""))
    omitted = len(lines) - len(result)
    return tuple(result), omitted, bool(omitted or clipped_line)


def run(
    project_root: Path, cwd: Path, argv: tuple[str, ...], *,
    trusted_tools: Mapping[Path, str], authorize: Callable[[Invocation], bool],
    timeout: float = 30, require_tree_termination: bool = False,
    cancelled: Callable[[], bool] = lambda: False, secrets: tuple[str, ...] = (),
) -> RunResult:
    """Run an approved command. A successful exit supplies observations, not verification."""
    started = time.monotonic()
    group_scope = _group_termination_available()
    boundary = (
        "The host owns sandboxing. Descendant termination is limited to the reported scope.",
        "Path and tool identity are rechecked before launch; changes after that check may race execution.",
    )

    def result(status: OperationStatus, code: int | None = None, limitation: str = "",
               output: bytes | None = None, *, incomplete: bool = False) -> RunResult:
        summary, omitted, trimmed = _summarize(output.decode("utf-8")) if output is not None else ((), 0, False)
        verdict = VerificationStatus.BLOCKED if status == OperationStatus.DENIED else VerificationStatus.UNVERIFIED
        scope = "PROCESS_GROUP" if group_scope else "DIRECT_PROCESS"
        return RunResult(status, verdict, code, int((time.monotonic() - started) * 1000), scope,
                         summary, omitted, trimmed or incomplete,
                         output or b"", hashlib.sha256(output).hexdigest() if output is not None else None,
                         boundary + ((limitation,) if limitation else ()))

    if require_tree_termination:
        return result(OperationStatus.DENIED, limitation="complete descendant termination is unavailable")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        return result(OperationStatus.DENIED, limitation="timeout is outside the supported range")
    try:
        request = make_request("run", {"project_root": str(project_root), "cwd": str(cwd), "argv": list(argv)})
        root, root_info = _local_path(Path(request.arguments["project_root"]))
        work, work_info = _local_path(Path(request.arguments["cwd"]))
        tool, tool_info = _local_path(Path(request.arguments["argv"][0]))
        if (not stat.S_ISDIR(root_info.st_mode) or not stat.S_ISDIR(work_info.st_mode)
                or not work.is_relative_to(root) or tool.is_relative_to(root)
                or tool not in trusted_tools):
            raise ValueError("invocation outside trusted scope")
        executable_hash = _tool_hash(tool, tool_info)
        if executable_hash != trusted_tools[tool]:
            raise ValueError("executable digest mismatch")
    except (OSError, RequestError, TypeError, ValueError):
        return result(OperationStatus.DENIED, limitation="invocation could not establish trusted paths and executable")

    try:
        environment = _environment()
    except OSError:
        return result(OperationStatus.DENIED, limitation="trusted process environment was unavailable")
    environment_hash = hashlib.sha256(json.dumps(environment, sort_keys=True).encode("ascii")).hexdigest()
    invocation = Invocation(root, work, (str(tool), *request.arguments["argv"][1:]),
                            executable_hash, environment_hash, float(timeout))
    try:
        _, current_root = _local_path(root)
        _, current_work = _local_path(work)
        _, current_tool = _local_path(tool)
        if (not os.path.samestat(root_info, current_root) or not os.path.samestat(work_info, current_work)
                or _tool_hash(tool, current_tool) != executable_hash):
            return result(OperationStatus.DENIED, limitation="authorized execution target changed")
        if authorize(invocation) is not True or cancelled():
            return result(OperationStatus.DENIED, limitation="host authority did not permit execution")
        _, checked_root = _local_path(root)
        _, checked_work = _local_path(work)
        _, checked_tool = _local_path(tool)
        if (not os.path.samestat(current_root, checked_root)
                or not os.path.samestat(current_work, checked_work)
                or not os.path.samestat(current_tool, checked_tool)
                or (current_tool.st_size, current_tool.st_mtime_ns, current_tool.st_ctime_ns)
                != (checked_tool.st_size, checked_tool.st_mtime_ns, checked_tool.st_ctime_ns)):
            return result(OperationStatus.DENIED, limitation="authorized execution target changed")
    except Exception:
        return result(OperationStatus.DENIED, limitation="host authority or target revalidation was unavailable")

    try:
        process = _start(tool, invocation, environment)
    except OSError:
        return result(OperationStatus.ERROR, limitation="authorized executable could not be started")

    issue = ""
    try:
        buffers, issue = _capture(process, float(timeout), cancelled, group_scope)
    except Exception:
        issue = "process output could not be collected"
    finally:
        try:
            group_scope = _terminate(process, group_scope)
            process.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            issue = "process termination could not be confirmed"
        process.stdout.close()
        process.stderr.close()

    code = process.returncode
    if issue:
        # Partial buffers can end inside credentials. Do not expose or hash them.
        status = OperationStatus.TIMEOUT if issue == "timeout" else OperationStatus.ERROR
        return result(status, code, issue, incomplete=True)
    known = {value for name, value in os.environ.items() if len(value) >= 4 and _SECRET_NAME.search(name)}
    known.update(value for value in secrets if value)
    ordered = tuple(sorted(filter(None, map(_display_text, known)), key=lambda value: (-len(value), value)))
    stdout, stderr = (_redact(buffer, ordered) for buffer in buffers)
    safe_output = (f"[stdout]\n{stdout}\n[stderr]\n{stderr}").encode("utf-8")
    if len(safe_output) > MAX_OUTPUT_BYTES:
        return result(OperationStatus.ERROR, code, "sanitized output limit exceeded", incomplete=True)
    return result(OperationStatus.OK, code, output=safe_output)
