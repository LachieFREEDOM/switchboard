#!/usr/bin/env python3
"""Check every row of free_data_policy.json against its source: the doc URL returns HTTP 200 and the quote is still
on the page (whitespace collapsed). Run it weekly; a failure means a provider doc changed and the row needs a person
to re-read it. Plain fetch and string match, no AI. Exit 1 if any row fails.

Usage: check_policy.py [--policy free_data_policy.json] [--json]
"""
import argparse, html, json, os, re, sys, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from freeway import policy

UA = {"User-Agent": "Mozilla/5.0 (freeway-check-policy/1.0)"}


def norm(s):
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def page_texts(raw):
    """The visible text, plus the raw page unescaped (docs sites often ship their text inside a JSON payload)."""
    vis = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    vis = re.sub(r"<[^>]+>", " ", vis)
    return norm(vis), norm(raw.replace("\\n", " ").replace('\\"', '"'))


def fetch(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return f"{type(e).__name__}", ""


def check(rows, fetcher=fetch):
    cache, out = {}, []
    for r in rows:
        if r["doc_url"] not in cache:
            cache[r["doc_url"]] = fetcher(r["doc_url"])
        status, raw = cache[r["doc_url"]]
        q = norm(r["quote"])
        found = status == 200 and any(q in t for t in page_texts(raw))
        out.append({"model_ids": r["model_ids"], "doc_url": r["doc_url"], "status": status, "quote_found": found})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--policy", default=policy.DEFAULT_PATH)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = check(policy.load(a.policy))
    bad = [r for r in res if not r["quote_found"]]
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        for r in res:
            print(f"{'ok  ' if r['quote_found'] else 'FAIL'} {r['status']} {', '.join(r['model_ids'])} {r['doc_url']}")
    print(f"{len(res) - len(bad)}/{len(res)} rows verified", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
