import unittest

from sqlalchemy import create_engine, text

from odinfoweb.profiler import Profiler, normalized


class TestProfiler(unittest.TestCase):
    def setUp(self):
        self.profiler = Profiler()
        self.engine = create_engine('sqlite://')
        self.profiler.attach(self.engine)

    def run_request(self, path: str, statements: list[str]):
        self.profiler.begin('GET', path)
        with self.engine.connect() as conn:
            for statement in statements:
                conn.execute(text(statement))
        self.profiler.end(200)

    def test_counts_queries_of_a_request(self):
        self.run_request('/a', ['select 1', 'select 1', 'select 2'])
        record = self.profiler.records()[0]
        self.assertEqual(3, record.query_count)
        self.assertEqual({'select 1': 2, 'select 2': 1}, {sql: s.count for sql, s in record.queries.items()})

    def test_ignores_queries_outside_a_request(self):
        with self.engine.connect() as conn:
            conn.execute(text('select 1'))
        self.run_request('/a', [])
        self.assertEqual(0, self.profiler.records()[0].query_count)

    def test_splits_database_and_python_time(self):
        self.run_request('/a', ['select 1'])
        record = self.profiler.records()[0]
        self.assertGreater(record.db_seconds, 0)
        self.assertAlmostEqual(record.seconds, record.db_seconds + record.python_seconds)

    def test_summarizes_per_path(self):
        self.run_request('/a', ['select 1'])
        self.run_request('/a', ['select 1', 'select 2'])
        self.run_request('/b', [])
        summaries = {s.path: s for s in self.profiler.summaries()}
        self.assertEqual(2, summaries['/a'].count)
        self.assertEqual(1.5, summaries['/a'].average_queries)
        self.assertEqual(1, summaries['/b'].count)

    def test_finds_a_record_by_number(self):
        self.run_request('/a', [])
        self.run_request('/b', [])
        self.assertEqual('/a', self.profiler.record(1).path)
        self.assertIsNone(self.profiler.record(99))

    def test_clear_empties_the_list(self):
        self.run_request('/a', [])
        self.profiler.clear()
        self.assertEqual([], self.profiler.records())

    def test_lists_of_parameters_are_one_statement(self):
        self.assertEqual(normalized('select * from t where a in (?, ?, ?)'),
                         normalized('select * from t where a in (?, ?, ?, ?, ?)'))
