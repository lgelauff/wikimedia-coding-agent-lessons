#!/usr/bin/env python3
"""Say WHY a research-vault collect failed, by class and host, so failures are fixed instead of retried.

The vault's `ingest.py --collect` runs source-collection's fetch for each pending block. When fetch
logs its error and exits 0 without a cache file, the vault block only says `failure: no cache output`
(435 of 507 failed blocks on 2026-12-25). The real reason is in source-collection's own log,
`fetch_errors.txt` (same block format, keyed by URL). This script joins the two and classifies.

Read-only: it never edits pending.txt, fetch_errors.txt or anything else.

usage:
  fetch_failures.py [--pending PATH] [--errors PATH] [--tsv OUT] [--since YYYY-MM-DD]
    --pending  vault inbox/pending.txt   (default ~/Documents/GitHub/research-vault/inbox/pending.txt)
    --errors   source-collection fetch_errors.txt
               (default ~/Documents/GitHub/wikimedia-analysis/source-collection/fetch_errors.txt)
    --tsv      also write one row per failed vault block: key, class, host, reason, action
Exit: 0 report written; 2 a file is missing.

Library use (e.g. the paper wish list): `failures(pending, errors)` -> {key: Failure}; key is the
lower-case DOI when the block has one, else the URL without trailing slash.
"""
from __future__ import annotations

import argparse
import collections
import os
import re
import sys
import urllib.parse
from typing import NamedTuple

DEFAULT_PENDING = os.path.expanduser('~/Documents/GitHub/research-vault/inbox/pending.txt')
DEFAULT_ERRORS = os.path.expanduser('~/Documents/GitHub/wikimedia-analysis/source-collection/fetch_errors.txt')

# Hosts that are Wikimedia-owned but are NOT MediaWiki wikis: source-collection's `is_wikimedia`
# sends them to the MediaWiki Action API, which answers 404 or a non-JSON page.
NON_MW_WIKIMEDIA = ('phabricator.wikimedia.org', 'diff.wikimedia.org', 'dumps.wikimedia.org',
                    'analytics.wikimedia.org', 'doc.wikimedia.org', 'gerrit.wikimedia.org',
                    'stats.wikimedia.org', 'grafana.wikimedia.org', 'lists.wikimedia.org',
                    'techblog.wikimedia.org', 'wikimediafoundation.org')

# class -> what to do next. Order of CLASSES is the match order.
ACTION = {
    'no-id': 'add a DOI or URL to the request; nothing can be fetched without one',
    'wikimedia-misroute': 'not a wiki: source-collection sent it to the MediaWiki API (is_wikimedia too broad); '
                          'use Conduit for Phabricator, the Internet Archive or a by-hand save for the rest; do not retry as is',
    'robots-archive': 'robots check refused an Internet Archive capture URL; report it, do not retry or bypass',
    'robots': "host's robots.txt disallows the page: Internet Archive capture (web.archive.org/web/<ts>id_/<url>) or by hand; never bypass",
    'publisher-403': 'publisher blocks scripts: an open copy elsewhere (repository, author page, arXiv) or a browser/library download',
    '403': 'host refuses scripts: Internet Archive capture, an open copy elsewhere, or by hand',
    '404': 'URL is dead or wrong: correct the URL or use an Internet Archive capture',
    'paywall': 'needs library access',
    'rate-limit': 'transient: retry once on a later night, after Retry-After',
    'transient': 'network or server trouble: retry once on a later night',
    'bad-pdf': 'the file fetched is not a readable PDF: fetch again from another copy or by hand',
    'no-archive-copy': 'no capture exists: by hand, or ask for a Save Page Now capture',
    'empty-text': 'every stage returned no text (script-rendered page or image PDF): by hand, or OCR the PDF',
    'unexplained': 'source-collection gave no reason: read its run output (ingest.py --collect) for this block',
    'other': 'read the reason; classify it here if it recurs',
}
PUBLISHER_HOSTS = ('doi.org', 'dl.acm.org', 'academic.oup.com', 'www.tandfonline.com', 'onlinelibrary.wiley.com',
                   'journals.sagepub.com', 'www.sciencedirect.com', 'link.springer.com', 'www.science.org',
                   'pubs.aeaweb.org', 'www.cambridge.org', 'www.jstor.org', 'papers.ssrn.com', 'ieeexplore.ieee.org',
                   'www.nature.com', 'journals.uchicago.edu', 'muse.jhu.edu', 'www.emerald.com')


class Failure(NamedTuple):
    key: str
    klass: str
    host: str
    reason: str
    action: str


