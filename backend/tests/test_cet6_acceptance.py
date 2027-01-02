import copy
import json
import sys
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_acceptance as accept
import cet6_github as gh
import cet6_indices as idx
import cet6_lesson as lesson
from test_cet6_indices import fixtures
from test_cet6_lesson import DAY, WORDS, fixture
from test_cet6_providers import png


def snap():
    index, review, _ = fixtures()
    files = {
        gh.INDEX: index.encode(),
        gh.REVIEW: review.encode(),
        gh.lesson_path('2026-12-31'): b'old',
        gh.VOCAB: json.dumps([dict(word=w, tags='中频') for w in WORDS]).encode(),
    }
    return gh.Snapshot(None, '1' * 40, '2' * 40, {k: gh.blob_id(v) for k, v in files.items()}, files)


def with_day(s):
    img = png()
    name = 'gpt-image-2.5-flare-20270101-' + sha256(img).hexdigest()[:12] + '.png'
    md, words = lesson.render(fixture(), DAY, 2, name, 20)
    index, review = idx.add_lesson(
        s.read(gh.INDEX).decode(), s.read(gh.REVIEW).decode(), day=DAY, lesson_md=md, words=words
    )
    files = {
        **s.cache,
        gh.INDEX: index.encode(),
        gh.REVIEW: review.encode(),
        gh.lesson_path(DAY): md.encode(),
        gh.image_path(name): img,
    }
    return gh.Snapshot(None, 'a' * 40, 'b' * 40, {k: gh.blob_id(v) for k, v in files.items()}, files)


class AcceptTests(unittest.TestCase):
    def test_ready_consistent_and_backdated(self):
        b = accept.Book(snap())
        self.assertEqual(b.status(DAY), 'ready')
        self.assertEqual(b.issue, 1)
        self.assertEqual(set(b.pool(DAY)), set(WORDS))
        with self.assertRaises(ValueError):
            b.status('2026-12-23')
        s = with_day(snap())
        self.assertEqual(accept.Book(s).status(DAY), 'in_repository')
        self.assertEqual(accept.Book(s).issue, 2)

    def test_partial_and_dangling_state(self):
        for fn in [gh.lesson_path(DAY), '每日英语单词/场景配图/gpt-image-2.5-flare-20270101-img.png']:
            s = snap()
            s.files[fn] = 'a' * 40
            with self.assertRaises(ValueError):
                accept.Book(s).status(DAY)
        s = with_day(snap())
        del s.files[next(p for p in s.files if p.startswith(gh.SCENES))]
        with self.assertRaises(ValueError):
            accept.Book(s).status(DAY)

    def test_replay_uses_real_exporter(self):
        b = accept.Book(snap())
        new = accept.Book(with_day(snap()))
        rec = accept.replay(b, new, DAY)
        self.assertEqual(rec['count'], 40)
        self.assertTrue(rec['semantic_match'])
        self.assertEqual(rec['date'], DAY)
        with self.assertRaises(ValueError):
            accept.replay(new, new, DAY)

    def test_validate_public_document_and_picture(self):
        b = accept.Book(with_day(snap()))
        material = b.material(DAY)
        live = {'lessons': [material[0]], 'review_window': b.review, 'total_words': 40}

        def verify():
            with patch.object(accept, 'fetch_site', side_effect=[json.dumps(live).encode(), material[1]]):
                accept.verify_site(b, DAY)

        with self.assertRaises(ValueError):
            verify()  # history omitted
        previous = {'date': '2026-12-31', 'words': [{'word': w} for w in b.history['2026-12-31']]}
        live['lessons'].append(previous)
        verify()
        original = copy.deepcopy(live)
        for key, v in [('image', 'images/daily/other.png'), ('markdown', 'old'), ('sha256', 'a' * 64)]:
            live['lessons'][0][key] = v
            with self.assertRaises(ValueError):
                verify()
            live = copy.deepcopy(original)
        with patch.object(accept, 'fetch_site', side_effect=[json.dumps(live).encode(), b'old']):
            with self.assertRaises(ValueError):
                accept.verify_site(b, DAY)


if __name__ == '__main__':
    unittest.main()
