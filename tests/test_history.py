import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from history import report, save
from watch import Client, Missing, ROOT, crawl


class HistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.cfg = dict(pages=[ROOT], directories=[])

    def test_versions_and_missing(self):
        folder = self.folder
        def get(raw):
            return crawl(self.cfg, lambda u: raw, folder)["results"][0]
        old = get(b"one")
        new = get(b"two")
        self.assertEqual(Path(old["file"]).read_bytes(), b"one")
        self.assertEqual(new["previous"], old["file"])
        self.assertEqual(get(b"one")["file"], old["file"])
        def missing(url):
            raise Missing("HTTP 404")
        data = crawl(self.cfg, missing, folder)
        self.assertEqual(data["results"][0]["status"], "削除候補")
        self.assertEqual(get(b"one")["status"], "変更なし")
        logs = folder / "logs" / "a"
        save(logs / "part-0001.json", {"results": [new]})
        report(folder, logs, dict(parts=1, started="2026-01-02", pending=0))
        md = next(folder.rglob("*.md")).read_text()
        self.assertIn(Path(old["file"]).name, md)
        self.assertIn(Path(new["file"]).name, md)

    def test_304_and_corrupt_copy(self):
        with patch.object(Client, "request", return_value=b"User-agent: *\nAllow: /"):
            client = Client(2)
        client.validators = {"If-None-Match": '"1"'}
        with patch.object(client, "request", side_effect=[b"one", None, None, b"one"]) as request:
            # Use a bound method even while mocking HTTP.
            def poll():
                return crawl(self.cfg, Client.request.__get__(client), self.folder)["results"][0]
            row = poll()
            self.assertEqual(poll()["status"], "変更なし")
            Path(row["file"]).write_bytes(b"corrupt")
            self.assertEqual(poll()["status"], "変更なし")
            self.assertEqual(Path(row["file"]).read_bytes(), b"one")

    def test_legacy_resume_layout(self):
        (self.folder / "pages").mkdir()
        row = crawl(self.cfg, lambda u: b"legacy", self.folder, legacy=True)["results"][0]
        self.assertEqual(Path(row["file"]).parent, self.folder / "pages")
        self.assertFalse((self.folder / "index.json").exists())

    def test_daily_report_and_replay(self):
        import os
        from contextlib import chdir, redirect_stdout
        from io import StringIO
        from watch import main
        cfg = dict(self.cfg, interval_seconds=3)
        with chdir(self.folder), redirect_stdout(StringIO()), patch.dict(os.environ, WATCH_RUN="100-1"):
            save(Path("targets.json"), cfg)
            with patch("watch.Client.request", side_effect=[b"User-agent: *", b"one"]):
                self.assertEqual(main(), 0)
            with patch("watch.Client.request", side_effect=AssertionError("duplicate")):
                self.assertEqual(main(), 0)
            os.environ["WATCH_RUN"] = "101-1"
            with patch("watch.Client.request", side_effect=[b"User-agent: *", b"two"]):
                self.assertEqual(main(), 0)
            diff = next(Path("archive/diffs").rglob("*.txt")).read_text()
            self.assertIn("-one", diff)
            self.assertIn("+two", diff)
            self.assertEqual(len(list(Path("archive/objects").rglob("*.html"))), 2)
