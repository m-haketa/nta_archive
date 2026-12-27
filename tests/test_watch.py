import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from watch import ROOT, crawl, safe, Client
from unittest.mock import patch


class WatchTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cfg = dict(pages=[ROOT], directories=[])

    def test_history(self):
        def run(data):
            return crawl(self.cfg, lambda url: data, self.folder)["results"][0]
        self.assertEqual(run(b"one")["status"], "初回")
        self.assertEqual(run(b"one")["status"], "変更なし")
        row = run(b"two")
        self.assertEqual(row["status"], "変更")
        def fail(url):
            raise ValueError("404")
        self.assertEqual(crawl(self.cfg, fail, self.folder)["results"][0]["status"], "失敗")
        self.assertIn("two", Path(row["file"]).read_text())

    def test_scope(self):
        self.cfg.update(pages=[], directories=[ROOT + "a/"])
        data = b'<a href="b.html#x">B</a><a href="../x.html">X</a><a href="https://example.org/">E</a><a href="c.pdf">PDF</a>'
        result = crawl(self.cfg, lambda url: data, self.folder)
        self.assertEqual([r["url"] for r in result["results"]], [ROOT+"a/", ROOT+"a/b.html", ROOT+"a/c.pdf"])
        self.assertEqual(crawl(self.cfg, lambda url: data + b"changed", self.folder, batch_bytes=1)["pending"], 2)
        self.assertFalse(safe(ROOT + "a/%2e%2e/x.html"))

    def test_robots(self):
        with patch.object(Client, "request", return_value=b"User-agent: *\nDisallow: /private/"):
            client = Client(2)
        with self.assertRaises(PermissionError):
            client.request(ROOT + "private/test.html")

    def test_pdf_and_resume(self):
        self.cfg.update(pages=[], directories=[ROOT+"a/index.htm"])
        def fetch(url):
            if url.endswith(".pdf"):
                return b"%PDF-1.5\n" + url.encode()
            return b'<a href="1.pdf">1</a><a href="2.pdf">2</a>'
        for n in (1, 2):
            row = crawl(self.cfg, fetch, self.folder, resume=n == 2, batch_bytes=60)["results"][-1]
            self.assertEqual(row["url"], ROOT + f"a/{n}.pdf")
            self.assertEqual(Path(row["file"]).read_bytes(), fetch(row["url"]))

    def test_all_every_day(self):
        self.cfg.update(pages=[], directories=[ROOT + "a/index.htm"])
        def fetch(url):
            if url.endswith("index.htm"):
                return "".join(f'<a href="{i}.pdf">pdf</a>' for i in range(320)).encode()
            return b"%PDF-test"
        for day in range(2):
            result = crawl(self.cfg, fetch, self.folder)
            self.assertEqual(result["pending"], 0)
            self.assertEqual(len(result["results"]), 321)
            self.assertEqual(len({r["url"] for r in result["results"]}), 321)
            self.assertEqual(result["results"][-1]["status"], "変更なし" if day else "初回")

    @patch("history.SPLIT_THRESHOLD", 12)
    @patch("history.PART_SIZE", 7)
    def test_split_pdf(self):
        from history import read_object
        data = b"%PDF-1.7\n" + bytes(range(23))
        row = crawl(self.cfg, lambda url: data, self.folder)["results"][0]
        path = Path(row["file"])
        self.assertEqual(row["size"], len(data))
        self.assertEqual(read_object(path), data)
        with patch.object(Client, "request", return_value=b"User-agent: *\nAllow: /"):
            client = Client(3)
        with patch.object(client, "request", return_value=None) as request:
            self.assertEqual(client.conditional(ROOT, row), data)
            request.assert_called_once()
        path.with_suffix(".0001").unlink()
        with patch.object(client, "request", side_effect=[None, data]):
            self.assertEqual(client.conditional(ROOT, row), data)
        crawl(self.cfg, lambda url: data, self.folder)
        self.assertEqual(read_object(path), data)

    @patch("watch.requests.get")
    def test_large_pdf_response(self, get):
        with patch.object(Client, "request", return_value=b"User-agent: *\nAllow: /"):
            client = Client(3)
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.is_redirect = False
        response.headers = {"Content-Type": "application/pdf"}
        response.iter_content.return_value = [b"%PDF-", b"x" * 40_000_000]
        self.assertEqual(len(client.request(ROOT + "large.pdf")), 40_000_005)
