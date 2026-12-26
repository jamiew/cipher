"""Find new models, papers and tools for what Cipher does, since the last scan.

    uv run --no-project python research/scan.py              # what's new, as Markdown
    uv run --no-project python research/scan.py --save       # and remember it, so the next scan skips it
    uv run --no-project python research/scan.py --days 90    # look further back, repeats included

Reads arXiv, Hugging Face, Hacker News and GitHub without keys. X and Reddit need an agent with
xpoz, so the scan ends with the queries to paste. How to judge what it finds: docs/research.md.
"""

import argparse
import json
import re
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

HERE = Path(__file__).parent
STATE = HERE / "state.json"
FIRST_SCAN_DAYS = 60
SOCIAL_DAYS = 45  # an agent runs these, so the script can't know when they were last done
OVERLAP_DAYS = 7  # sites index late, so look back past the last scan and drop what was already shown
# Hugging Face is full of re-uploads in other formats. They only matter once we want the original.
CONVERSION = re.compile(r"gguf|onnx|mlx|coreml|openvino|litert|tflite|safetensors|fp16|fp32|int8|[-_]q[48]\b", re.I)
ATOM = "{http://www.w3.org/2005/Atom}"

Item = tuple[str, str, bool]  # link, Markdown line, and whether anyone has noticed it yet


def get(url: str, params: dict[str, str | int] | None = None) -> bytes:
    if params:
        url += "?" + urlencode(params)
    with urlopen(Request(url, headers={"User-Agent": "cipher-research-scan"}), timeout=40) as response:
        return response.read()


def arxiv(topic: dict, since: date) -> Iterator[Item]:
    phrases = " OR ".join(f'abs:"{p}"' for p in topic["arxiv"])
    window = f"submittedDate:[{since:%Y%m%d}0000 TO {date.today() + timedelta(1):%Y%m%d}0000]"
    query = f"(cat:cs.SD OR cat:eess.AS OR cat:cs.IR) AND ({phrases}) AND {window}"
    params: dict[str, str | int] = {"search_query": query, "sortBy": "submittedDate", "max_results": 50}
    time.sleep(3)  # arXiv asks for one request every three seconds
    for entry in ET.fromstring(get("https://export.arxiv.org/api/query", params)).iter(f"{ATOM}entry"):
        link = re.sub(r"v\d+$", "", entry.findtext(f"{ATOM}id", "")).replace("http:", "https:")
        title = " ".join(entry.findtext(f"{ATOM}title", "").split())
        yield link, f"[{title}]({link}) ({entry.findtext(f'{ATOM}published', '')[:10]})", True


def huggingface(topic: dict, since: date) -> Iterator[Item]:
    for tag in topic["tags"]:
        params: dict[str, str | int] = {"filter": tag, "sort": "createdAt", "direction": -1, "limit": 100}
        for m in json.loads(get("https://huggingface.co/api/models", params)):
            if m["createdAt"][:10] >= since.isoformat() and not CONVERSION.search(m["id"]):
                link = f"https://huggingface.co/{m['id']}"
                yield (
                    link,
                    f"[{m['id']}]({link}) ({m['createdAt'][:10]}, likes: {m.get('likes', 0)})",
                    bool(m.get("likes")),
                )


def hackernews(topic: dict, since: date) -> Iterator[Item]:
    start = int(datetime(since.year, since.month, since.day, tzinfo=UTC).timestamp())
    for phrase in topic["phrases"]:
        params: dict[str, str | int] = {
            "query": f'"{phrase}"',
            "tags": "story",
            "numericFilters": f"created_at_i>{start}",
        }
        for hit in json.loads(get("https://hn.algolia.com/api/v1/search_by_date", params))["hits"]:
            link = f"https://news.ycombinator.com/item?id={hit['objectID']}"
            yield link, f"[{hit['title']}]({link}) ({hit['created_at'][:10]}, points: {hit['points']})", True


