"""Direct entry point for the installed optional engineering-core runtime."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Callable

if __package__ in (None, ""):
    # Isolated Python omits the script directory from sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runtime.contract import (
    MAX_DOCUMENT_BYTES, OPERATIONS, OperationStatus, Request, RequestError,
    Response, VerificationStatus, make_request, parse_request,
)
from runtime.capabilities import capabilities


STATE_OPERATIONS = ("state init", "state show", "state update", "checkpoint", "handoff export")


def _state_base() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "engineering-core"


def _handle_state(request: Request) -> Response:
    try:
        from runtime.state import StateError, StateStore
    except ImportError:
        return Response(request.operation, OperationStatus.UNAVAILABLE, limitations=("SQLite state is unavailable",))
    arguments = request.arguments
    try:
        root = Path(arguments["project_root"])
        base = Path(arguments["state_root"]) if "state_root" in arguments else _state_base()
        store = StateStore(base, root)
        if request.operation == "state init":
            snapshot = store.initialize(arguments.get("payload", {}))
        elif request.operation == "state show":
            snapshot = store.show()
        elif request.operation == "state update":
            snapshot = store.update(arguments["expected_revision"], arguments["payload"])
        elif request.operation == "handoff export":
            response = Response(request.operation, OperationStatus.OK, data={"handoff": json.loads(store.export())},
                                limitations=("handoff state requires reconciliation before use as evidence",))
            try:
                response.to_bytes()
            except ValueError:
                return Response(request.operation, OperationStatus.UNAVAILABLE,
                                limitations=("stored handoff exceeds the CLI response limit",))
            return response
        else:
            snapshot = store.checkpoint(arguments["expected_revision"], label=arguments["label"])
    except StateError as exc:
        blocked = exc.code in {"OWNERSHIP", "STALE_OWNER", "UNSAFE_PATH", "FOREIGN"}
        status = OperationStatus.ERROR
        if blocked:
            status = OperationStatus.DENIED
        elif exc.code in {"MISSING", "VERSION", "BUSY", "CONFLICT", "LIMIT"}:
            status = OperationStatus.UNAVAILABLE
        return Response(
            request.operation, status,
            VerificationStatus.BLOCKED if blocked else VerificationStatus.UNVERIFIED,
            data={"state_error": exc.code}, limitations=(str(exc),), invalid_request=exc.code == "INVALID",
        )
    data = {"project_id": snapshot.project_id, "revision": snapshot.revision, "updated_at": snapshot.updated_at}
    if request.operation == "state show":
        response = Response(request.operation, OperationStatus.OK, data=data | {"state": snapshot.payload})
        try:
            response.to_bytes()
        except ValueError:
            return Response(request.operation, OperationStatus.UNAVAILABLE, data=data,
                            limitations=("stored state exceeds the CLI response limit",))
        return response
    return Response(request.operation, OperationStatus.OK, data=data)


def _run_without_host(request: Request) -> Response:
    return Response(request.operation, OperationStatus.DENIED, VerificationStatus.BLOCKED,
                    limitations=("execution requires a trusted host integration",))


def _gate_without_host(request: Request) -> Response:
    return Response(request.operation, OperationStatus.DENIED, VerificationStatus.BLOCKED,
                    limitations=("verification requires trusted host policy and proof adapters",))


HANDLERS: dict[str, Callable[[Request], Response]] = {
    "capabilities": capabilities,
    "run": _run_without_host,
    **dict.fromkeys(("gate", "verify"), _gate_without_host),
    **dict.fromkeys(STATE_OPERATIONS, _handle_state),
}


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise RequestError("invalid command arguments")


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise RequestError("duplicate command argument")
        setattr(namespace, self.dest, values)


def _parser() -> Parser:
    parser = Parser(
        prog="engineering-core",
        description="Optional engineering-core runtime. Run --request for UTF-8 JSON on stdin.",
    )
    parser.add_argument("--request", action="store_true", help="read a single versioned JSON request from stdin")
    commands = parser.add_subparsers(dest="command", required=True)
    parents = {}
    for operation in OPERATIONS:
        command, _, subcommand = operation.partition(" ")
        if subcommand:
            if command not in parents:
                parents[command] = commands.add_parser(command).add_subparsers(dest="subcommand", required=True)
            entry = parents[command].add_parser(subcommand)
        else:
            entry = commands.add_parser(command)
        entry.set_defaults(operation=operation)
        entry.add_argument("--project-root", action=Once, required=operation == "run" or operation in STATE_OPERATIONS)
        if operation in STATE_OPERATIONS:
            entry.add_argument("--state-root", action=Once)
        if operation == "state update":
            entry.epilog = "Use --request to submit the revision and payload as JSON on stdin."
        if operation == "checkpoint":
            entry.add_argument("--expected-revision", action=Once, type=int, required=True)
            entry.add_argument("--label", action=Once, required=True)
        if operation == "run":
            entry.add_argument("--cwd", action=Once, required=True)
            entry.add_argument("argv", nargs=argparse.REMAINDER, help="command arguments following --")
    return parser


def _read_request(argv: list[str]) -> Request:
    if argv == ["--request"]:
        return parse_request(sys.stdin.buffer.read(MAX_DOCUMENT_BYTES + 1))
    options = vars(_parser().parse_args(argv))
    if options.pop("request"):
        raise RequestError("--request must be used alone")
    operation = options.pop("operation")
    options.pop("command")
    options.pop("subcommand", None)
    if operation == "run":
        if options["argv"][:1] != ["--"]:
            raise RequestError("run requires an argv separator")
        options["argv"] = options["argv"][1:]
    return make_request(operation, {name: value for name, value in options.items() if value is not None})


def _dispatch(request: Request) -> Response:
    handler = HANDLERS.get(request.operation)
    if handler is None:
        return Response(
            request.operation, OperationStatus.UNAVAILABLE,
            limitations=("operation is not available in this runtime",),
        )
    return handler(request)


def main(argv: list[str] | None = None) -> int:
    operation = "request"
    try:
        request = _read_request(sys.argv[1:] if argv is None else argv)
        operation = request.operation
        response = _dispatch(request)
        output = response.to_bytes()
    except RequestError as exc:
        response = Response(operation, OperationStatus.ERROR, limitations=(str(exc),), invalid_request=True)
        output = response.to_bytes()
    except Exception:
        response = Response(operation, OperationStatus.ERROR, limitations=("internal runtime error",))
        output = response.to_bytes()
    sys.stdout.buffer.write(output)
    return response.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
