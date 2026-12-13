"""
Request profiler: the time, the database queries and the Python functions of the latest requests of all workers.
"""

import cProfile
import json
import os
import pstats
import re
import sqlite3
import time
from contextlib import closing
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine

MODES = ('off', 'requests', 'python')
HISTORY_SIZE = 300
TOP_FUNCTIONS = 30
LIST_PARAMETERS = re.compile(r'\((?:\?|%s)(?:, ?(?:\?|%s))+\)')


@dataclass
class QueryStats:
    """How often a statement ran within a request, and how long it took in all."""
    count: int = 0
    seconds: float = 0.0


@dataclass
class FunctionStats:
    """The calls of one function within a profiled request, and the time in it."""
    name: str
    calls: int
    own_seconds: float
    total_seconds: float


@dataclass
class RequestRecord:
    """One request: its total time and the database part of it."""
    number: int
    method: str
    path: str
    started: float
    query: str = ''
    worker: int = 0
    status: int | None = None
    seconds: float = 0.0
    queries: dict[str, QueryStats] = field(default_factory=dict)
    python_profile: cProfile.Profile | None = None
    slowest_total: list[FunctionStats] = field(default_factory=list)
    slowest_own: list[FunctionStats] = field(default_factory=list)

    @property
    def url(self) -> str:
        """The path with the query string of the request."""
        return f'{self.path}?{self.query}' if self.query else self.path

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


def readable(source: tuple) -> str:
    """The file, line and name of a profiled function, with the path cut to the project or the library."""
    file, line, name = source
    if 'site-packages/' in file:
        file = file.split('site-packages/')[1]
    elif os.path.isabs(file) and file.startswith(os.getcwd()):
        file = os.path.relpath(file)
    return f'{file}:{line}({name})'


def slowest_functions(profile: cProfile.Profile) -> tuple[list[FunctionStats], list[FunctionStats]]:
    """The functions of a profile with the highest total time, and the ones with the highest own time."""
    functions = [FunctionStats(readable(source), calls, own, total)
                 for source, (_, calls, own, total, _) in pstats.Stats(profile).stats.items()]
    return (sorted(functions, key=lambda f: f.total_seconds, reverse=True)[:TOP_FUNCTIONS],
            sorted(functions, key=lambda f: f.own_seconds, reverse=True)[:TOP_FUNCTIONS])


STATEMENT_WIDTH = 200
TEXT_STATEMENTS = 15
TEXT_REQUESTS = 20


def record_text(record: RequestRecord) -> str:
    """The numbers of one request as plain text, to paste into a chat."""
    lines = [f'Request {record.number}: {record.method} {record.url} (status {record.status})',
             f'{record.seconds:.3f} s in all, {record.db_seconds:.3f} s database, '
             f'{record.python_seconds:.3f} s Python, {record.query_count} queries',
             '', 'Slowest statements:', '  seconds  runs  statement']
    slowest = sorted(record.queries.items(), key=lambda item: item[1].seconds, reverse=True)[:TEXT_STATEMENTS]
    lines += [f'  {stats.seconds:7.3f}  {stats.count:4d}  {statement[:STATEMENT_WIDTH]}' for statement, stats in slowest]
    for title, functions in (('Functions by total time:', record.slowest_total),
                             ('Functions by own time:', record.slowest_own)):
        if functions:
            lines += ['', title, '  total s   own s     calls  function']
            lines += [f'  {f.total_seconds:7.3f}  {f.own_seconds:7.3f}  {f.calls:8d}  {f.name}' for f in functions]
    return '\n'.join(lines)


def overview_text(summaries: list[PathSummary], records: list[RequestRecord], row_counts: dict[str, int],
                  window_hours: int, mode: str) -> str:
    """The paths, the latest requests and the table sizes as plain text, to paste into a chat."""
    lines = [f'Ops window {window_hours} hours, profiling mode {mode}', '',
             'Paths:', '  requests  average s  slowest s  database s  queries  path']
    lines += [f'  {s.count:8d}  {s.average_seconds:9.3f}  {s.slowest_seconds:9.3f}  {s.average_db_seconds:10.3f}  '
              f'{s.average_queries:7.0f}  {s.path}' for s in summaries]
    lines += ['', 'Latest requests:', '  nr    seconds  database s  python s  queries  request']
    lines += [f'  {r.number:<4d}  {r.seconds:7.3f}  {r.db_seconds:10.3f}  {r.python_seconds:8.3f}  '
              f'{r.query_count:7d}  {r.method} {r.url} ({r.status})' for r in records[:TEXT_REQUESTS]]
    lines += ['', 'Rows per table:'] + [f'  {count:9d}  {table}' for table, count in row_counts.items()]
    return '\n'.join(lines)


