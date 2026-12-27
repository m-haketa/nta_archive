import os
from history import digest, load, report as write_report, save, store, read_object
import json
import posixpath
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, unquote, urldefrag
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROOT = "https://www.nta.go.jp/"
BOT = "NtaPageMonitor"
JST = ZoneInfo("Asia/Tokyo")


def safe(url):
    p = urlsplit(url)
    path = unquote(p.path)
    return (p.scheme == "https" and p.netloc == "www.nta.go.jp"
            and path.startswith("/") and not path.startswith("//")
            and posixpath.normpath(path) == (path.rstrip("/") or "/")
            and not any(c in path for c in ("\\", "%", ";", "?", "#"))
            and not p.fragment)


def extract(data, url):
    soup = BeautifulSoup(data, "html.parser", from_encoding="utf-8")
    for tag in soup.select("script,style,template"):
        tag.decompose()
    base = soup.find("base", href=True)
    root = urljoin(url, base["href"]) if base else url
    links = {}
    for a in soup.select("a[href]"):
        try:
            link = urldefrag(urljoin(root, a["href"].strip())).url
            if urlsplit(link).scheme in ("http", "https"):
                links[link] = a.get_text(" ", strip=True)
        except ValueError:
            continue
    title = soup.title.get_text(strip=True) if soup.title else ""
    content = (soup.body or soup).get_text("\n", strip=True)
    snapshot = f"{title}\n\n{content}\n\n[リンク]\n"
    return snapshot + "".join(f"{v}\t{k}\n" for k, v in links.items()), links


class Client:
    def __init__(self, interval):
        self.interval = interval
        self.last = 0
        self.validators = {}
        self.conditions = {}
        self.rules = RobotFileParser()
        raw = self.request(ROOT + "robots.txt", robots=True)
        self.rules.parse(raw.decode("utf-8-sig").splitlines())
        self.interval = max(interval, self.rules.crawl_delay(BOT) or 0)

    def request(self, url, robots=False):
        if not safe(url):
            raise ValueError("対象外のURL")
        if not robots and not self.rules.can_fetch(BOT, url):
            raise PermissionError("robots.txt")
        time.sleep(max(0, self.last + self.interval - time.monotonic()))
        self.last = time.monotonic()
        self.validators = {}
        headers = {"User-Agent": BOT + "/1.0", **self.conditions}
        with requests.get(url, headers=headers,
                          timeout=(10, 25), allow_redirects=False, stream=True) as r:
            if r.status_code == 304 and self.conditions:
                self.validators = self.conditions
                return None
            if r.status_code in (404, 410) or (r.is_redirect and
                    urljoin(url, r.headers.get("Location", "")) == ROOT + "error/404.htm"):
                raise Missing(f"HTTP {r.status_code}")
            if r.status_code in (429, 503):
                self.interval = max(self.interval, 30)
            if r.status_code != 200:
                raise ValueError(f"HTTP {r.status_code} {r.headers.get('Location', '')}")
            mime = r.headers.get("Content-Type", "").split(";")[0].lower()
            if robots and mime != "text/plain":
                raise ValueError("robots.txt の形式エラー")
            if not robots and mime not in ("text/html", "application/xhtml+xml", "application/pdf"):
                raise ValueError(f"対象外 {mime}")
            pdf = not robots and (mime == "application/pdf" or url.lower().endswith(".pdf"))
            limit = 1_000_000_000 if pdf else 40_000_000
            data = bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError(f"{limit // 1_000_000}MB超過")
            if not data:
                raise ValueError("空の応答")
            if pdf and not data.startswith(b"%PDF-"):
                raise ValueError("PDF形式エラー")
            for source, target in (("ETag", "If-None-Match"), ("Last-Modified", "If-Modified-Since")):
                if source in r.headers:
                    self.validators[target] = r.headers[source]
            return bytes(data)

    def conditional(self, url, previous):
        path = Path(previous.get("file", ""))
        self.conditions = {k: v for k, v in previous.get("validators", {}).items()
                           if k in ("If-Modified-Since", "If-None-Match")} if path.is_file() else {}
        try:
            raw = self.request(url)
            if raw is None:
                try:
                    raw = read_object(path)
                except (OSError, ValueError):
                    raw = None
                if raw is None or digest(raw) != previous["sha256"]:
                    self.conditions = {}
                    raw = self.request(url)
            return raw
        finally:
            self.conditions = {}


class Missing(ValueError):
    pass


