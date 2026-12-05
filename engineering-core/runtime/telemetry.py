"""Opt-in local counters kept outside verification and state revision decisions."""

from dataclasses import dataclass
import sqlite3

from runtime.contract import OPERATIONS, OperationStatus
from runtime.state import StateError, StateStore


RETENTION_ROWS = 256
MODES = frozenset({"FAST_EXIT", "STANDARD", "TEAM"})


@dataclass(frozen=True)
class Metrics:
    operation: str
    status: OperationStatus
    duration_ms: int
    mode: str | None = None
    context_bytes: int | None = None
    observed_tokens: int | None = None
    tool_calls: int | None = None


def record_metrics(store: StateStore, metrics: Metrics, *, enabled: bool = False) -> bool:
    if enabled is not True or type(metrics) is not Metrics:
        return False
    counters = (metrics.duration_ms, metrics.context_bytes, metrics.observed_tokens, metrics.tool_calls)
    if (metrics.operation not in OPERATIONS or type(metrics.status) is not OperationStatus
            or (metrics.mode is not None and (type(metrics.mode) is not str or metrics.mode not in MODES))
            or metrics.duration_ms is None or any(
                count is not None and (type(count) is not int or not 0 <= count <= 1_000_000_000)
                for count in counters
            )):
        return False
    try:
        with store._transaction(write=True) as conn:
            store._snapshot(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS metrics (
                id INTEGER PRIMARY KEY, operation TEXT NOT NULL, status TEXT NOT NULL,
                mode TEXT, duration_ms INTEGER NOT NULL, context_bytes INTEGER,
                observed_tokens INTEGER, tool_calls INTEGER
            )""")
            conn.execute(
                "INSERT INTO metrics(operation,status,mode,duration_ms,context_bytes,observed_tokens,tool_calls) "
                "VALUES (?,?,?,?,?,?,?)", (metrics.operation, metrics.status.value, metrics.mode, *counters),
            )
            conn.execute(
                "DELETE FROM metrics WHERE id < COALESCE("
                "(SELECT id FROM metrics ORDER BY id DESC LIMIT 1 OFFSET ?), 0)", (RETENTION_ROWS - 1,),
            )
    except (StateError, sqlite3.Error):
        return False
    return True


def metric_totals(store: StateStore, *, enabled: bool = False) -> tuple[dict, ...]:
    if enabled is not True:
        return ()
    try:
        with store._transaction() as conn:
            store._snapshot(conn)
            rows = conn.execute(
                "SELECT operation, status, mode, count(*), sum(duration_ms), sum(context_bytes), "
                "sum(observed_tokens), count(observed_tokens), sum(tool_calls) FROM metrics "
                "GROUP BY operation, status, mode ORDER BY operation, status, mode",
            ).fetchall()
    except (StateError, sqlite3.Error):
        return ()
    fields = ("operation", "status", "mode", "samples", "duration_ms", "context_bytes",
              "observed_tokens", "token_samples", "tool_calls")
    return tuple(dict(zip(fields, row)) for row in rows
                 if row[0] in OPERATIONS and row[1] in {status.value for status in OperationStatus}
                 and (row[2] is None or row[2] in MODES))