def github(topic: dict, since: date) -> Iterator[Item]:
    for phrase in topic["phrases"]:
        time.sleep(7)  # 10 searches a minute without a key
        params: dict[str, str | int] = {
            "q": f'"{phrase}" in:name,description,topics created:>={since} stars:>=5',
            "sort": "stars",
            "per_page": 15,
        }
        for repo in json.loads(get("https://api.github.com/search/repositories", params))["items"]:
            about = (repo["description"] or "").strip()[:120]
            line = f"[{repo['full_name']}]({repo['html_url']}) (stars: {repo['stargazers_count']}) {about}"
            yield repo["html_url"], line, True


SOURCES: dict[str, Callable[[dict, date], Iterator[Item]]] = {
    "arXiv": arxiv,
    "Hugging Face": huggingface,
    "Hacker News": hackernews,
    "GitHub": github,
}


def watched(watch: dict, since: date) -> Iterator[str]:
    """Changes to the projects we use or nearly used."""
    for name in watch["github"]:
        try:
            repo = json.loads(get(f"https://api.github.com/repos/{name}"))
        except HTTPError as error:
            yield f"{name}: couldn't read it (HTTP {error.code})"
            continue
        if repo["archived"]:
            yield f"[{name}]({repo['html_url']}) is archived, last push {repo['pushed_at'][:10]}"
        elif repo["pushed_at"][:10] >= since.isoformat():
            yield f"[{name}]({repo['html_url']}) changed {repo['pushed_at'][:10]}"
    for name in watch["huggingface"]:
        try:
            model = json.loads(get(f"https://huggingface.co/api/models/{name}"))
        except HTTPError as error:
            yield f"{name}: couldn't read it (HTTP {error.code})"
            continue
        if model["lastModified"][:10] >= since.isoformat():
            yield f"[{name}](https://huggingface.co/{name}) changed {model['lastModified'][:10]}"


def social(topics: dict, since: date) -> Iterator[str]:
    """X and Reddit queries for xpoz."""
    for name, topic in topics.items():
        phrases = " OR ".join(f'"{p}"' for p in topic["phrases"])
        yield f'{name}: ({phrases}) AND (model OR weights OR github OR release OR "open source"), startDate {since}'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--save", action="store_true", help="remember what was shown")
    parser.add_argument("--days", type=int, help="look back this many days and include what was already shown")
    args = parser.parse_args()

    config = tomllib.loads((HERE / "topics.toml").read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {"scanned": {}, "seen": []}
    seen = set() if args.days else set(state["seen"])
    today = date.today()

    def since(source: str) -> date:
        if args.days:
            return today - timedelta(args.days)
        last = state["scanned"].get(source)
        return date.fromisoformat(last) - timedelta(OVERLAP_DAYS) if last else today - timedelta(FIRST_SCAN_DAYS)

    print(f"# Research scan, {today}\n")
    shown: set[str] = set()
    failed = []
    for topic_name, topic in config["topics"].items():
        print(f"## {topic_name}\n")
        for source, search in SOURCES.items():
            if source in failed:
                continue
            try:
                found = list(search(topic, since(source)))
            except (OSError, ValueError, KeyError, ET.ParseError) as error:
                failed.append(source)
                print(f"- **{source} failed:** {error}")
                continue
            quiet = []
            for link, line, noticed in found:
                if link in seen or link in shown:
                    continue
                shown.add(link)
                if noticed:
                    print(f"- {source}: {line}")
                else:
                    quiet.append(line.split(" (")[0])
            if quiet:
                print(f"- {source}, no likes yet: {', '.join(quiet)}")
        print()

    print("## Projects we watch\n")
    for line in watched(config["watch"], since("GitHub")):
        print(f"- {line}")
    print("\n## Paste into xpoz (X and Reddit)\n")
    for line in social(config["topics"], today - timedelta(args.days or SOCIAL_DAYS)):
        print(f"- {line}")

    if args.save:
        # a source that failed keeps its old date, so the next scan covers the gap
        done = [s for s in SOURCES if s not in failed]
        state["scanned"] |= dict.fromkeys(done, today.isoformat())
        state["seen"] = sorted(set(state["seen"]) | shown)
        STATE.write_text(json.dumps(state, indent=1) + "\n")
    if failed:
        print(f"\nIncomplete: {', '.join(failed)} failed. Run it again later.", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