class RequestStore:
    """The recorded requests of every worker, in one SQLite file."""

    def __init__(self, path: Path, size: int):
        self._path = path
        self._size = size

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=10)
        connection.execute('CREATE TABLE IF NOT EXISTS requests ('
                           'number INTEGER PRIMARY KEY AUTOINCREMENT, summary TEXT NOT NULL, functions TEXT NOT NULL)')
        return connection

    def add(self, record: RequestRecord):
        """Store a request and drop the oldest ones beyond the size."""
        summary = {'method': record.method, 'path': record.path, 'query': record.query, 'worker': record.worker,
                   'status': record.status, 'seconds': record.seconds,
                   'queries': {statement: asdict(stats) for statement, stats in record.queries.items()}}
        functions = {'slowest_total': [asdict(f) for f in record.slowest_total],
                     'slowest_own': [asdict(f) for f in record.slowest_own]}
        with closing(self._connect()) as connection, connection:
            connection.execute('INSERT INTO requests (summary, functions) VALUES (?, ?)',
                               (json.dumps(summary), json.dumps(functions)))
            connection.execute('DELETE FROM requests WHERE number <= (SELECT MAX(number) FROM requests) - ?',
                               (self._size,))

    @staticmethod
    def _record(number: int, summary: str, functions: str | None = None) -> RequestRecord:
        data = json.loads(summary)
        queries = {statement: QueryStats(**stats) for statement, stats in data.pop('queries').items()}
        record = RequestRecord(number, started=0.0, queries=queries, **data)
        if functions:
            tables = json.loads(functions)
            record.slowest_total = [FunctionStats(**f) for f in tables['slowest_total']]
            record.slowest_own = [FunctionStats(**f) for f in tables['slowest_own']]
        return record

    def recent(self) -> list[RequestRecord]:
        """The stored requests without their function tables, newest first."""
        with closing(self._connect()) as connection:
            rows = connection.execute('SELECT number, summary FROM requests ORDER BY number DESC').fetchall()
        return [self._record(number, summary) for number, summary in rows]

    def get(self, number: int) -> RequestRecord | None:
        with closing(self._connect()) as connection:
            row = connection.execute('SELECT number, summary, functions FROM requests WHERE number = ?',
                                     (number,)).fetchone()
        return self._record(*row) if row else None

    def clear(self):
        with closing(self._connect()) as connection, connection:
            connection.execute('DELETE FROM requests')


class Profiler:
    """Records requests while its mode is not off. The mode and the requests live in files that all workers share."""

    def __init__(self, directory: Path, history_size: int = HISTORY_SIZE):
        self._mode_file = directory / 'profiler_mode'
        self._store = RequestStore(directory / 'profiler.sqlite', history_size)
        self._current: ContextVar[RequestRecord | None] = ContextVar('profiled_request', default=None)
        self._query_started: ContextVar[float] = ContextVar('query_started')

    @property
    def mode(self) -> str:
        """The profiling mode of all workers: off while there is no mode file."""
        try:
            mode = self._mode_file.read_text().strip()
        except FileNotFoundError:
            return 'off'
        if mode not in MODES:
            raise ValueError(f'Unknown profiler mode {mode!r} in {self._mode_file}')
        return mode

    def set_mode(self, mode: str):
        if mode not in MODES:
            raise ValueError(f'Unknown profiler mode {mode!r}, the modes are {MODES}')
        if mode == 'off':
            self._mode_file.unlink(missing_ok=True)
        else:
            self._mode_file.write_text(mode)

    def attach(self, engine: Engine):
        event.listen(engine, 'before_cursor_execute', self._before_query)
        event.listen(engine, 'after_cursor_execute', self._after_query)

    def _before_query(self, conn, cursor, statement, parameters, context, executemany):
        if self._current.get() is not None:
            self._query_started.set(time.perf_counter())

    def _after_query(self, conn, cursor, statement, parameters, context, executemany):
        record = self._current.get()
        if record is None:
            return
        stats = record.queries.setdefault(normalized(statement), QueryStats())
        stats.count += 1
        stats.seconds += time.perf_counter() - self._query_started.get()

    def begin(self, method: str, path: str, query: str = ''):
        mode = self.mode
        if mode == 'off':
            return
        record = RequestRecord(0, method, path, time.perf_counter(), query, os.getpid())
        self._current.set(record)
        if mode == 'python':
            record.python_profile = cProfile.Profile()
            record.python_profile.enable()

    def end(self, status: int):
        record = self._current.get()
        if record is None:
            return
        self._current.set(None)
        if record.python_profile:
            record.python_profile.disable()
        record.status = status
        record.seconds = time.perf_counter() - record.started
        if record.python_profile:
            record.slowest_total, record.slowest_own = slowest_functions(record.python_profile)
            record.python_profile = None
        self._store.add(record)

    def records(self) -> list[RequestRecord]:
        """The recorded requests of all workers, newest first."""
        return self._store.recent()

    def record(self, number: int) -> RequestRecord | None:
        return self._store.get(number)

    def summaries(self) -> list[PathSummary]:
        """One summary per path, the one with the highest average time first."""
        by_path: dict[str, list[RequestRecord]] = {}
        for record in self._store.recent():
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
        self._store.clear()
