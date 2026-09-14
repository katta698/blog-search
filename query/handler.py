import array
import base64
import hashlib
import json
import os
import re
import math
import time
from datetime import datetime
import boto3


INDEX_BUCKET = os.environ["INDEX_BUCKET"]
FEEDBACK_TABLE = os.environ.get("FEEDBACK_TABLE", "")
FEEDBACK_TOPIC = os.environ.get("FEEDBACK_TOPIC", "")
REGION = os.environ["AWS_REGION_NAME"]
INDEX_KEY = "index/chunks.json"
SUMMARY_KEY = "index/summaries.json"
TOP_K = 4
CACHE_PATH = "/tmp/chunks.json"
CACHE_TABLE = os.environ.get("CACHE_TABLE", "")
# A day. Long enough that a question asked twice in a morning is answered once,
# short enough to bound the one thing the ETag cannot invalidate -- an answer
# whose correctness depends on today's date rather than on the index.
CACHE_TTL_SECONDS = 24 * 60 * 60

s3 = boto3.client("s3", region_name=REGION)
bedrock = boto3.client("bedrock-runtime", region_name=REGION)
dynamodb = boto3.client("dynamodb", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)

# Warm-container caches, keyed on the S3 object's ETag rather than held for the
# life of the container.
#
# Holding them unconditionally is what made "At a glance" appear broken on every
# newly published post. Traced on 2026-08-19: the indexer wrote a summary for
# gcp-architecture-project-lifecycle at 12:30:16, and the API returned 404 for it
# for the next twenty minutes because one container -- started 12:26:34, four
# minutes before that write -- served all 55 requests in the period from the copy
# it had read once at start-up. The post was correct, S3 was correct, and the API
# was confidently serving a file from before the post existed.
#
# It looked like a per-cloud problem because the Azure post published the same day
# made that container's snapshot by 33 seconds and the GCP one missed it by four
# minutes. Nothing about the two posts differed; whichever published either side
# of a container start-up won.
#
# A HEAD is a few milliseconds and no data transfer, against a GET of a ~100 KB
# index on every request. The ETag changes whenever the indexer rewrites the
# object, so a publish is visible on the next request rather than whenever AWS
# happens to recycle the container -- which on a quiet site is hours.
_index_cache = None
_index_etag = None
_summary_cache = None
_summary_etag = None


def _current_etag(key):
    """ETag of an index object, or None if it is missing or S3 is unreachable.

    Never raises: a HEAD failure must not take down search or the summary
    endpoint when a perfectly good cached copy is already in memory.
    """
    try:
        return s3.head_object(Bucket=INDEX_BUCKET, Key=key)["ETag"]
    except Exception:                                          # noqa: BLE001
        return None


def _vector(chunk):
    """A chunk's embedding, in whichever form the index happens to carry.

    The index used to store every embedding as a JSON list of floats: 1,024
    numbers written out as decimal text, per chunk, 1,526 times. That is 82% of
    a 36.8MB file, and the cost is not the bytes so much as asking a JSON
    parser to turn 1.5 million decimal strings into Python floats before the
    first question can be answered.

    The indexer now writes the same vector as base64-encoded float32, decoded
    here by the array module in C:

        36.8 MiB, json.loads          0.83s
        11.8 MiB, loads + b64 decode  0.09s      9.1x faster, same top-4

    Titan returns float32 to begin with, so nothing is lost in the round trip
    -- measured score difference 0.00e+00, not merely small.

    BOTH forms are read, and that is deliberate rather than tidy-up debt. The
    query Lambda and the indexer deploy separately, and between the two there
    is an interval where a new query reads an old index or the reverse. Reading
    only the new key would have turned that interval into a site-wide outage of
    the search box. The old key can go once an index written the new way has
    been in place long enough to be sure.
    """
    b32 = chunk.get("embedding_b32")
    if b32:
        a = array.array("f")
        a.frombytes(base64.b64decode(b32))
        return a
    return chunk.get("embedding") or array.array("f")


