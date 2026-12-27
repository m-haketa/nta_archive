"""Content-addressed originals and dated, append-only change records."""
from difflib import unified_diff
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit, quote

GROUPS = dict(tsutatsu="法令解釈通達", bunshokaito="文書回答事例", shitsugi="質疑応答事例",
              kokuji="告示", **{"jimu-unei": "事務運営指針"})


def load(path, default):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else default


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf8")
    tmp.replace(path)


def digest(data):
    return hashlib.sha256(data).hexdigest()


PART_SIZE = 50_000_000
SPLIT_THRESHOLD = 100_000_000


def write_object(path, data):
    if not path.exists() or digest(path.read_bytes()) != digest(data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)


def read_object(path):
    if not path.name.endswith(".pdf.json"):
        return path.read_bytes()
    manifest = load(path, {})
    sha = path.name.split(".")[0]
    count = manifest.get("parts")
    if not isinstance(count, int) or not 1 <= count <= 9999:
        raise ValueError("分割数が不正です")
    data = b"".join(path.with_suffix(f".{n:04d}").read_bytes() for n in range(count))
    if digest(data) != sha:
        raise ValueError("分割PDFのSHA-256が一致しません")
    return data


def store(folder, url, raw, text, previous, validators=None):
    sha = digest(raw)
    pdf = raw.startswith(b"%PDF-")
    ext = ".pdf" if pdf else ".html"
    path = folder / "objects" / sha[:2] / (sha + ext)
    if pdf and len(raw) > SPLIT_THRESHOLD:
        offsets = range(0, len(raw), PART_SIZE)
        for n, start in enumerate(offsets):
            write_object(path.with_suffix(f".pdf.{n:04d}"), memoryview(raw)[start:start + PART_SIZE])
        path = path.with_suffix(".pdf.json")
        save(path, dict(parts=len(offsets), sha256=sha, size=len(raw)))
    else:
        write_object(path, raw)
    if not pdf and not path.with_suffix(".txt").exists():
        save(path.with_suffix(".txt"), text)
    title = "" if pdf else text.partition("\n")[0]
    entry = dict(sha256=sha, file=str(path), title=title or url.rsplit("/", 1)[-1] or url)
    if validators:
        entry["validators"] = validators
    old = previous.get("sha256")
    status = "初回" if not old else "変更なし" if old == sha else "変更"
    row = dict(url=url, status=status, sha256=sha, file=str(path), title=entry["title"])
    row["size"] = len(raw)
    if status == "変更":
        row.update(previous=previous["file"], previous_sha256=old)
    return entry, row


def group(url):
    parts = urlsplit(url).path.split("/")
    return GROUPS.get(parts[2] if len(parts) > 2 else "", "その他")


def report(folder, logdir, counts):
    rows = []
    for i in range(1, counts["parts"] + 1):
        part = load(logdir / f"part-{i:04}.json", None)
        rows.extend(part["results"])
    key = logdir.relative_to(folder / "logs").as_posix().replace("/", "-")
    day = counts["started"][:10]
    dest = folder / "reports" / day[:4] / f"{day}-{key}"
    stats = Counter((group(r["url"]), r["status"]) for r in rows)
    statuses = ["初回", "変更", "変更なし", "削除候補", "失敗", "除外"]
    lines = [f"# 国税庁の更新記録　{day}", "",
             f'処理 {len(rows):,} 件 / 未処理 {counts["pending"]:,} 件',
             "", "出典は各項目の国税庁原文です。抽出テキストは機械加工した非公式資料です。",
             "初回はこのアーカイブでの初観測を示します。削除候補は未確定です。",
             "", "|分野|" + "|".join(statuses) + "|", "|---|" + "---:|" * len(statuses)]
    for g in sorted({group(r["url"]) for r in rows}):
        lines.append("|" + g + "|" + "|".join(str(stats[g, s]) for s in statuses) + "|")
    lines += ["", "[巡回集計](../../logs/" + logdir.relative_to(folder / "logs").as_posix() + "/summary.json)", ""]
    first = []
    for status in ["変更", "削除候補", "失敗", "除外", "初回"]:
        selected = [r for r in rows if r["status"] == status]
        if not selected:
            continue
        if status == "初回" and len(selected) > 200:
            lines += ["", "## 初回", ""]
            first = selected
            continue
        lines.extend(["", "## " + status, ""])
        for r in selected:
            url = r["url"]
            label = re.sub(r'[\[\]<>*_`\\\r\n]', " ", r.get("title") or url)[:150]
            link = quote(url, safe=":/%?=&")
            line = f"- {group(url)} [{label}]({link})"
            for field, caption in (("previous", "旧版"), ("file", "保存版")):
                if field in r:
                    path = Path(r[field]).relative_to(folder)
                    line += f" [{caption}](../../{path})"
                    if path.suffix == ".html":
                        line += f" [抽出文](../../{path.with_suffix('.txt')})"
            if status == "変更" and all(r[k].endswith(".html") for k in ("file", "previous")):
                old, new = [Path(r[k]).with_suffix(".txt").read_text(encoding="utf8").splitlines(True)
                            for k in ("previous", "file")]
                if old != new:
                    ident = digest(url.encode())
                    diff = folder / "diffs" / day / ident[:2] / (ident + "-" + key + ".txt")
                    save(diff, "".join(unified_diff(old, new, fromfile="前回", tofile="今回")))
                    line += f" [本文差分](../../{diff.relative_to(folder)})"
                else:
                    line += "（抽出文に変更なし）"
            lines.append(line)
    for i in range(0, len(first), 200):
        chunk = dest.parent / f"{dest.name}-new-{i//200+1:03}.md"
        lines.append(f"- [初回 {i+1}〜{min(i+200,len(first))}件目]({chunk.name})")
        items = ["# 初回取得資料", "", "出典は各リンク先の国税庁ホームページです。", ""]
        for r in first[i:i+200]:
            label = re.sub(r'[\[\]<>*_`\\\r\n]', " ", r["title"])[:150]
            path = Path(r["file"]).relative_to(folder)
            link = quote(r["url"], safe=":/%?=&")
            items.append(f"- {group(r['url'])} [{label}]({link}) [保存版](../../{path})")
        save(chunk, "\n".join(items) + "\n")
    save(dest.with_suffix(".md"), "\n".join(lines) + "\n")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="分割PDFを復元します")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if not args.manifest.name.endswith(".pdf.json"):
        parser.error("対象は .pdf.json です")
    data = read_object(args.manifest)
    with args.output.open("xb") as out:
        out.write(data)
