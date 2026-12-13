"""
Request profiler: the time and the database queries of the latest requests of this process.
"""

import re
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field

from sqlalchemy import event
from sqlalchemy.engine import Engine

HISTORY_SIZE = 300
LIST_PARAMETERS = re.compile(r'\((?:\?|%s)(?:, ?(?:\?|%s))+\)')


@dataclass
class QueryStats:
    """How often a statement ran within a request, and how long it took in all."""
    count: int = 0
    seconds: float = 0.0


@dataclass
class RequestRecord:
    """One request: its total time and the database part of it."""
    number: int
    method: str
    path: str
    started: float
    status: int | None = None
    seconds: float = 0.0
    queries: dict[str, QueryStats] = field(default_factory=dict)

    @property
    def query_count(self) -> int:
        return sum(stats.count for stats in self.queries.values())

    @property
    def db_seconds(self) -> float:
        return sum(stats.seconds for stats in self.queries.values())

    @property
    def python_seconds(self) -> float:
        return self.seconds - self.db_seconds


@dataclass
class PathSummary:
    """The requests of one path, added up."""
    path: str
    count: int
    average_seconds: float
    slowest_seconds: float
    average_db_seconds: float
    average_queries: float


def normalized(statement: str) -> str:
    """The statement with each list of parameters as one, so a different list length is the same statement."""
    return LIST_PARAMETERS.sub('(?, ...)', ' '.join(statement.split()))


class Profiler:
    def __init__(self):
        self._records: deque[RequestRecord] = deque(maxlen=HISTORY_SIZE)
        self._current: ContextVar[RequestRecord | None] = ContextVar('profiled_request', default=None)
        self._query_started: ContextVar[float] = ContextVar('query_started')
        self._counter = 0

    def attach(self, engine: Engine):
        event.listen(engine, 'before_cursor_execute', self._before_query)
        event.listen(engine, 'after_cursor_execute', self._after_query)

    def _before_query(self, conn, cursor, statement, parameters, context, executemany):
        self._query_started.set(time.perf_counter())

    def _after_query(self, conn, cursor, statement, parameters, context, executemany):
        record = self._current.get()
        if record is None:
            return
        stats = record.queries.setdefault(normalized(statement), QueryStats())
        stats.count += 1
        stats.seconds += time.perf_counter() - self._query_started.get()

    def begin(self, method: str, path: str):
        self._counter += 1
        self._current.set(RequestRecord(self._counter, method, path, time.perf_counter()))

    def end(self, status: int):
        record = self._current.get()
        record.status = status
        record.seconds = time.perf_counter() - record.started
        self._records.append(record)
        self._current.set(None)

    def records(self) -> list[RequestRecord]:
        """The recorded requests, newest first."""
        return list(reversed(self._records))

    def record(self, number: int) -> RequestRecord | None:
        return next((record for record in self._records if record.number == number), None)

    def summaries(self) -> list[PathSummary]:
        """One summary per path, the one with the highest average time first."""
        by_path: dict[str, list[RequestRecord]] = {}
        for record in self._records:
            by_path.setdefault(record.path, []).append(record)
        summaries = [PathSummary(path,
                                 len(records),
                                 sum(r.seconds for r in records) / len(records),
                                 max(r.seconds for r in records),
                                 sum(r.db_seconds for r in records) / len(records),
                                 sum(r.query_count for r in records) / len(records))
                     for path, records in by_path.items()]
        return sorted(summaries, key=lambda s: s.average_seconds, reverse=True)

    def clear(self):
        self._records.clear()