def parse_blocks(path: str) -> list[dict]:
    """`---`-separated `key: value` blocks (vault pending.txt and source-collection fetch_errors.txt share it)."""
    out, cur = [], None
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            s = line.rstrip('\n')
            if s.strip() == '---':
                if cur: out.append(cur)
                cur = {}
                continue
            if s.startswith('#'):
                continue
            m = re.match(r'^([a-z_]+):\s*(.*)$', s)
            if m:
                if cur is None: cur = {}
                cur.setdefault(m.group(1), m.group(2).strip().strip('"'))
    if cur: out.append(cur)
    return out


def host_of(url: str | None) -> str:
    return (urllib.parse.urlsplit(url).hostname or '').lower() if url else ''


def classify(reason: str | None, url: str | None = None) -> str:
    r = (reason or '').lower()
    h = host_of(url)
    if r.startswith('no doi or url'):
        return 'no-id'
    if h in NON_MW_WIKIMEDIA and (re.search(r'\b404\b|expecting value|json', r)):
        return 'wikimedia-misroute'
    if 'robots' in r:
        return 'robots-archive' if h in ('web.archive.org', 'archive.org') else 'robots'
    if re.search(r'\b403\b|forbidden', r):
        return 'publisher-403' if h in PUBLISHER_HOSTS else '403'
    if re.search(r'\b404\b|not found|\b410\b', r):
        return '404'
    if re.search(r'\b401\b|paywall|subscri|login required', r):
        return 'paywall'
    if re.search(r'\b429\b|too many requests|rate.?limit', r):
        return 'rate-limit'
    if re.search(r'\b5\d\d\b|timed? ?out|timeout|ssl|connection|nodename|resolve|broken pipe|max retries|\bhung\b', r):
        return 'transient'
    if re.search(r'root object|elementary object|not a pdf|pdf', r):
        return 'bad-pdf'
    if re.search(r'no (snapshot|archive|capture)|not archived', r):
        return 'no-archive-copy'
    if re.search(r'empty extraction|no text', r):
        return 'empty-text'
    if r in ('no cache output', 'nonzero exit, no output', ''):
        return 'unexplained'
    return 'other'


def _key(doi: str | None, url: str | None) -> str:
    return doi.strip().lower() if doi else (url or '').strip().rstrip('/')


def failures(pending: str, errors: str | None = None) -> dict[str, Failure]:
    """One Failure per failed vault block (latest wins), with 'no cache output' resolved from fetch_errors.txt."""
    by_url: dict[str, dict] = {}
    if errors and os.path.exists(errors):
        for e in parse_blocks(errors):
            if e.get('url'):
                by_url[e['url'].rstrip('/')] = e          # later blocks overwrite: newest reason wins
    out: dict[str, Failure] = {}
    for b in parse_blocks(pending):
        if not (b.get('status') or '').startswith('failed'):
            continue
        doi, url = b.get('doi'), b.get('url')
        reason = b.get('failure') or (b.get('status') or '')[len('failed'):].strip(' ()')
        tried = (url or ('https://doi.org/' + doi if doi else '')).rstrip('/')
        if reason in ('no cache output', '') and tried in by_url:
            reason = by_url[tried].get('failure') or reason
        k = classify(reason, tried)
        out[_key(doi, url) or b.get('query', '')[:80]] = Failure(_key(doi, url), k, host_of(tried) or '(none)', reason[:200], ACTION[k])
    return out


def report(fs: dict[str, Failure]) -> str:
    cls = collections.Counter(f.klass for f in fs.values())
    lines = ['failed vault blocks: %d (distinct keys)' % len(fs), '', 'by class:']
    lines += ['  %4d  %-18s %s' % (n, k, ACTION[k]) for k, n in cls.most_common()]
    lines += ['', 'class x host (top 25):']
    lines += ['  %4d  %-18s %s' % (n, k[0], k[1]) for k, n in collections.Counter((f.klass, f.host) for f in fs.values()).most_common(25)]
    return '\n'.join(lines) + '\n'


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--pending', default=DEFAULT_PENDING)
    ap.add_argument('--errors', default=DEFAULT_ERRORS)
    ap.add_argument('--tsv')
    a = ap.parse_args(argv)
    if not os.path.exists(a.pending):
        print('missing: %s' % a.pending, file=sys.stderr); return 2
    if not os.path.exists(a.errors):
        print('note: %s not found; "no cache output" stays unexplained' % a.errors, file=sys.stderr)
    fs = failures(a.pending, a.errors)
    sys.stdout.write(report(fs))
    if a.tsv:
        with open(a.tsv + '.tmp', 'w', encoding='utf-8') as fh:
            fh.write('key\tclass\thost\treason\taction\n')
            for f in fs.values():
                fh.write('\t'.join(x.replace('\t', ' ') for x in (f.key, f.klass, f.host, f.reason, f.action)) + '\n')
        os.replace(a.tsv + '.tmp', a.tsv)
    return 0


if __name__ == '__main__':
    sys.exit(main())
