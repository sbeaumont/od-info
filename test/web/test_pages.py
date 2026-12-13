import re
import unittest

from odinfoweb import flask_app
from odinfoweb.user import LOCAL_USER

PAGES = [
    '/', '/towncrier', '/stats', '/nwtracker', '/ratios', '/military', '/realmies',
    '/targets', '/threats', '/stealables', '/settings', '/refdata', '/webhooks',
    '/about', '/about/philosophy', '/about/op-explained', '/about/nw-tracker', '/about/threats',
]


@flask_app.login_manager.request_loader
def load_test_user(_request):
    return LOCAL_USER


class PagesTest(unittest.TestCase):
    """Renders every page against the database in the instance directory."""

    @classmethod
    def setUpClass(cls):
        cls.client = flask_app.app.test_client()

    def test_every_page_renders(self):
        for path in PAGES:
            with self.subTest(path=path):
                self.assertEqual(200, self.client.get(path).status_code)

    def test_dominion_page_renders(self):
        overview = self.client.get('/').get_data(as_text=True)
        match = re.search(r'/dominfo/(\w+)', overview)
        self.assertIsNotNone(match, 'The overview lists no dominion')
        self.assertEqual(200, self.client.get(match.group(0)).status_code)


if __name__ == '__main__':
    unittest.main()
