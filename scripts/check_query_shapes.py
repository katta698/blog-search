#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Every shape of question the query Lambda claims to handle still answers.

    python scripts/check_query_shapes.py

Why this exists
---------------
"Latest posts", typed into the ask box on the live site, returned

    Error - check your connection and try again.

The connection was fine. find_latest_post resolved the question correctly, and
then the caller built its note from hits[0] -- which was the synthetic "blog
post index" metadata document, because that doc is written with the newest
post's own URL and the indexer writes it before any real post. It has no date.
Slicing None raised TypeError, the blanket except in handle_search turned it
into a 500, and the widget's catch relabelled that as the reader's network.

Three separate layers each made it less visible than the one below:

    the ordering bug      only fires on a recency question
    the blanket except    turns any bug into an indistinguishable 500
    the widget's catch    blames the reader's connection for a server fault

Seven days of CloudWatch showed the error occurring only in the minutes after
it was reported, which is not evidence that it was new -- it is evidence that
nobody had asked a recency question in a week. That is exactly the kind of path
that rots: rare enough to go unnoticed, common enough that when someone does
try it, it is the first thing they ever ask.

So this walks one question of every shape the handler special-cases, against
the live endpoint, and fails on anything that is not a 200 with an answer. A
unit test would not have caught it: every piece was correct on its own, and the
fault was in which chunk arrived first.
"""
import json
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

API = "https://37arp5b92a.execute-api.us-east-1.amazonaws.com/search"

# One per branch in handle_search, named by the branch it exercises.
SHAPES = [
    ("recency, bare",        "Latest posts"),
    ("recency, singular",    "latest post"),
    ("recency, scoped",      "newest AWS post"),
    ("recency, other cloud", "most recent GCP post"),
    ("day/week lookup",      "what was in Day 29"),
    ("ordinary semantic",    "what is FinOps"),
    ("about the author",     "who is Jayanth"),
    ("nothing indexed",      "what is your favourite colour of paint"),
]


def ask(question):
    req = urllib.request.Request(
        API,
        data=json.dumps({"question": question}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.status, json.loads(r.read()), (time.time() - t0) * 1000


def main():
    problems = []
    for label, q in SHAPES:
        try:
            status, body, ms = ask(q)
        except Exception as exc:                               # noqa: BLE001
            problems.append("%s (%r): %s" % (label, q, str(exc)[:80]))
            print("    %-22s %-34s FAILED" % (label, '"%s"' % q))
            continue

        answer = (body or {}).get("answer") or ""
        if status != 200 or not answer.strip():
            problems.append(
                "%s (%r): HTTP %s, answer %r -- this shape of question is "
                "broken and the reader is told to check their connection"
                % (label, q, status, answer[:60]))
            print("    %-22s %-34s HTTP %s" % (label, '"%s"' % q, status))
            continue

        print("    %-22s %-34s %5.0f ms  %s"
              % (label, '"%s"' % q, ms, answer[:44].replace("\n", " ")))

    print()
    if problems:
        print("  %d PROBLEM(S)\n" % len(problems))
        for p in problems:
            print("  - %s" % p)
        return 1
    print("  All %d question shapes answer." % len(SHAPES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
