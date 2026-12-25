"""fetch_failures must recover the real reason behind 'no cache output' and put each failure in the class that says what to do."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import fetch_failures as ff  # noqa: E402

PENDING = """# Format:     --- blocks
---
query:     A
doi:     10.1093/poq/nfab018
url:     https://doi.org/10.1093/poq/nfab018
status:     failed
failure:     no cache output
---
query:     B
url:     https://phabricator.wikimedia.org/T12345
status:     failed
failure:     no cache output
---
query:     C
status:     failed
failure:     no doi or url
---
query:     D
url:     https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1/
status:     failed
failure:     no cache output
---
query:     E
url:     https://example.org/never-logged
status:     failed
failure:     no cache output
---
query:     F
url:     https://web.archive.org/web/2020/https://x.org/a
status:     failed
failure:     no cache output
---
query:     G
doi:     10.1/ok
status:     collected
"""
ERRORS = """
---
query:     "A"
url:       https://doi.org/10.1093/poq/nfab018
status:    failed
failure:   HTTP Error 403: Forbidden
---
query:     "B"
url:       https://phabricator.wikimedia.org/T12345
status:    failed
failure:   Expecting value: line 1 column 1 (char 0)
---
query:     "D"
url:       https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1/
status:    failed
failure:   blocked by robots.txt: https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1/
---
query:     "F"
url:       https://web.archive.org/web/2020/https://x.org/a
status:    failed
failure:   blocked by robots.txt: https://web.archive.org/web/2020/https://x.org/a
"""


class FetchFailures(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.p, self.e = os.path.join(d, 'pending.txt'), os.path.join(d, 'fetch_errors.txt')
        open(self.p, 'w').write(PENDING)
        open(self.e, 'w').write(ERRORS)
        self.fs = ff.failures(self.p, self.e)

    def test_no_cache_output_resolved_from_fetch_errors(self):
        f = self.fs['10.1093/poq/nfab018']
        self.assertEqual(f.reason, 'HTTP Error 403: Forbidden')
        self.assertEqual(f.klass, 'publisher-403')

    def test_without_fetch_errors_it_stays_unexplained(self):
        fs = ff.failures(self.p, None)
        self.assertEqual(fs['10.1093/poq/nfab018'].klass, 'unexplained')

    def test_wikimedia_non_wiki_host_is_a_misroute_not_a_retry(self):
        self.assertEqual(self.fs['https://phabricator.wikimedia.org/T12345'].klass, 'wikimedia-misroute')
        self.assertEqual(ff.classify('HTTP Error 404: Not Found', 'https://diff.wikimedia.org/2020/x'), 'wikimedia-misroute')
        self.assertEqual(ff.classify('HTTP Error 404: Not Found', 'https://en.wikipedia.org/wiki/X'), '404')

    def test_robots_classes(self):
        self.assertEqual(self.fs['https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1'].klass, 'robots')
        self.assertEqual(self.fs['https://web.archive.org/web/2020/https://x.org/a'].klass, 'robots-archive')

    def test_no_id_and_unmatched(self):
        self.assertIn('C', ''.join(self.fs))  # keyed by query when there is no DOI or URL
        self.assertEqual([f.klass for k, f in self.fs.items() if k == 'C'], ['no-id'])
        self.assertEqual(self.fs['https://example.org/never-logged'].klass, 'unexplained')

    def test_collected_blocks_are_ignored(self):
        self.assertNotIn('10.1/ok', self.fs)

    def test_transient_and_other_classes(self):
        self.assertEqual(ff.classify("HTTPSConnectionPool: Max retries exceeded (SSLError)", 'https://x.org'), 'transient')
        self.assertEqual(ff.classify('HTTP Error 503: Service Unavailable', 'https://x.org'), 'transient')
        self.assertEqual(ff.classify('HTTP Error 429: Too Many Requests', 'https://x.org'), 'rate-limit')
        self.assertEqual(ff.classify('cannot find root object in pdf', 'https://x.org'), 'bad-pdf')
        self.assertEqual(ff.classify('HTTP Error 403: Forbidden', 'https://example.gov/a'), '403')
        self.assertEqual(ff.classify('empty extraction (all stages returned no text)', 'https://x.org'), 'empty-text')
        self.assertEqual(ff.classify('collect hung >40 min on 2026-12-15', 'https://doi.org/10.1/x'), 'transient')
        self.assertEqual(ff.classify('something new', 'https://x.org'), 'other')

    def test_every_class_has_an_action(self):
        for f in self.fs.values():
            self.assertTrue(f.action)

    def test_cli_writes_tsv_and_report(self):
        out = os.path.join(os.path.dirname(self.p), 'f.tsv')
        self.assertEqual(ff.main(['--pending', self.p, '--errors', self.e, '--tsv', out]), 0)
        rows = open(out).read().splitlines()
        self.assertEqual(rows[0].split('\t')[:2], ['key', 'class'])
        self.assertEqual(len(rows), 1 + len(self.fs))
        self.assertEqual(ff.main(['--pending', self.p + '.missing']), 2)


if __name__ == '__main__':
    unittest.main()
