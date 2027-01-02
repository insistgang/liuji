"""Pure-text history checks; fixtures never write the public source library."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('cet6_indices', ROOT / 'backend/scripts/cet6_indices.py')
MODULE = importlib.util.module_from_spec(SPEC) if SPEC else None
if SPEC and SPEC.loader and SPEC.origin and Path(SPEC.origin).exists():
    SPEC.loader.exec_module(MODULE)


def committed(relative):
    if not (ROOT / '.git').exists():
        raise unittest.SkipTest('This source-history test requires the liuji checkout')
    return subprocess.check_output(['git', 'show', f'HEAD:{relative}'], cwd=ROOT).decode('utf-8')


def public_lesson_paths():
    paths = (
        subprocess.check_output(
            ['git', 'ls-tree', '-rz', '--name-only', 'HEAD', '每日英语单词/历期词表/'], cwd=ROOT
        )
        .decode()
        .split('\x00')
    )
    return {Path(path).name[:10]: path for path in paths if path.endswith('.md')}


def fixtures():
    names = [
        'alpha',
        'beta',
        'gamma',
        'delta',
        'epsilon',
        'zeta',
        'eta',
        'theta',
        'iota',
        'kappa',
        'lambda',
        'mu',
        'nu',
        'xi',
        'omicron',
        'pi',
        'rho',
        'sigma',
        'tau',
        'wrap up',
    ]
    index = (
        '# 执行记录\n\n## 已推荐单词索引（后续必须避开）\n\n'
        '### 2026-12-31（第 1 期）\n\n' + ', '.join(names) + '\n\n## 执行记录\n\n- 历史记录保持原样。\n'
    )
    table = '\n'.join(f'| {name} | /test/ | n. 测试 | 12-31 |' for name in sorted(names))
    lines = '\n'.join(
        f'{i}. **{name}** /test/ n. 测试 -- An example. （例句。）' for i, name in enumerate(names, 1)
    )
    review = (
        '---\ntitle: 测试\nmodified: 2026-12-31\n---\n\n# 复习窗口\n\n'
        '## 总索引（20 词，按字母排序）\n\n| 单词 | 音标 | 核心词义 | 期次 |\n'
        '|---|---|---|---|\n' + table + '\n\n---\n\n'
        '## 2026-12-31（第 1 期）\n\n### 职场篇\n\n'
        + lines
        + '\n\n#### 助记卡\n\n历史正文保持原样。\n\n---\n'
    )
    words = [
        dict(
            no=i,
            word='fresh' + chr(96 + i),
            group='职场篇（11 词）' if i <= 11 else '生活篇（9 词）',
            phonetic='/test/',
            definition_cn='n. 新词',
            example_en='A fresh example.',
            example_cn='新例句。',
            memory='联想：新词。',
        )
        for i in range(1, 21)
    ]
    return index, review, words


def lesson(words, day='2027-01-01', number=2):
    parts = [
        f'# 每日英语单词 20 个 · {day}（第 {number} 期）\n',
        '## 场景记忆图\n\n![记忆图](../场景配图/example.png)\n',
    ]
    for label, group in [('职场篇（11 词）', words[:11]), ('生活篇（9 词）', words[11:])]:
        parts.append('## ' + label + '\n')
        for word in group:
            parts.append(
                f'**{word["no"]}. {word["word"]}** {word["phonetic"]}\n'
                f'- **词义**：{word["definition_cn"]}\n'
                f'- **例句**：{word["example_en"]}\n'
                f'  （{word["example_cn"]}）\n'
                f'- 💡 **记忆提示**：{word["memory"]}\n'
            )
    for label in [
        '助记卡（词根抓手 + 高频搭配）',
        '一句话串记',
        '记忆宫殿 · 双线场景故事',
        '排雷台',
        '快速自测',
    ]:
        parts.append('## ' + label + '\n\n内容完整保留。\n')
    return '\n'.join(parts)


class FixtureCase(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(MODULE, 'read_history'), 'read_history must be implemented')
        self.index, self.review, self.words = fixtures()


class HistoryTests(FixtureCase):
    def test_reads_complete_phrases_and_normalizes_case(self):
        result, maximum = MODULE.read_history(self.index.replace('wrap up', 'WRAP UP'), self.review)
        self.assertEqual(maximum, 1)
        self.assertEqual(len(result['2026-12-31']), 20)
        self.assertEqual(result['2026-12-31'][-1], 'wrap up')

    def test_committed_public_history_matches_all_current_public_lessons(self):
        index = committed('每日英语单词/已推荐单词索引.md')
        review = committed('每日英语单词/每日20词-复习窗口.md')
        history, maximum = MODULE.read_history(index, review)
        public_lessons = public_lesson_paths()
        self.assertTrue(public_lessons)
        self.assertEqual(sum(map(len, history.values())), len(public_lessons) * 20)
        latest_title = committed(public_lessons[max(public_lessons)]).splitlines()[0]
        self.assertEqual(maximum, int(re.search(r'第\s*(\d+)\s*期', latest_title)[1]))
        self.assertEqual(list(history), sorted(history))
        self.assertEqual(set(history), set(public_lessons))
        for day, path in public_lessons.items():
            text = committed(path)
            names = [
                m[1].strip().lower()
                for m in re.finditer(r"^\*\*\d+\.\s+([A-Za-z '\-]+)\*\*", text, re.MULTILINE)
            ]
            if not names:
                names = [
                    m[1].strip().lower() for m in re.finditer(r'^###\s+\d+\.\s+(.+)$', text, re.MULTILINE)
                ]
            if day in {'2026-10-24', '2026-11-05', '2026-12-25', '2026-12-26'}:
                self.assertEqual(set(history[day]), set(names))
            else:
                self.assertEqual(history[day], names)

    def test_rejects_modified_order_in_each_legacy_exception(self):
        index = committed('每日英语单词/已推荐单词索引.md')
        review = committed('每日英语单词/每日20词-复习窗口.md')
        for day in ['2026-10-24', '2026-11-05', '2026-12-25', '2026-12-26']:
            block = re.search(
                r'^### ' + day + r'[^\n]*\n(.*?)(?=^##|\Z)', index, re.MULTILINE | re.DOTALL
            )
            names = block[1].strip().split(',')
            names[0], names[1] = names[1], names[0]
            corrupted = index[: block.start(1)] + ','.join(names) + '\n\n' + index[block.end(1) :]
            with self.subTest(day=day), self.assertRaises(ValueError):
                MODULE.read_history(corrupted, review)
            section = re.search(
                r'^## ' + day + r'[^\n]*\n(.*?)(?=^## |\Z)', review, re.MULTILINE | re.DOTALL
            )
            rows = list(re.finditer(r'^\s*\d+\.\s+\*\*([^*]+)\*\*\s+/', section[1], re.MULTILINE))
            first, second = rows[:2]
            body = section[1]
            body = (
                body[: first.start(1)]
                + second[1]
                + body[first.end(1) : second.start(1)]
                + first[1]
                + body[second.end(1) :]
            )
            corrupted = review[: section.start(1)] + body + review[section.end(1) :]
            with self.subTest(day=day, side='review'), self.assertRaises(ValueError):
                MODULE.read_history(index, corrupted)

    def test_rejects_corrupted_history(self):
        cases = [
            (self.index.replace('alpha, ', '', 1), self.review),
            (self.index.replace('alpha, beta', 'beta, alpha', 1), self.review),
            (self.index.replace('alpha, beta', 'alpha, alpha', 1), self.review),
            (self.index.replace('第 1 期', '第 3 期'), self.review),
            (self.index.replace('2026-12-31', '2026-02-30'), self.review),
            (self.index.replace('2026-12-31', '2026-12-30'), self.review),
            (self.index, self.review.replace('（20 词', '（19 词')),
            (self.index, self.review.replace('| alpha | /test/', '| unknown | /test/')),
            (
                self.index,
                self.review.replace(
                    '| alpha | /test/ | n. 测试 | 12-31 |', '| alpha | /test/ | n. 测试 | 12-30 |'
                ),
            ),
            (self.index, self.review.replace('1. **alpha**', '2. **alpha**')),
            (self.index, self.review.replace('modified: 2026-12-31', 'modified: 2026-12-30')),
            (self.index, self.review.replace('## 2026-12-31（第 1 期）', '## 2026-12-31（第 0 期）')),
            (self.index, self.review.replace('| alpha | /test/ | n. 测试 | 12-31 |\n', '')),
            (self.index, self.review.replace('| beta |', '| aaa |')),
        ]
        for index, review in cases:
            with self.subTest(case=cases.index((index, review))):
                with self.assertRaises(ValueError):
                    MODULE.read_history(index, review)

    def test_rejects_empty_or_nontext_inputs(self):
        for index, review in [('', ''), (None, self.review), (self.index, 5)]:
            with self.assertRaises(ValueError):
                MODULE.read_history(index, review)

    def test_rejects_extra_malformed_table_text(self):
        review = self.review.replace('| alpha |', 'not-a-table-row\n| alpha |')
        with self.assertRaises(ValueError):
            MODULE.read_history(self.index, review)


class AdditionTests(FixtureCase):
    def add(self, **kwargs):
        args = dict(day='2027-01-01', lesson_md=lesson(self.words), words=self.words)
        args.update(kwargs)
        return MODULE.add_lesson(self.index, self.review, **args)

    def test_adds_without_changing_historical_records_or_body(self):
        new_index, new_review = self.add()
        history, maximum = MODULE.read_history(new_index, new_review)
        self.assertEqual((len(history), maximum), (2, 2))
        self.assertEqual(history['2027-01-01'], [w['word'] for w in self.words])
        self.assertIn(self.index[self.index.index('### 2026-12-31') :], new_index)
        self.assertIn(self.review[self.review.index('## 2026-12-31') :], new_review)
        self.assertIn('modified: 2027-01-01', new_review)
        self.assertIn('总索引（40 词，按字母排序）', new_review)
        self.assertIn('![记忆图](场景配图/example.png)', new_review)
        self.assertLess(new_review.index('## 2027-01-01'), new_review.index('## 2026-12-31'))
        self.assertIn('- 2027-01-01（第 2 期）', new_index)
        table = new_review[: new_review.index('## 2027-01-01')]
        names = re.findall(r'^\| ([a-z ]+) \| /test/', table, re.MULTILINE)
        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), 40)
        self.assertIn('内容完整保留。', new_review)

    def test_rejects_duplicate_or_backdated_or_noncanonical_day(self):
        for day in ['2026-12-31', '2026-12-30', '2027-1-1', '2027-02-30']:
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.add(day=day)

    def test_rejects_bad_or_incomplete_word_payload(self):
        cases = [self.words[:19], [dict(w) for w in self.words]]
        cases[1][1]['word'] = cases[1][0]['word']
        for field, value in [
            ('word', 'alpha'),
            ('word', 'bad, phrase'),
            ('word', 'bad\nword'),
            ('no', 2),
            ('no', True),
            ('group', '生活篇'),
            ('phonetic', ''),
            ('definition_cn', ''),
            ('example_en', ''),
            ('example_cn', ''),
            ('memory', ''),
        ]:
            group = [dict(w) for w in self.words]
            group[0][field] = value
            cases.append(group)
        for group in cases:
            with self.subTest(case=cases.index(group)), self.assertRaises(ValueError):
                self.add(words=group)

    def test_rejects_inconsistent_or_incomplete_lesson(self):
        original = lesson(self.words)
        for text in [
            original.replace('## 场景记忆图', '## 场景记忆图\n![第二图](../场景配图/extra.png)'),
            original.replace('第 2 期', '第 3 期'),
            original.replace('2027-01-01', '2027-01-02'),
            original.replace('## 排雷台', '## 其他'),
            original.replace('../场景配图/example.png', 'https://example.com/image.png'),
            original.replace('../场景配图/example.png', '/tmp/image.png'),
            original.replace('../场景配图/example.png', '../场景配图/../../private.png'),
            original.replace('**1. fresha**', '**1. unknown**'),
            original.replace('n. 新词', 'n. 其他', 1),
        ]:
            with self.subTest(case=text[:70]), self.assertRaises(ValueError):
                self.add(lesson_md=text)

    def test_rejects_history_corruption_before_adding(self):
        self.review = self.review.replace('（20 词', '（19 词')
        with self.assertRaises(ValueError):
            self.add()

    def test_rejects_reversed_review_dates_and_shared_wrong_issue_number(self):
        index, review = self.add()
        first = review.index('## 2027-01-01')
        second = review.index('## 2026-12-31')
        reversed_review = review[:first] + review[second:] + '\n' + review[first:second]
        with self.assertRaises(ValueError):
            MODULE.read_history(index, reversed_review)
        with self.assertRaises(ValueError):
            MODULE.read_history(index.replace('第 2 期', '第 3 期'), review.replace('第 2 期', '第 3 期'))

    def test_preserves_existing_table_rows_byte_for_byte(self):
        self.review = self.review.replace(
            '| alpha | /test/ | n. 测试 | 12-31 |', '| alpha | /test/ | n. 测试 | 12-31 |  '
        )
        _, review = self.add()
        self.assertIn('| alpha | /test/ | n. 测试 | 12-31 |  \n', review)

    def test_addition_can_follow_real_public_history_in_memory(self):
        self.index = committed('每日英语单词/已推荐单词索引.md')
        self.review = committed('每日英语单词/每日20词-复习窗口.md')
        before, previous_maximum = MODULE.read_history(self.index, self.review)
        day = (date.fromisoformat(max(before)) + timedelta(days=1)).isoformat()
        used = {word for names in before.values() for word in names}
        prefix = 'testfresh'
        while any(prefix + chr(96 + i) in used for i in range(1, 21)):
            prefix += 'x'
        words = [dict(word, word=prefix + chr(96 + i)) for i, word in enumerate(self.words, 1)]
        a, b = self.add(
            day=day, words=words, lesson_md=lesson(words, day=day, number=previous_maximum + 1)
        )
        history, maximum = MODULE.read_history(a, b)
        self.assertEqual(
            (len(history), sum(map(len, history.values())), maximum),
            (len(before) + 1, sum(map(len, before.values())) + 20, previous_maximum + 1),
        )
        self.assertEqual(history[day], [word['word'] for word in words])

    def test_real_latest_lesson_extends_previous_day_without_source_writes(self):
        index = committed('每日英语单词/已推荐单词索引.md')
        review = committed('每日英语单词/每日20词-复习窗口.md')
        original, original_maximum = MODULE.read_history(index, review)
        day = max(original)
        previous_day = sorted(original)[-2]
        current_path = public_lesson_paths()[day]
        current = committed(current_path)
        spec = importlib.util.spec_from_file_location(
            'daily_export_for_test', ROOT / 'backend/scripts/export_frontend_daily_words.py'
        )
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        # The existing exporter copies referenced images. Remove image markup
        # only in this temporary parsing fixture, so no image writes can occur.
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / Path(current_path).name
            path.write_text(re.sub(r'!\[[^]]*\]\([^)]+\)', '', current), encoding='utf-8')
            with patch.object(exporter, 'PROJECT', Path(temp)):
                words = exporter.parse_lesson(path)['words']
        index = re.sub(
            r'^### ' + day + r'[^\n]*\n.*?(?=^##|\Z)', '', index, flags=re.MULTILINE | re.DOTALL
        )
        index = re.sub(r'^- ' + day + r'[^\n]*(?:\n|$)', '', index, flags=re.MULTILINE)
        review = re.sub(
            r'^## ' + day + r'[^\n]*\n.*?(?=^## |\Z)', '', review, flags=re.MULTILINE | re.DOTALL
        )
        latest_names = set(original[day])
        review = re.sub(
            r'^\| ([^|]+) \|[^\n]*\n',
            lambda match: '' if match[1].strip().lower() in latest_names else match[0],
            review,
            flags=re.MULTILINE,
        )
        before_count = sum(map(len, original.values())) - len(latest_names)
        review = re.sub(r'总索引（\d+ 词', f'总索引（{before_count} 词', review, count=1)
        review = re.sub(
            r'^modified: .+$', f'modified: {previous_day}', review, count=1, flags=re.MULTILINE
        )
        before, maximum = MODULE.read_history(index, review)
        self.assertEqual(len(before), len(original) - 1)
        self.assertEqual(maximum + 1, original_maximum)
        new_index, new_review = MODULE.add_lesson(index, review, day=day, lesson_md=current, words=words)
        after, maximum = MODULE.read_history(new_index, new_review)
        self.assertEqual(after, original)
        self.assertEqual(maximum, original_maximum)
        self.assertEqual(after[day], [w['word'].lower() for w in words])
        self.assertIn(review[review.index('## ' + previous_day) :], new_review)


if __name__ == '__main__':
    unittest.main()