def load_index():
    global _index_cache, _index_etag
    etag = _current_etag(INDEX_KEY)
    if _index_cache is not None and (etag is None or etag == _index_etag):
        return _index_cache
    obj = s3.get_object(Bucket=INDEX_BUCKET, Key=INDEX_KEY)
    chunks = json.loads(obj["Body"].read())
    for c in chunks:
        e = _vector(c)
        c["embedding"] = e
        # Each chunk's own vector magnitude never changes, so compute it here
        # -- once per container -- instead of inside the scoring loop on every
        # request. See the note above cosine_similarity.
        c["_mag"] = math.sqrt(sum(x * x for x in e))
    _index_cache = chunks
    _index_etag = obj.get("ETag", etag)
    return _index_cache


def load_summaries():
    global _summary_cache, _summary_etag
    etag = _current_etag(SUMMARY_KEY)
    if _summary_cache is not None and (etag is None or etag == _summary_etag):
        return _summary_cache
    try:
        obj = s3.get_object(Bucket=INDEX_BUCKET, Key=SUMMARY_KEY)
        _summary_cache = json.loads(obj["Body"].read())
        _summary_etag = obj.get("ETag", etag)
    except s3.exceptions.NoSuchKey:
        _summary_cache = {}
        _summary_etag = None
    return _summary_cache


def embed(text):
    resp = bedrock.invoke_model(
        modelId="amazon.titan-embed-text-v2:0",
        contentType="application/json",
        accept="application/json",
        body=json.dumps({"inputText": text}),
    )
    return json.loads(resp["body"].read())["embedding"]


def cosine_similarity(a, b, mag_b=None):
    """Cosine similarity, with the second vector's magnitude supplied.

    This used to take three passes over every chunk on every request: the dot
    product, the question's magnitude, and the CHUNK's magnitude. The last two
    are both constant across a single search -- the question's for the whole
    request, the chunk's forever -- and recomputing them was most of the cost
    of answering anything.

    Measured on the real index, 1,526 chunks of 1,024 dimensions:

        three passes per chunk        0.545s
        chunk magnitudes cached       0.169s      identical scores
        fully normalised, dot only    0.160s

    on a desktop CPU. The Lambda had 256MB, which buys about a sixth of a
    vCPU, so the same loop was several times slower there and ran on every
    question asked. Scores are unchanged to every digit -- this is the same
    arithmetic with the constants lifted out, not an approximation.

    Not normalising the stored vectors outright, which would shave the last
    5%: that changes what is written to S3 and would make an old index and a
    new query Lambda disagree silently during a rollout. The magnitude is
    derived at load time instead, so the index format is untouched.
    """
    if mag_b is None:
        mag_b = math.sqrt(sum(x * x for x in b))
    mag_a = math.sqrt(sum(x * x for x in a))
    denom = mag_a * mag_b
    return sum(x * y for x, y in zip(a, b)) / denom if denom else 0.0


