"""Local preview behavior used by the Instatic Site dock command."""

import http.client
import http.server
import sys
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from local_preview import Preview


class PreviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        site = root / 'site'
        site.mkdir()
        (site / 'index.html').write_bytes(b'Home')
        (site / 'news.html').write_bytes(b'News')
        (site / '.htaccess').write_bytes(b'Private')
        for name in ('pairing-key.txt', 'status.json', 'effective-settings.json'):
            (root / name).write_bytes(b'Private')

        handler = partial(Preview, directory=str(site))
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def get(self, path, host='127.0.0.1'):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.request('GET', path, headers={'Host': f'{host}:{self.server.server_port}'})
            with connection.getresponse() as response:
                return response.status, response.getheader('Cache-Control'), response.read()
        finally:
            connection.close()

    def test_preview_serves_home_and_clean_page_urls(self):
        self.assertEqual(self.get('/'), (200, 'no-store', b'Home'))
        self.assertEqual(self.get('/news', 'localhost'), (200, 'no-store', b'News'))

    def test_preview_excludes_private_state_and_dotfiles(self):
        for path in ('/pairing-key.txt', '/status.json', '/effective-settings.json', '/.htaccess'):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)

    def test_preview_rejects_non_local_host(self):
        self.assertEqual(self.get('/', 'preview.invalid')[0], 403)
