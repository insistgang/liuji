"""GitHub contract tests. Never connects to a real repository."""

import base64
import gzip
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_github as gh

DAY = '2027-01-01'
HEAD = '1' * 40
TREE = '2' * 40
NEW = '3' * 40
NT = '4' * 40
PNG = 'gpt-image-2.5-flare-20270101-0123456789ab.png'


def changes():
    return {
        gh.INDEX: b'index2',
        gh.REVIEW: b'review2',
        gh.lesson_path(DAY): b'lesson',
        gh.image_path(PNG): b'example',
    }


class Repo(gh.GitHub):
    def __init__(self):
        super().__init__('fake-test-value')
        self.calls = []
        self.head = HEAD
        self.truncated = False
        self.changed = False
        self.lose_ack = False
        self.contents = {gh.INDEX: b'index1', gh.REVIEW: b'review1', gh.VOCAB: b'[]'}

    def request(self, method, path, body=None, *, raw=False):
        self.calls.append((method, path, body))
        if path.startswith('commits/'):
            if self.changed:
                self.head = '9' * 40
            return {'sha': self.head, 'commit': {'tree': {'sha': TREE}}}
        if path.startswith('git/trees/') and method == 'GET':
            return {
                'sha': TREE,
                'truncated': self.truncated,
                'tree': [
                    dict(path=k, sha=gh.blob_id(v), mode='100644', type='blob')
                    for k, v in self.contents.items()
                ],
            }
        if method == 'GET' and path.startswith('git/blobs/'):
            return next(v for v in self.contents.values() if gh.blob_id(v) == path.split('/')[-1])
        if method == 'POST' and path == 'git/blobs':
            self.assert_encoding = body['encoding']
            return {'sha': gh.blob_id(base64.b64decode(body['content'], validate=True))}
        if method == 'POST' and path == 'git/trees':
            return {'sha': NT}
        if method == 'POST' and path == 'git/commits':
            return {'sha': NEW}
        if method == 'PATCH' and path == 'git/refs/heads/main':
            self.head = NEW
            if self.lose_ack:
                raise RuntimeError('response not received')
            return {'object': {'sha': NEW}}
        raise AssertionError((method, path))


class GitHubTests(unittest.TestCase):
    def test_read_limit_is_not_a_missing_file(self):
        from urllib.error import HTTPError

        with patch.object(gh.urllib.request, 'build_opener') as op:
            op.return_value.open.side_effect = HTTPError(
                gh.API, 403, 'Forbidden', {'X-RateLimit-Remaining': '0'}, None
            )
            with self.assertRaisesRegex(RuntimeError, '额度'):
                gh.GitHub().snapshot()
            self.assertEqual(op.return_value.open.call_count, 1)

    def test_maximum_applies_to_decompressed_size_too(self):
        from urllib.request import Request

        req = Request('https://example.invalid/')
        data = b'a' * 1024

        def response():
            obj = io.BytesIO(gzip.compress(data))
            obj.headers = {'Content-Encoding': 'gzip'}
            return obj

        with patch.object(gh.urllib.request, 'build_opener') as op:
            op.return_value.open.side_effect = [response(), response()]
            self.assertEqual(gh.transfer(req, limit=1024), data)
            with self.assertRaises(RuntimeError):
                gh.transfer(req, limit=200)

    def test_get_snapshot_and_read_only(self):
        r = Repo()
        snap = r.snapshot()
        self.assertEqual(snap.head, HEAD)
        self.assertEqual(snap.tree, TREE)
        self.assertEqual(snap.read(gh.INDEX), b'index1')
        self.assertTrue(all(m == 'GET' for m, _, _ in r.calls))
        with self.assertRaises(ValueError):
            snap.read('not/a/path')

    def test_incomplete_tree_rejected(self):
        r = Repo()
        r.truncated = True
        with self.assertRaises(ValueError):
            r.snapshot()

    def test_blob_integrity(self):
        r = Repo()
        s = r.snapshot()
        with patch.object(r, 'request', return_value=b'corrupt'):
            with self.assertRaises(ValueError):
                s.read(gh.REVIEW)

    def test_single_atomic_ref_change(self):
        r = Repo()
        self.assertEqual(r.publish(r.snapshot(), DAY, changes()), NEW)
        patches = [b for m, p, b in r.calls if m == 'PATCH']
        self.assertEqual(patches, [dict(sha=NEW, force=False)])
        tree = next(b for m, p, b in r.calls if p == 'git/trees' and m == 'POST')
        self.assertEqual(tree['base_tree'], TREE)
        self.assertEqual(set(v['path'] for v in tree['tree']), set(changes()))
        self.assertEqual([b['parents'] for m, p, b in r.calls if p == 'git/commits'], [[HEAD]])

    def test_race_and_wrong_scope_never_write(self):
        for mode in ('changed', 'wrong', 'overlap', 'missing', 'replay', 'token', 'empty'):
            with self.subTest(mode=mode):
                r = Repo()
                if mode == 'overlap':
                    r.contents[gh.lesson_path(DAY)] = b'old'
                snap = r.snapshot()
                payload = changes()
                if mode == 'changed':
                    r.changed = True
                if mode == 'wrong':
                    payload['.github/workflows/deploy-pages.yml'] = b'bad'
                if mode == 'missing':
                    del payload[gh.INDEX]
                if mode == 'replay':
                    payload[gh.image_path(PNG.replace('20270101', '20261001'))] = payload.pop(
                        gh.image_path(PNG)
                    )
                if mode == 'token':
                    r.token = None
                if mode == 'empty':
                    payload[gh.REVIEW] = b''
                with self.assertRaises((ValueError, RuntimeError)):
                    r.publish(snap, DAY, payload)
                self.assertTrue(all(m == 'GET' for m, p, b in r.calls))

    def test_lost_ack_reconciled_without_second_write(self):
        r = Repo()
        r.lose_ack = True
        self.assertEqual(r.publish(r.snapshot(), DAY, changes()), NEW)
        self.assertEqual(sum(m == 'PATCH' for m, p, b in r.calls), 1)

    def test_wrong_revision_and_invalid_dates(self):
        r = Repo()
        with self.assertRaises(ValueError):
            r.snapshot('tag/unsafe')
        with self.assertRaises(ValueError):
            gh.lesson_path('2026-01-01/..')
        with self.assertRaises(ValueError):
            gh.image_path('../a.png')
        self.assertEqual(r.calls, [])


if __name__ == '__main__':
    unittest.main()
