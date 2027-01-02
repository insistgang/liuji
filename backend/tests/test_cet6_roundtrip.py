"""Run the foreground migration against a disposable Git object store and synthetic providers."""

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_acceptance as checks
import cet6_cloud as cloud
import cet6_github as gh
import cet6_indices as indices
import cet6_lesson as lesson
import export_frontend_daily_words as site
from test_cet6_acceptance import snap
from test_cet6_indices import fixtures
from test_cet6_indices import lesson as fixture_markdown
from test_cet6_lesson import DAY, fixture
from test_cet6_providers import png


class ObjectStore(gh.GitHub):
    """Implement the tested Git data operations locally. No remote URLs or user identity."""

    def __init__(self, root):
        super().__init__('offline-fixture')
        self.path = root
        self.git('init', '--bare', '-b', 'main', '.')
        initial = snap()
        history, _ = indices.read_history(
            initial.read(gh.INDEX).decode(), initial.read(gh.REVIEW).decode()
        )
        _, _, words = fixtures()
        for row, w in zip(words, history['2026-12-31']):
            row['word'] = w
        files = {
            **initial.cache,
            gh.lesson_path('2026-12-31'): fixture_markdown(words, '2026-12-31', 1).encode(),
            gh.image_path('example.png'): png(),
            'unrelated.txt': b'do not change\n',
        }
        for name, data in files.items():
            self.index_blob(name, self.git('hash-object', '-w', '--stdin', data=data).strip().decode())
        tree = self.git('write-tree').decode().strip()
        commit = self.git('commit-tree', tree, '-m', 'isolated fixture').decode().strip()
        self.git('update-ref', 'refs/heads/main', commit)
        self.base = commit

    def git(self, *args, data=None):
        env = dict(
            HOME=str(self.path),
            PATH=os.environ['PATH'],
            GIT_CONFIG_NOSYSTEM='1',
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT='0',
            GIT_AUTHOR_NAME='Test',
            GIT_AUTHOR_EMAIL='test@example.invalid',
            GIT_COMMITTER_NAME='Test',
            GIT_COMMITTER_EMAIL='test@example.invalid',
        )
        return subprocess.run(
            ['git', *args], cwd=self.path, input=data, check=True, capture_output=True, env=env
        ).stdout

    def index_blob(self, path, sha):
        self.git('update-index', '--add', '--cacheinfo', '100644', sha, path)

    def request(self, method, path, body=None, *, raw=False):
        if method == 'GET' and path.startswith('commits/'):
            commit = self.git('rev-parse', path.split('/')[-1]).decode().strip()
            return dict(
                sha=commit,
                commit=dict(tree=dict(sha=self.git('rev-parse', commit + '^{tree}').decode().strip())),
            )
        if method == 'GET' and path.startswith('git/trees/'):
            tree = path.split('/')[-1].split('?')[0]
            entries = []
            for item in self.git('ls-tree', '-rz', tree).decode().strip('\0').split('\0'):
                meta, name = item.split('\t')
                mode, typ, sha = meta.split()
                entries.append(dict(path=name, mode=mode, type=typ, sha=sha))
            return dict(tree=entries, sha=tree, truncated=False)
        if method == 'GET' and path.startswith('git/blobs/'):
            return self.git('cat-file', 'blob', path.split('/')[-1])
        if method == 'POST' and path == 'git/blobs':
            obj = base64.b64decode(body['content'], validate=True)
            return dict(sha=self.git('hash-object', '-w', '--stdin', data=obj).decode().strip())
        if method == 'POST' and path == 'git/trees':
            self.git('read-tree', body['base_tree'])
            for item in body['tree']:
                self.index_blob(item['path'], item['sha'])
            return dict(sha=self.git('write-tree').decode().strip())
        if method == 'POST' and path == 'git/commits':
            return dict(
                sha=self.git('commit-tree', body['tree'], '-p', body['parents'][0], '-m', body['message'])
                .decode()
                .strip()
            )
        if method == 'PATCH' and path == 'git/refs/heads/main' and body['force'] is False:
            new = body['sha']
            self.git('merge-base', '--is-ancestor', 'main', new)
            self.git('update-ref', 'refs/heads/main', new, self.base)
            return dict(object=dict(sha=new))
        raise AssertionError('unexpected operation in fixture')


class RoundTrip(unittest.TestCase):
    def test_two_publications_produce_one_commit_and_one_charge_each(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            store = root / 'object-store'
            store.mkdir()
            api = ObjectStore(store)
            state = root / 'state'

            def step(name, **opts):
                return cloud.execute(api, name, DAY, state, **opts)

            with (
                patch.object(
                    cloud.providers,
                    'generate_text',
                    return_value=(fixture(), dict(credits=0.25, model=lesson.MODEL)),
                ) as writer,
                patch.object(cloud.providers, 'generate_image', return_value=png()) as image,
                patch.object(cloud.shutil, 'which', return_value='not-a-real-cli'),
            ):
                step('text', tencent='offline', confirm_cost=True)
                step('image', flare='offline', confirm_cost=True)
                reviewed = step('review')
                result = step('publish', approve=reviewed['digest'])
                self.assertEqual(api.current(), result['commit'])
                self.assertTrue(step('publish', approve=reviewed['digest'])['skipped'])
                self.assertTrue(step('text', tencent='offline', confirm_cost=True)['skipped'])
                self.assertTrue(step('image', flare='offline', confirm_cost=True)['skipped'])
                writer.assert_called_once()
                image.assert_called_once()
            self.assertEqual(api.git('rev-list', '--count', 'HEAD').strip(), b'2')
            self.assertEqual(api.git('show', 'HEAD:unrelated.txt'), b'do not change\n')
            changes = (
                api.git('diff', '--name-only', '-z', api.base, 'HEAD').decode().strip('\0').split('\0')
            )
            self.assertEqual(len(changes), 4)
            for path in changes:
                self.assertTrue(path.startswith(gh.SOURCE))
            snap2 = api.snapshot()
            tree = root / 'checkout'
            for path in snap2.files:
                file = tree / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(snap2.read(path))
            public = tree / 'frontend/public'
            with (
                patch.multiple(site, PROJECT=tree, SOURCE=tree / gh.SOURCE, PUBLIC=public),
                redirect_stdout(StringIO()),
            ):
                site.main()
            with patch.object(checks, 'fetch_site', side_effect=lambda f: (public / f).read_bytes()):
                verified = step('verify')
            self.assertTrue(verified['png_verified'])
            self.assertTrue(verified['markdown_verified'])
            self.assertEqual(verified['total'], 40)
            self.assertEqual(verified['count'], 2)
            self.assertEqual(verified['matched'], DAY)
            self.assertFalse(api.git('remote').strip())
            offline = gh.Checkout(store)
            replayed = cloud.execute(offline, 'replay', DAY, base=api.base, head=result['commit'])
            self.assertEqual(replayed['count'], 40)
            self.assertTrue(replayed['semantic_match'])
            with self.assertRaises(ValueError):
                offline.request('POST', 'git/commits', {})


if __name__ == '__main__':
    unittest.main()