def crawl(cfg, fetch, folder, *, resume=False, deadline=float("inf"), batch_bytes=float("inf"), legacy=False):
    starts = cfg["directories"]
    dirs = tuple(urljoin(d, "./") for d in starts)
    seeds = list(dict.fromkeys(cfg["pages"] + starts))
    if not seeds or not all(map(safe, seeds)):
        raise ValueError("URLの設定エラー")
    if ROOT in dirs or any("?" in d for d in starts):
        raise ValueError("ディレクトリはルート以外でクエリなしのURLを指定してください")
    catalog = folder / "index.json"
    index = load(catalog, {})
    client = getattr(fetch, "__self__", None)
    state = folder / "queue.json"
    previous = load(state, [])
    backlog = [u for u in previous if u.startswith(dirs) and u not in seeds and safe(u)]
    pending = folder / "pending.json"
    known = dict.fromkeys(seeds + backlog)
    if resume and not pending.exists():
        raise FileNotFoundError(pending)
    queue = deque(load(pending, []) if resume else known)
    if any(u not in known for u in queue):
        raise ValueError("巡回中に対象が変わりました")
    seen = set(known)
    size = 0
    rows = []
    while queue and time.monotonic() < deadline and size < batch_bytes:
        url = queue.popleft()
        row = {"url": url}
        rows.append(row)
        try:
            previous_entry = index.get(url, {})
            raw = client.conditional(url, previous_entry) if isinstance(client, Client) else fetch(url)
            pdf = raw.startswith(b"%PDF-")
            body, links = ("", {}) if pdf else extract(raw, url)
        except Missing as e:
            row.update(status="削除候補", reason=str(e))
            if previous_entry:
                row["previous"] = previous_entry["file"]
            continue
        except PermissionError as e:
            row.update(status="除外", reason=str(e))
            continue
        except (requests.RequestException, ValueError) as e:
            row.update(status="失敗", reason=str(e))
            continue
        if legacy:
            # Keep the original local trial resumable until its final export.
            path = folder / "pages" / (digest(url.encode()) + (".pdf" if pdf else ".html"))
            if path.exists() and path.read_bytes() != raw:
                raise RuntimeError(f"未記録の原文が存在します {url}")
            path.write_bytes(raw)
            if not pdf:
                save(path.with_suffix(".txt"), body)
            row.update(status="初回", file=str(path), sha256=digest(raw))
        else:
            index[url], details = store(folder, url, raw, body, previous_entry,
                                        getattr(client, "validators", None))
            row.update(details)
        if row["status"] != "変更なし":
            size += len(raw)
        for link in links:
            if (link.startswith(dirs) and link not in seen and "?" not in link
                    and safe(link) and link.lower().endswith(("/", ".html", ".htm", ".pdf"))):
                known[link] = None
                seen.add(link)
                queue.append(link)
    folder.mkdir(exist_ok=True, parents=True)
    if not legacy:
        save(catalog, index)
    for path, urls in ((state, known), (pending, queue)):
        save(path, list(urls))
    return {"results": rows, "pending": len(queue), "total": len(known)}


def main():
    cfg = json.loads(Path("targets.json").read_text())
    folder = Path("archive")
    if (folder / "pages").exists():
        raise SystemExit("旧形式の試験巡回があります。README の移行手順に従ってください。")
    now = datetime.now(JST)
    run = os.getenv("WATCH_RUN", now.strftime("%Y-%m-%d"))
    if not all(part.replace("-", "").isdigit() for part in run.split("/")):
        raise ValueError("実行IDには数字とハイフンを使用してください")
    logdir = folder / "logs" / run
    logdir.mkdir(parents=True, exist_ok=True)
    summary = logdir / "summary.json"
    counts = json.loads(summary.read_text()) if summary.exists() else {
        "started": now.isoformat(), "checked": 0, "errors": 0, "excluded": 0, "parts": 0}
    if summary.exists() and not counts.get("pending"):
        write_report(folder, logdir, counts)
        print(counts)
        return int(bool(counts["errors"]))
    deadline = float(os.getenv("WATCH_DEADLINE", "inf"))
    remaining = max(0, deadline - time.time())
    client = Client(max(2, cfg["interval_seconds"]))
    end = time.monotonic() + remaining
    size_limit = 300_000_000 if "WATCH_RUN" in os.environ else float("inf")
    while True:
        start = time.monotonic()
        report = crawl(cfg, client.request, folder, resume=summary.exists(),
                       deadline=min(end, start + 600), batch_bytes=size_limit)
        rows = report["results"]
        size_limit -= sum(r["size"] for r in rows
                          if r["status"] in ("初回", "変更"))
        counts["parts"] += 1
        counts["checked"] += len(rows)
        for key, status in (("errors", "失敗"), ("excluded", "除外"), ("missing", "削除候補")):
            counts[key] = counts.get(key, 0) + sum(r["status"] == status for r in rows)
        counts.update(total=report["total"], pending=report["pending"],
                      updated=datetime.now(JST).isoformat(),
                      elapsed_seconds=round(counts.get("elapsed_seconds", 0) + time.monotonic() - start, 2))
        path = logdir / f'part-{counts["parts"]:04}.json'
        save(path, report)
        save(summary, counts)
        print(counts, flush=True)
        if not counts["pending"] or time.monotonic() >= end or size_limit <= 0:
            break
    write_report(folder, logdir, counts)
    if counts["pending"]:
        return 2
    return int(bool(counts["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
