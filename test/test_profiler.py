import unittest

from sqlalchemy import create_engine, text

from odinfoweb.profiler import Profiler, TOP_FUNCTIONS, normalized, overview_text, record_text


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

    def test_profiles_python_only_when_switched_on(self):
        self.run_request('/off', [])
        self.profiler.python_profiling = True
        self.run_request('/on', ['select 1'])
        off, on = self.profiler.record(1), self.profiler.record(2)
        self.assertEqual([], off.slowest_total)
        self.assertTrue(on.slowest_total)
        self.assertTrue(on.slowest_own)

    def test_profiled_functions_are_the_slowest_first(self):
        self.profiler.python_profiling = True
        self.run_request('/on', ['select 1'])
        totals = [f.total_seconds for f in self.profiler.record(1).slowest_total]
        self.assertEqual(sorted(totals, reverse=True), totals)
        self.assertLessEqual(len(totals), TOP_FUNCTIONS)

    def test_record_text_has_the_numbers_to_paste(self):
        self.profiler.python_profiling = True
        self.run_request('/threats', ['select 1', 'select 1'])
        text = record_text(self.profiler.record(1))
        self.assertIn('Request 1: GET /threats (status 200)', text)
        self.assertIn('2 queries', text)
        self.assertIn('select 1', text)
        self.assertIn('Functions by total time:', text)
        self.assertIn('Functions by own time:', text)

    def test_the_url_of_a_request_has_its_query_string(self):
        self.profiler.begin('GET', '/threats', 'min_range=60.5')
        self.profiler.end(200)
        self.profiler.begin('GET', '/dominfo')
        self.profiler.end(200)
        with_query, without_query = self.profiler.record(1), self.profiler.record(2)
        self.assertEqual('/threats?min_range=60.5', with_query.url)
        self.assertEqual('/dominfo', without_query.url)
        self.assertIn('GET /threats?min_range=60.5 (status 200)', record_text(with_query))

    def test_record_text_has_no_function_tables_without_python_profiling(self):
        self.run_request('/threats', ['select 1'])
        self.assertNotIn('Functions by', record_text(self.profiler.record(1)))

    def test_overview_text_lists_paths_requests_and_tables(self):
        self.run_request('/threats', ['select 1'])
        text = overview_text(self.profiler.summaries(), self.profiler.records(), {'Dominions': 330}, 36, False)
        self.assertIn('Ops window 36 hours, Python profiling off', text)
        self.assertIn('/threats', text)
        self.assertIn('330  Dominions', text)

    def test_lists_of_parameters_are_one_statement(self):
        self.assertEqual(normalized('select * from t where a in (?, ?, ?)'),
                         normalized('select * from t where a in (?, ?, ?, ?, ?)'))
