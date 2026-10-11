#!/usr/bin/env python3
"""Lightweight, stdlib-only text signal for Case Subject/Description.

This is the *quantitative* half of trending-topic detection: tokenize, drop
stopwords, count unigrams + bigrams per day, and score each term by how much its
per-case rate rose from the prior day to the most recent day. It is deliberately
dumb — it finds rising words and phrases, not meaning. The orchestrator emits the
raw case text alongside these terms so the skill's caller (Claude) can do the
real, semantic topic classification; the terms here are only a starting hint.
"""

import re
from collections import Counter

# Common English + support-ticket boilerplate. Note: words like "error",
# "fail/failed", "login", "payment" are intentionally NOT here — they are real
# topic signal. We only strip glue words and generic ticket noise.
STOPWORDS = set('''
a an the and or but if then else for to of in on at by with from into out up down
over under again further once here there all any both each few more most other some
such only own same so than too very s t can will just don dont should now
is are was were be been being am do does did doing have has had having this that these
those i you he she it we they me him her us them my your yours his its our ours their
as not no yes could would shall may might must please thanks thank hi hello hey
team regards best kind get got getting need needs needed want wanted im ive id youre
like also able unable still able trying tried use using used see seen know let know
case cases issue issues problem problems ticket tickets request requests help support
customer customers account accounts number numbers email phone call called calling
'''.split())

TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9'+\-]+")


def tokens(text):
    if not text:
        return []
    out = []
    for raw in TOKEN.findall(text):
        w = raw.lower().strip("'-")
        if len(w) > 2 and w not in STOPWORDS:
            out.append(w)
    return out


def terms(text, bigrams=True):
    """Unigrams plus adjacent bigrams (bigrams catch phrases like 'login failed')."""
    toks = tokens(text)
    out = list(toks)
    if bigrams:
        out += [f"{a} {b}" for a, b in zip(toks, toks[1:])]
    return out


def _counts(texts):
    c = Counter()
    for t in texts:
        c.update(terms(t))
    return c


def trending(recent_texts, prior_texts, top=15, min_count=2):
    """Score terms by the rise in per-case rate from prior day to recent day.

    recent_texts / prior_texts: list of strings (one combined Subject+Description
    per case). Returns rows (term, recent_count, prior_count, delta_rate, is_new).
    """
    rn, pn = len(recent_texts), len(prior_texts)
    rc, pc = _counts(recent_texts), _counts(prior_texts)
    rows = []
    for term, rcount in rc.items():
        if rcount < min_count:
            continue
        pcount = pc.get(term, 0)
        rrate = rcount / rn if rn else 0.0
        prate = pcount / pn if pn else 0.0
        rows.append((term, rcount, pcount, rrate - prate, pcount == 0))
    rows.sort(key=lambda r: (r[3], r[1]), reverse=True)
    return rows[:top]