def search(question_vec, chunks, top_k=TOP_K):
    # The question's magnitude is the same for every chunk, so it is computed
    # once here rather than 1,526 times inside the comparison.
    q_mag = math.sqrt(sum(x * x for x in question_vec))
    scored = []
    for c in chunks:
        mag = c.get("_mag")
        if mag is None:
            mag = math.sqrt(sum(x * x for x in c["embedding"]))
        denom = q_mag * mag
        score = (sum(x * y for x, y in zip(question_vec, c["embedding"])) / denom
                 if denom else 0.0)
        scored.append((score, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [c for _, c in scored[:top_k]]


# ── Recency ───────────────────────────────────────────────────
# "Todays GCP Arch post" returned three GCP Weekly Intelligence roundups on
# 2026-09-03, while the post it asked for sat on the page behind the widget.
#
# The index was fine: the post was present and answered correctly for a content
# query about dry-run mode. The question was the problem. It carries almost no
# semantic content -- no service, no concept, just "GCP", "arch", "post",
# "today" -- and an embedding has no notion of *when* anything was published.
# What it does have is three post titles ending in a literal date range, which
# is the nearest thing in the corpus to a date-flavoured query. So the roundups
# won, and the model correctly reported that they did not contain today's post.
#
# The synthetic "Blog post index -- most recent first" document was supposed to
# cover this, and its comment claimed semantic search would find it "naturally
# for any phrasing". It did not, for two reasons worth keeping written down:
# it still has to *win* a similarity race, and it is site-wide, so even when it
# wins it cannot answer a question scoped to one series. It is left in place --
# it is a reasonable fallback -- but it is no longer the only mechanism.
#
# This is the same shape of fix as find_post_by_day_week above, and for the same
# reason: some questions are lookups, not similarity searches, and should be
# resolved from metadata before an embedding is ever computed.

RECENCY_RE = re.compile(
    r"\b(todays?|today's|latest|newest|most\s+recent|recent|last|new)\b",
    re.IGNORECASE,
)

# A bare recency word is not enough -- "recent changes to S3" is a content
# question, not a lookup. It must be paired with something that makes it a
# question *about a post*: an explicit noun, or a series scope.
POST_NOUN_RE = re.compile(r"\b(post|posts|article|blog|published|publish)\b", re.IGNORECASE)

# Matched against the post title, which is where the series name lives.
CLOUDS = [
    (re.compile(r"\b(aws|amazon)\b", re.IGNORECASE), "aws"),
    (re.compile(r"\b(gcp|google)\b", re.IGNORECASE), "gcp"),
    (re.compile(r"\b(azure|microsoft)\b", re.IGNORECASE), "azure"),
]
# Order matters: first match wins. "weekly" must be tested before "daily",
# because the daily pattern also matches a bare "intelligence" -- so
# "latest aws weekly intelligence" resolved to AWS *Daily* Intelligence until
# these two were swapped.
KINDS = [
    (re.compile(r"\b(arch|architecture)\b", re.IGNORECASE), "architecture series"),
    (re.compile(r"\bweekly\b", re.IGNORECASE), "weekly intelligence"),
    (re.compile(r"\b(daily|intel|intelligence)\b", re.IGNORECASE), "daily intelligence"),
    (re.compile(r"\blab\b", re.IGNORECASE), "lab"),
]


def _scope(question):
    """(cloud, kind) named in the question, either may be None."""
    cloud = next((name for rx, name in CLOUDS if rx.search(question)), None)
    kind = next((name for rx, name in KINDS if rx.search(question)), None)
    # "weekly lab" names one series; the weekly-intelligence match is spurious.
    if kind == "weekly intelligence" and re.search(r"\blab\b", question, re.I):
        kind = "lab"
    return cloud, kind


def _title_matches(title, cloud, kind):
    t = title.lower()
    if cloud and cloud not in t:
        # The lab series titles are bare "Week 15 - ..." with no cloud in them.
        if not (kind == "lab" and cloud == "aws"):
            return False
    if kind == "lab":
        return bool(re.match(r"^\s*week\s*\d+\b", t))
    if kind and kind not in t:
        return False
    return True


def find_latest_post(question, chunks):
    """Newest real post matching the question's scope, or None.

    Deliberately returns None rather than guessing when the question names a
    series that has no posts -- falling through to semantic search gives a
    better answer than confidently returning the wrong series' newest post.
    """
    if not RECENCY_RE.search(question):
        return None

    cloud, kind = _scope(question)
    if not (cloud or kind) and not POST_NOUN_RE.search(question):
        return None

    # post_rank -1 is the synthetic metadata doc; a null date is the resume.
    # Neither is a post and neither can be "the latest" one.
    dated = [
        c for c in chunks
        if c.get("post_date") and c.get("post_rank") != -1
        and _title_matches(c.get("post_title", ""), cloud, kind)
    ]
    if not dated:
        return None

    newest = max(dated, key=lambda c: datetime.fromisoformat(c["post_date"]))
    hits = [c for c in chunks if c["post_url"] == newest["post_url"]]
    # Real post chunks first, the synthetic metadata doc last.
    #
    # The doc that lists recent posts is written with the newest post's own URL,
    # so it is always in this result -- and the indexer writes it before any
    # real post, so it was always hits[0]. The caller builds its note from
    # hits[0], and that doc has no date and is not a post:
    #
    #   'The most recent post matching this question is "Blog post index --
    #    most recent first", published ' + None[:10]
    #
    # which raised TypeError, was caught by the blanket handler in
    # handle_search, and reached the reader as "Error -- check your connection
    # and try again". A connection error, for a question that got all the way
    # to the right answer. Reported from a desktop browser on "Latest posts";
    # seven days of logs show it happening only when asked, because a recency
    # question is rarer than it sounds.
    #
    # Ordering fixes both halves: the note now names the actual post and has a
    # date to print. The metadata doc stays in the context -- it lists what was
    # published recently, which is exactly what the model needs here -- it just
    # no longer speaks for the post.
    hits.sort(key=lambda c: (c.get("post_rank") == -1, not c.get("post_date")))
    return hits


# A query like "Day 15" or "Week 6" carries almost no semantic content for
# an embedding model to latch onto — cosine similarity is built for "what's
# this about", not exact literal lookups like a post's own day/week number.
# Even with the title indexed in every chunk (see indexer/handler.py), the
# query's own embedding is too sparse to reliably win. Detect this pattern
# explicitly and match directly against post titles instead of relying on
# similarity score at all.
DAY_WEEK_PATTERN = re.compile(r"\b(day|week)\s*#?\s*(\d{1,3})\b", re.IGNORECASE)


def find_post_by_day_week(question, chunks):
    match = DAY_WEEK_PATTERN.search(question)
    if not match:
        return None
    kind, number = match.group(1), match.group(2)
    title_prefix = re.compile(rf"^{re.escape(kind)}\s*{re.escape(number)}\b", re.IGNORECASE)
    matched_url = None
    for c in chunks:
        if title_prefix.search(c.get("post_title", "")):
            matched_url = c["post_url"]
            break
    if not matched_url:
        return None
    return [c for c in chunks if c["post_url"] == matched_url]


def ask_claude(question, top_chunks, note=""):
    context = "\n\n---\n\n".join(
        f"[{c['post_title']}]\n{c['chunk_text']}" for c in top_chunks
    )
    if note:
        question = f"{question}\n\n({note})"
    prompt = (
        "You are a helpful assistant for Jayanth Katta's personal website. "
        "You have access to content from his blog posts and his resume. "
        "Answer the question in a friendly, conversational tone using only the content provided below. "
        "You may paraphrase, summarize, and connect ideas across posts — but do not introduce facts not present in the context. "
        "If the context does not contain enough information to answer, say so briefly and suggest what topics are covered. "
        "Keep answers concise (2-4 sentences) unless the question needs more detail.\n\n"
        f"Content:\n{context}\n\n"
        f"Question: {question}\n\n"
        "Answer:"
    )
    resp = bedrock.invoke_model(
        modelId="amazon.nova-lite-v1:0",
        contentType="application/json",
        accept="application/json",
        body=json.dumps({
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            "inferenceConfig": {"max_new_tokens": 512, "temperature": 0},
        }),
    )
    body = json.loads(resp["body"].read())
    return body["output"]["message"]["content"][0]["text"].strip()


def lambda_handler(event, context):
    method = (event.get("requestContext", {}).get("http", {}) or {}).get("method", "")
    path = event.get("rawPath", "")
    if method == "GET" and path == "/summary":
        return handle_summary(event)
    if path == "/feedback":
        if method == "POST":
            return handle_feedback_vote(event)
        if method == "GET":
            return handle_feedback_counts(event)
    return handle_search(event)


def handle_summary(event):
    try:
        params = event.get("queryStringParameters") or {}
        slug = (params.get("slug") or "").strip()
        if not slug:
            return _resp(400, {"error": "slug is required"})
        summary = load_summaries().get(slug)
        if not summary:
            return _resp(404, {"error": "no summary for this post"})
        return _resp(200, {
            "overview": summary["overview"],
            "key_detail": summary["key_detail"],
            "takeaway": summary["takeaway"],
        })
    except Exception as e:
        print(f"Error (summary): {e}")
        return _resp(500, {"error": "Internal server error"})


def _cache_key(question):
    """Hash of the normalised question and the index it would be answered from.

    Both halves matter. Normalising means "What is FinOps?" and "what is
    finops" are one entry rather than two. Including the ETag means a cached
    answer belongs to a specific index: the indexer rewrites chunks.json when a
    post is published, the ETag changes, and every answer computed from the old
    index stops matching in the same instant. There is no invalidation step to
    forget, and no window in which a stale answer is served over a fresh index.
    """
    norm = " ".join(question.lower().split())
    sep = chr(10)
    return hashlib.sha256(
        ((_index_etag or "") + sep + norm).encode("utf-8")
    ).hexdigest()


def _cache_get(question):
    """A previous answer, or None. Never raises.

    A cache that can fail the request it was meant to speed up is worse than no
    cache. Every fault here -- table missing, throttled, permissions wrong,
    an item written by an older shape of this code -- has to fall through to
    computing the answer, which always works.
    """
    if not CACHE_TABLE:
        return None
    try:
        item = dynamodb.get_item(
            TableName=CACHE_TABLE,
            Key={"qkey": {"S": _cache_key(question)}},
        ).get("Item")
        if not item:
            return None
        return json.loads(item["payload"]["S"])
    except Exception as e:                                     # noqa: BLE001
        print(f"cache read skipped: {e}")
        return None


def _cache_put(question, payload):
    """Store an answer. Never raises, for the same reason as _cache_get.

    The question is stored alongside the hash purely so the table is readable
    by a human wondering what people ask. It is not part of the key and nothing
    reads it.
    """
    if not CACHE_TABLE:
        return
    try:
        dynamodb.put_item(
            TableName=CACHE_TABLE,
            Item={
                "qkey": {"S": _cache_key(question)},
                "question": {"S": question[:400]},
                "payload": {"S": json.dumps(payload)},
                "expires_at": {"N": str(int(time.time()) + CACHE_TTL_SECONDS)},
            },
        )
    except Exception as e:                                     # noqa: BLE001
        print(f"cache write skipped: {e}")


def handle_search(event):
    try:
        body = json.loads(event.get("body") or "{}")
        question = (body.get("query") or body.get("question") or "").strip()
        if not question:
            return _resp(400, {"error": "question is required"})

        chunks = load_index()

        # Already answered? The key carries the index ETag, so this can only
        # hit on an answer computed from the index that is loaded right now.
        cached = _cache_get(question)
        if cached is not None:
            return _resp(200, cached)

        # Metadata lookups first, in order of how specific they are. Both
        # resolve the post directly and skip embedding the question entirely.
        top_chunks = find_post_by_day_week(question, chunks)

        note = ""
        if not top_chunks:
            top_chunks = find_latest_post(question, chunks)
            if top_chunks:
                # The model has no clock and no publication dates, so without
                # this it answers a recency question by saying it cannot tell
                # which post is recent -- while holding the right one.
                # The first chunk that is actually a dated post. Belt and
                # braces with the ordering in find_latest_post: one of them
                # being right is enough, and the failure mode if neither is --
                # a TypeError surfacing to the reader as a connection error --
                # is bad enough to be worth both.
                named = next((c for c in top_chunks if c.get("post_date")),
                             top_chunks[0])
                note = (
                    'The most recent post matching this question is "%s", '
                    "published %s. Answer about that post."
                    % (named["post_title"], (named.get("post_date") or "")[:10])
                )

        if not top_chunks:
            q_vec = embed(question)
            top_chunks = search(q_vec, chunks)

        answer = ask_claude(question, top_chunks, note)

        # deduplicate sources
        seen = set()
        sources = []
        for c in top_chunks:
            if c["post_url"] not in seen:
                seen.add(c["post_url"])
                sources.append({"title": c["post_title"], "url": c["post_url"]})

        payload = {"answer": answer, "sources": sources}
        _cache_put(question, payload)
        return _resp(200, payload)

    except Exception as e:
        print(f"Error: {e}")
        return _resp(500, {"error": "Internal server error"})


# ── Post feedback ─────────────────────────────────────────────
# Deliberately stores no free text and nothing identifying: a slug, a vote, an
# optional reason drawn from a fixed list, and a timestamp. That is not a
# privacy gesture for its own sake -- it means there is no moderation queue, no
# PII to handle, and nothing an abusive submitter can put on the page. Readers
# with something specific to say get a mailto link in the widget instead, which
# routes the detail to a human without routing it through this table.
VOTES = ("up", "down")
REASONS = ("too-shallow", "too-long", "not-what-i-expected", "something-is-wrong")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,120}$")
# The browser-generated voter id. Fixed-length hex, so a caller cannot use this
# field to write arbitrary keys or unbounded data into the table.
VOTER_RE = re.compile(r"^[0-9a-f]{16,32}$")


def handle_feedback_vote(event):
    try:
        if not FEEDBACK_TABLE:
            return _resp(503, {"error": "feedback is not configured"})
        body = json.loads(event.get("body") or "{}")
        slug = (body.get("slug") or "").strip()
        vote = (body.get("vote") or "").strip()
        reason = (body.get("reason") or "").strip()

        # Validate against fixed sets rather than sanitising. Anything that is
        # not one of the known values is a bug or a probe; either way it should
        # not reach the table.
        if not SLUG_RE.match(slug):
            return _resp(400, {"error": "invalid slug"})
        if vote not in VOTES:
            return _resp(400, {"error": "vote must be up or down"})
        if reason and reason not in REASONS:
            return _resp(400, {"error": "unknown reason"})

        voter = (body.get("voter") or "").strip()
        if not VOTER_RE.match(voter):
            return _resp(400, {"error": "invalid voter"})

        # One row per voter per post, keyed on (slug, voter), so this PutItem
        # overwrites rather than appends. That single fact covers three cases
        # that each used to create a spurious extra vote: changing your mind,
        # picking a reason chip a moment after the thumb, and clicking twice.
        item = {
            "slug": {"S": slug},
            "voter": {"S": voter},
            "vote": {"S": vote},
            # Kept as a plain attribute rather than part of the key. The key
            # answers "who", the attribute answers "when", and only the first
            # of those should decide whether a row is new.
            "voted_at": {"S": datetime.utcnow().isoformat(
                timespec="milliseconds") + "Z"},
        }
        if reason:
            item["reason"] = {"S": reason}

        dynamodb.put_item(TableName=FEEDBACK_TABLE, Item=item)
        # Always mail the vote itself, even though a reason may follow and mail
        # again. Most people never pick a reason, so suppressing this one to
        # avoid the occasional duplicate would silently drop the majority of
        # down-votes -- the opposite of the point.
        notify(slug, vote, reason)
        return _resp(200, {"ok": True})
    except Exception as e:
        print(f"Error (feedback vote): {e}")
        return _resp(500, {"error": "Internal server error"})


def notify(slug, vote, reason):
    """Mail the vote. Never let a failure here cost the vote itself.

    The put_item has already succeeded by the time this runs, so the record is
    safe; a notification that does not go out is an annoyance, while an
    exception raised here would turn a stored vote into a 500 and tell the
    reader their click failed when it did not.
    """
    if not FEEDBACK_TOPIC:
        return
    word = "👍 useful" if vote == "up" else "👎 not useful"
    lines = [
        "%s\n" % word,
        "Post:   %s" % slug,
        "Link:   https://jayanthkatta.com/blog/%s/" % slug,
    ]
    if reason:
        lines.append("Reason: %s" % reason.replace("-", " "))
    try:
        sns.publish(
            TopicArn=FEEDBACK_TOPIC,
            Subject=("Blog feedback: %s" % slug)[:100],
            Message="\n".join(lines),
        )
    except Exception as e:
        print(f"Error (feedback notify): {e}")


def handle_feedback_counts(event):
    """Aggregate counts for one post. Returns totals only, never individual
    votes, so the endpoint cannot be used to reconstruct who said what when."""
    try:
        if not FEEDBACK_TABLE:
            return _resp(503, {"error": "feedback is not configured"})
        params = event.get("queryStringParameters") or {}
        slug = (params.get("slug") or "").strip()
        if not SLUG_RE.match(slug):
            return _resp(400, {"error": "invalid slug"})

        counts = {"up": 0, "down": 0}
        reasons = {}
        kwargs = {
            "TableName": FEEDBACK_TABLE,
            "KeyConditionExpression": "slug = :s",
            "ExpressionAttributeValues": {":s": {"S": slug}},
            "ProjectionExpression": "vote, reason",
        }
        while True:
            page = dynamodb.query(**kwargs)
            for it in page.get("Items", []):
                v = it.get("vote", {}).get("S")
                if v in counts:
                    counts[v] += 1
                r = it.get("reason", {}).get("S")
                if r:
                    reasons[r] = reasons.get(r, 0) + 1
            token = page.get("LastEvaluatedKey")
            if not token:
                break
            kwargs["ExclusiveStartKey"] = token

        return _resp(200, {"slug": slug, "up": counts["up"],
                           "down": counts["down"], "reasons": reasons})
    except Exception as e:
        print(f"Error (feedback counts): {e}")
        return _resp(500, {"error": "Internal server error"})


def _resp(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }
