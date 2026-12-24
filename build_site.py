"""Generate an offline, read-only index from completed crawl logs."""
import json
from pathlib import Path
from history import group, save


def build():
    data = {}
    latest = ""
    runs = []
    for summary in Path("archive/logs").rglob("summary.json"):
        meta = json.loads(summary.read_text(encoding="utf8"))
        if meta.get("pending") == 0:
            runs.append((meta["updated"], summary, meta))
    if not runs:
        raise SystemExit("完了した巡回記録がありません")
    for latest, path, meta in sorted(runs):
        for n in range(1, meta["parts"] + 1):
            part = path.parent / f"part-{n:04}.json"
            for r in json.loads(part.read_text(encoding="utf8"))["results"]:
                u = r["url"]
                if not u.startswith("https://www.nta.go.jp/"):
                    continue
                title = r.get("title", "").removesuffix("｜国税庁") or u.split("/")[-1]
                item = data.setdefault(u, [title, group(u), [], ""])
                if "title" in r:
                    item[0] = title
                if r["status"] != "変更なし" or not item[2] or item[2][-1][1] in ("失敗", "削除候補", "除外"):
                    item[2].append([latest[:10], r["status"], r.get("reason", ""), r.get("sha256", "")])
                item[3] = r["status"]
    payload = json.dumps([latest, data], ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    save(Path("docs/index.html"), Path("site.html").read_text(encoding="utf8").replace("__PAYLOAD__",payload))
    print(len(data), "件")


if __name__ == "__main__":
    build()
