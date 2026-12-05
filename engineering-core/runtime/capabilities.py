"""Read-only discovery for the optional runtime's current invocation."""

from __future__ import annotations

from enum import Enum
import os
from pathlib import Path
import stat
import sys

from runtime.contract import OperationStatus, Request, Response


class CapabilityStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"
    DENIED = "DENIED"


MAX_PATH_ENTRIES = 64
MAX_PATH_COMPONENTS = 32


def _local_windows_anchor(anchor: str) -> bool:
    from ctypes import windll

    # Reject network mappings before a metadata operation touches the drive.
    return windll.kernel32.GetDriveTypeW(anchor) in {2, 3, 5, 6}


def _inspection(path: Path) -> tuple[CapabilityStatus, os.stat_result | None]:
    """Inspect local path components without resolving links or reparse points."""
    if (not path.is_absolute() or ".." in path.parts
            or len(path.parts) > MAX_PATH_COMPONENTS):
        return CapabilityStatus.UNKNOWN, None
    if os.name == "nt" and (
        len(path.drive) != 2 or path.drive[1] != ":"
        or any(":" in part for part in path.parts[1:])
    ):
        return CapabilityStatus.UNKNOWN, None

    component = Path(path.anchor)
    try:
        if os.name == "nt" and not _local_windows_anchor(path.anchor):
            return CapabilityStatus.UNKNOWN, None
        info = component.lstat()
        for part in path.parts[1:]:
            component = component / part
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return CapabilityStatus.UNKNOWN, None
    except (FileNotFoundError, NotADirectoryError):
        return CapabilityStatus.UNAVAILABLE, None
    except PermissionError:
        return CapabilityStatus.DENIED, None
    except (OSError, ValueError):
        return CapabilityStatus.UNKNOWN, None
    return CapabilityStatus.AVAILABLE, info


def _project(path: Path | None) -> CapabilityStatus:
    if path is None:
        return CapabilityStatus.UNKNOWN
    status, info = _inspection(path)
    if info is None:
        return status
    if not stat.S_ISDIR(info.st_mode):
        return CapabilityStatus.UNAVAILABLE
    return (CapabilityStatus.AVAILABLE if os.access(path, os.R_OK | os.X_OK)
            else CapabilityStatus.DENIED)


def _git(path_value: str, project: Path | None) -> dict[str, object]:
    entries = path_value.split(os.pathsep, MAX_PATH_ENTRIES) if path_value else []
    incomplete = len(entries) > MAX_PATH_ENTRIES
    try:
        cwd = Path.cwd()
    except OSError:
        return {"status": CapabilityStatus.UNKNOWN, "source": "PATH_METADATA", "candidate_count": 0}
    candidates = set()
    denied = False
    executable = "git.exe" if os.name == "nt" else "git"
    for entry in entries[:MAX_PATH_ENTRIES]:
        directory = Path(entry)
        if (not directory.is_absolute() or directory.is_relative_to(cwd)
                or (project is not None and directory.is_relative_to(project))):
            incomplete = True
            continue
        status, info = _inspection(directory / executable)
        if info is None:
            incomplete |= status == CapabilityStatus.UNKNOWN
            denied |= status == CapabilityStatus.DENIED
            continue
        if stat.S_ISREG(info.st_mode) and os.access(directory / executable, os.X_OK):
            candidates.add(directory)

    # Metadata can identify advisory candidates. Execution trust is host-owned.
    if candidates or incomplete:
        status = CapabilityStatus.UNKNOWN
    elif denied:
        status = CapabilityStatus.DENIED
    else:
        status = CapabilityStatus.UNAVAILABLE
    return {"status": status, "source": "PATH_METADATA", "candidate_count": len(candidates)}


def _sqlite() -> dict[str, object]:
    try:
        import sqlite3
    except (ImportError, OSError):
        return {"status": CapabilityStatus.UNAVAILABLE}
    try:
        connection = sqlite3.connect(":memory:")
        try:
            version, = connection.execute("SELECT sqlite_version()").fetchone()
        finally:
            connection.close()
    except PermissionError:
        return {"status": CapabilityStatus.DENIED}
    except sqlite3.Error:
        return {"status": CapabilityStatus.UNAVAILABLE}
    return {"status": CapabilityStatus.AVAILABLE, "version": version, "source": "IN_MEMORY_QUERY"}


def capabilities(request: Request) -> Response:
    root = request.arguments.get("project_root")
    project = Path(root) if root is not None else None
    python_status = (CapabilityStatus.AVAILABLE if sys.version_info >= (3, 10)
                     else CapabilityStatus.UNAVAILABLE)
    return Response(
        request.operation,
        OperationStatus.OK,
        data={
            "platform": {"system": sys.platform, "os_family": os.name},
            "python": {
                "status": python_status, "version": ".".join(map(str, sys.version_info[:3])),
                "source": "CURRENT_INTERPRETER",
            },
            "sqlite": _sqlite(),
            "project_root": {"status": _project(project), "source": "FILESYSTEM_METADATA"},
            "git": _git(os.environ.get("PATH", ""), project),
            "host_tools": dict.fromkeys(
                ("execution", "browser", "mcp", "ci", "specialist"), CapabilityStatus.UNKNOWN,
            ),
        },
        limitations=(
            "Git PATH metadata is advisory and has no execution authority.",
            "SQLite discovery tests an in-memory connection.",
            "Host tool permissions require host confirmation.",
        ),
    )
