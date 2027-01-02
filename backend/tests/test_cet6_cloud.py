"""No billing, live credentials, pushes or scheduled actions in these tests."""

import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_cloud as cloud
import cet6_github as gh
from cet6_lesson import MODEL
from test_cet6_acceptance import DAY, snap, with_day
from test_cet6_lesson import fixture
from test_cet6_providers import png


class FakeGit(gh.GitHub):
    def __init__(self):
        super().__init__('fake')
        self.snap = snap()
        self.snap.repo = self
        self.published = []

    def snapshot(self, ref='main'):
        return self.snap

    def current(self):
        return self.snap.head

    def publish(self, base, day, files):
        self.published.append(files)
        return 'b' * 40


class RunTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name)
        self.client = FakeGit()
        self.provider = patch.object(
            cloud.providers, 'generate_text', return_value=(fixture(), {'model': MODEL, 'credits': 1.25})
        )
        self.text = self.provider.start()
        self.paint = patch.object(cloud.providers, 'generate_image', return_value=png())
        self.image = self.paint.start()
        self.addCleanup(patch.stopall)
        patch.object(cloud.shutil, 'which', return_value='/test/cli').start()

    def action(self, step, **kw):
        return cloud.execute(self.client, step, DAY, self.path, **kw)

    def stage(self):
        self.action('text', tencent='fake', confirm_cost=True)
        self.action('image', flare='fake', confirm_cost=True)
        return self.action('review')

    def test_nonbillable_default_and_published_noop(self):
        original = self.action('check')
        self.assertEqual(original['state'], 'ready')
        self.assertEqual(list(self.path.iterdir()), [])
        self.client.snap = with_day(snap())
        self.client.snap.repo = self.client
        for action in ('text', 'image', 'review', 'publish'):
            result = self.action(action, tencent='fake', flare='fake', confirm_cost=True)
            self.assertTrue(result['skipped'])
        self.assertFalse(self.client.published)
        self.text.assert_not_called()
        self.image.assert_not_called()

    def test_pinned_replay_never_uses_moving_main(self):
        old = snap()
        new = with_day(old)

        def lookup(ref='main'):
            return {old.head: old, new.head: new}[ref]

        with patch.object(self.client, 'snapshot', side_effect=lookup):
            result = self.action('replay', base=old.head, head=new.head)
            self.assertTrue(result['semantic_match'])
        with self.assertRaises(ValueError):
            self.action('text', head=new.head, tencent='fake', confirm_cost=True)
        self.text.assert_not_called()

    def test_probe_is_not_repeated_or_forwarded_to_image(self):
        self.text.return_value = ({'ok': True}, {'model': MODEL, 'credits': 0.12})
        for _ in range(2):
            result = self.action('probe', tencent='fake', confirm_cost=True)
            self.assertEqual(result['credits'], 0.12)
        self.text.assert_called_once()
        self.image.assert_not_called()
        self.assertFalse((self.path / DAY / 'draft.json').exists())

    def test_review_file_replaced_after_approval(self):
        result = self.stage()
        target = self.path / DAY / 'review' / gh.lesson_path(DAY)
        target.write_bytes(target.read_bytes() + b'not reviewed')
        with self.assertRaises(ValueError):
            self.action('publish', approve=result['digest'])
        self.assertFalse(self.client.published)

    def test_payload_change_stops_before_image(self):
        self.action('text', tencent='fake', confirm_cost=True)
        self.client.snap.files[gh.VOCAB] = '4' * 40
        with self.assertRaises(ValueError):
            self.action('image', flare='fixture', confirm_cost=True)
        self.image.assert_not_called()

    def test_complete_flow_and_no_double_charges(self):
        r = self.stage()
        self.assertEqual(r['issue'], 2)
        self.assertEqual(r['count'], 40)
        self.assertEqual(r['credits'], 1.25)
        self.assertEqual(self.stage()['digest'], r['digest'])
        self.text.assert_called_once()
        self.image.assert_called_once()
        with self.assertRaises(ValueError):
            self.action('publish', approve='bad')
        self.assertFalse(self.client.published)
        self.action('publish', approve=r['digest'])
        self.assertEqual(len(self.client.published), 1)
        files = self.client.published[0]
        self.assertEqual(len(files), 4)
        self.assertIn(gh.lesson_path(DAY), files)
        self.assertIn('场景记忆图'.encode(), files[gh.REVIEW])
        with self.assertRaises(RuntimeError):
            self.action('publish', approve=r['digest'])
        self.assertEqual(len(self.client.published), 1)

    def test_failure_after_submission_cannot_retry(self):
        self.text.side_effect = RuntimeError('partial response')
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.action('text', tencent='fake', confirm_cost=True)
        self.text.assert_called_once()
        self.image.assert_not_called()

    def test_explicit_approval_and_preflight_needed(self):
        for kwargs in ({}, {'confirm_cost': True}, {'tencent': 'fake'}):
            with self.assertRaises((ValueError, RuntimeError)):
                self.action('text', **kwargs)
        self.text.assert_not_called()
        self.action('text', tencent='fake', confirm_cost=True)
        with self.assertRaises((ValueError, RuntimeError)):
            self.action('image', flare='fake')
        self.image.assert_not_called()

    def test_unknown_credit_blocks_other_costs(self):
        self.text.return_value = (fixture(), {'model': MODEL, 'credits': None})
        result = self.action('text', tencent='fake', confirm_cost=True)
        self.assertIsNone(result['credits'])
        with self.assertRaises(ValueError):
            self.action('image', flare='fake', confirm_cost=True)
        self.image.assert_not_called()

    def test_flare_timeout_blocked_and_text_kept(self):
        self.action('text', tencent='fake', confirm_cost=True)
        self.image.side_effect = RuntimeError('unknown')
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.action('image', flare='fake', confirm_cost=True)
        self.image.assert_called_once()
        self.assertTrue((self.path / DAY / 'draft.json').is_file())
        self.assertFalse(self.client.published)

    def test_changed_input_invalidates_review(self):
        approved = self.stage()['digest']
        path = self.path / DAY / 'draft.json'
        path.write_bytes(path.read_bytes().replace(b'candidate a', b'candidate z'))
        with self.assertRaises(ValueError):
            self.action('publish', approve=approved)
        self.assertFalse(self.client.published)

    def test_lock_excludes_second_operator(self):
        with cloud.day_lock(self.path, DAY):
            with self.assertRaises(RuntimeError):
                self.action('text', tencent='fake', confirm_cost=True)
        self.text.assert_not_called()

    def test_remote_changed_before_paid_call(self):
        with patch.object(self.client, 'current', return_value='b' * 40):
            with self.assertRaises(ValueError):
                self.action('text', tencent='fake', confirm_cost=True)
        self.text.assert_not_called()

    def test_bad_model_data_never_triggers_image(self):
        draft = copy.deepcopy(fixture())
        draft['words'].pop()
        self.text.return_value = (draft, {'model': MODEL, 'credits': 1.2})
        with self.assertRaises(ValueError):
            self.action('text', tencent='fake', confirm_cost=True)
        self.image.assert_not_called()
        self.assertFalse(self.client.published)


if __name__ == '__main__':
    unittest.main()
