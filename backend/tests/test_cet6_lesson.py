"""Public-only, synthetic inputs.  No API calls or edits to the vocabulary."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_lesson as lesson
import export_frontend_daily_words as exporter

DAY = '2027-01-01'
WORDS = ['candidate ' + chr(97 + i) for i in range(20)]


def fixture():
    return dict(
        words=[
            dict(
                word=w,
                phonetic='/test/',
                definition_cn='n. 词义',
                example_en=f'We use {w} in this sentence.',
                example_cn='这是一个例句。',
                memory='联想这幅场景来记忆。',
                collocation='a clear example',
                contrast='两个词的用法不同。',
                visual='a person holding a book',
            )
            for w in WORDS
        ],
        sentence='A sentence connecting all terms.',
        work_story='第一条职场路线。',
        life_story='第二条生活路线。',
        quiz=[dict(question=f'第{i}题如何搭配？', answer=f'答案{i}。') for i in range(1, 6)],
    )


class LessonTests(unittest.TestCase):
    def test_pool_capacity_separate_from_prompt_size(self):
        words = [
            {'word': 'term ' + chr(97 + i // 26) + chr(97 + i % 26), 'tags': '高频'} for i in range(170)
        ]
        self.assertEqual(len(lesson.unused_words(words, {'term aa'})), 169)
        self.assertEqual(len(lesson.candidates(words, {'term aa'}, DAY)), 140)

    def test_round_trip_existing_site_parser(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / '每日英语单词'
            (src / '历期词表').mkdir(parents=True)
            (src / '场景配图').mkdir()
            name = 'gpt-image-2.5-flare-20270101-aaaaaaaaaaaa.png'
            (src / '场景配图' / name).write_bytes(b'demo')
            path = src / '历期词表' / (DAY + '-每日英语单词20个.md')
            md, words = lesson.render(fixture(), DAY, 70, name, 1360)
            path.write_text(md, encoding='utf8')
            with patch.multiple(exporter, PROJECT=root, SOURCE=src, PUBLIC=root / 'public'):
                parsed = exporter.parse_lesson(path)
            self.assertEqual([w['word'] for w in parsed['words']], WORDS)
            for actual, expected in zip(parsed['words'], words):
                for key in (
                    'word',
                    'phonetic',
                    'definition_cn',
                    'example_en',
                    'example_cn',
                    'memory',
                    'group',
                    'no',
                ):
                    self.assertEqual(actual[key], expected[key], key)
            self.assertEqual(len([line for line in md.splitlines() if line.startswith('## ')]), 8)
            self.assertEqual(parsed['image'], 'images/daily/' + name)
            self.assertIn('第 70 期', md)
            self.assertIn('1360', md)
            self.assertIn('1380', md)

    def test_reject_unsafe_and_incomplete(self):
        for key, bad in [
            ('memory', ''),
            ('visual', '[a](http://example.invalid)'),
            ('word', 'a|b'),
            ('example_cn', '<script>'),
            ('collocation', 'foo\n## 新行'),
            ('phonetic', 'bad'),
            ('definition_cn', 'private /Users/guest/abc'),
            ('contrast', 'secret ' + 'sk-' + 'x' * 30),
        ]:
            draft = fixture()
            draft['words'][0][key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                lesson.validate(draft, set(WORDS))
        for key in ('quiz', 'words'):
            draft = fixture()
            draft[key].pop()
            with self.assertRaises(ValueError):
                lesson.validate(draft, set(WORDS))
        with self.assertRaises(ValueError):
            lesson.render(fixture(), DAY, 70, '../fake.png', 1360)

    def test_duplicates_and_unapproved_words(self):
        draft = fixture()
        with self.assertRaises(ValueError):
            lesson.validate(draft, set(WORDS[:-1]))
        draft['words'][0]['word'] = WORDS[1].upper()
        with self.assertRaises(ValueError):
            lesson.validate(draft, set(WORDS))

    def test_deterministic_unused_candidates(self):
        items = [
            dict(word=w, tags='高频')
            for w in WORDS + ['wrap up', 'crisp', 'active', 'accord', 'abstract', 'alert']
        ]
        pool = lesson.candidates(items, {'wrap up', 'crisp'}, DAY)
        self.assertEqual(pool, lesson.candidates(items[::-1], {'WRAP UP', 'CRISP'}, DAY))
        self.assertNotIn('wrap up', pool)
        self.assertNotIn('crisp', pool)
        with self.assertRaises(ValueError):
            lesson.candidates(items[:9], set(), DAY)

    def test_image_prompt_and_identity(self):
        p = lesson.image_prompt(fixture())
        self.assertIn('WORK', p)
        self.assertIn('LIFE', p)
        for w in WORDS:
            self.assertEqual(p.count(w + ':'), 1)
        self.assertEqual(lesson.IMAGE_MODEL, 'gpt-image-2.5-flare')
        self.assertEqual(lesson.MODEL, 'deepseek-v4.1-flash')
        prompt = lesson.text_prompt(WORDS, DAY)
        self.assertNotIn('/Users/', prompt)
        self.assertIn(WORDS[0], prompt)
        self.assertIn('20', prompt)


if __name__ == '__main__':
    unittest.main()
