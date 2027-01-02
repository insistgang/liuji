"""Deterministic, side-effect-free CET-6 lesson format for the existing Pages exporter."""

from __future__ import annotations

import json
import re
from datetime import date
from hashlib import sha256

MODEL = 'deepseek-v4.1-flash'
FALLBACK_MODEL = 'deepseek-v4.1-flash-paid'
IMAGE_MODEL = 'gpt-image-2.5-flare'
FIELDS = (
    'word',
    'phonetic',
    'definition_cn',
    'example_en',
    'example_cn',
    'memory',
    'collocation',
    'contrast',
    'visual',
)
HEADINGS = (
    '场景记忆图',
    '职场篇（11 词）',
    '生活篇（9 词）',
    '助记卡（词根抓手 + 高频搭配）',
    '一句话串记',
    '记忆宫殿 · 双线场景故事',
    '排雷台',
    '快速自测',
)
TERM = re.compile(r"[a-z]+(?:[ '-][a-z]+)*")
UNSAFE = re.compile(
    r'[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069<>|\\\[\]{}*' + chr(96) + r']'
    r'|(?:https?|file|data|javascript):|/(?:Users|home|root|etc)/|(?:sk-|gh[pousr]_|github_pat_)[\w-]{8,}'
    r'|(?:bearer\s|-----BEGIN |[\w.+-]+@[\w.-]+\.[a-z]{2,})',
    re.IGNORECASE,
)


def norm(word: str) -> str:
    return ' '.join(word.casefold().split())


def unused_words(vocabulary: list[dict], used: set[str]) -> set[str]:
    excluded = {norm(w) for w in used}
    pool = set()
    for item in vocabulary:
        w = norm(item['word'])
        if (
            item.get('tags') in ('高频', '中频')
            and 3 <= len(w) <= 60
            and TERM.fullmatch(w)
            and w not in excluded
            and w not in {'apple', 'happy'}
        ):
            pool.add(w)
    return pool


def candidates(vocabulary: list[dict], used: set[str], day: str) -> list[str]:
    """Sample a stable, bounded pool from the project's high/medium-frequency list."""
    pool = unused_words(vocabulary, used)
    if len(pool) < 20:
        raise ValueError('中高频可选词不足 20，需先更新词库')
    return sorted(pool, key=lambda w: sha256((day + '/' + w).encode()).digest())[:140]


def text_prompt(pool: list[str], day: str) -> str:
    example = dict.fromkeys(FIELDS, 'string')
    shape = dict(
        words=[example],
        sentence='string',
        work_story='string',
        life_story='string',
        quiz=[{'question': 'string', 'answer': 'string'}],
    )
    return (
        f'为 {day} 写一课 CET-6 每日 20 词。只返回一个合法 JSON 对象，无代码围栏或额外解释。'
        '只从候选列表原样选 20 个不同的实用词，保留完整短语。前 11 个用职场情境，后 9 个用生活情境。'
        '词条 word 小写，phonetic 为 /美音 IPA/，definition_cn 含词性和中文义项。'
        'example_en 是自然完整英文例句，example_cn 是准确中文译文。memory 给出具体的中文记忆提示，'
        '词源不确定就写联想，不要编造词源。collocation 给出常用搭配及中文义；contrast 逐词辨析易混用法。'
        'visual 是简短英文，点明可见的人物动作、物件和位置，直观体现词义，便于组成一张左右双场景图。'
        'sentence 是一句英文串记。work_story 和 life_story 为两段连贯的中文记忆路线，嵌入相应英文词。'
        'quiz 给出 5 道不同练习，每题有 question、answer 和必要解析。'
        '所有字符串单行纯文本，不含链接、HTML、Markdown 标记、表格竖线、文件路径或个人资料。'
        '结构说明（数组中仅示意一个元素，实际 words 20 个，quiz 5 个）：'
        + json.dumps(shape, ensure_ascii=False)
        + '\n可选词：'
        + ', '.join(pool)
    )


def _plain(s, limit=650):
    if not isinstance(s, str) or not s.strip() or len(s) > limit or UNSAFE.search(s):
        raise ValueError('内容为空、过长或含有不允许的标记')
    return s.strip()


def validate(draft: dict, allowed: set[str]) -> None:
    if not isinstance(draft, dict) or set(draft) != {
        'words',
        'sentence',
        'work_story',
        'life_story',
        'quiz',
    }:
        raise ValueError('课件结构不符合要求')
    if not isinstance(draft['words'], list) or len(draft['words']) != 20:
        raise ValueError('词条必须恰好 20 个')
    seen = set()
    for item in draft['words']:
        if not isinstance(item, dict) or set(item) != set(FIELDS):
            raise ValueError('词条字段不完整')
        for field in FIELDS:
            _plain(item[field], 165 if field == 'visual' else 500)
        w = item['word']
        if not TERM.fullmatch(w) or w not in allowed or w in seen:
            raise ValueError('候选范围或去重未通过')
        seen.add(w)
        if not re.fullmatch(r'/[^/\r\n]{1,105}/', item['phonetic'].strip()):
            raise ValueError('音标必须在一对斜线之间')
        if not re.search('[A-Za-z]', item['example_en']) or not all(
            re.search('[\u3400-\u9fff]', item[k]) for k in ('definition_cn', 'example_cn', 'memory')
        ):
            raise ValueError('英文例句、中文释义、译文及助记提示不完整')
    for k in ('sentence', 'work_story', 'life_story'):
        _plain(draft[k], 1800)
    if not isinstance(draft['quiz'], list) or len(draft['quiz']) != 5:
        raise ValueError('需要五道自测')
    questions = set()
    for q in draft['quiz']:
        if not isinstance(q, dict) or set(q) != {'question', 'answer'}:
            raise ValueError('自测结构有误')
        questions.add(_plain(q['question']))
        _plain(q['answer'])
    if len(questions) != 5:
        raise ValueError('自测题重复')


def image_prompt(draft: dict) -> str:
    rows = draft['words']
    cues = [f'{i}. {r["word"]}: {r["visual"]}' for i, r in enumerate(rows, 1)]
    return (
        'Create one detailed horizontal landscape educational illustration (16:9 aspect ratio), '
        'warm hand-painted editorial style on a clean light background. '
        'Two equal, continuous scenes: a coherent workplace on the left and an everyday setting '
        'on the right. Organize each side into foreground, midground, and background zones along '
        'a continuous route. Make every listed concept visible once through a concrete, distinct action. '
        'Label ONLY the headings WORK, LIFE, and the exact 20 lowercase English vocabulary words '
        '(each once near its action; no Chinese, no phonetics, no definitions, no dense grid, no watermark). '
        'Use clear gestures, natural proportions, daylight and consistent scale, with generous breathing room. '
        'Left: WORK, exactly eleven cues.\n'
        + '\n'.join(cues[:11])
        + '\nRight: LIFE, exactly nine cues.\n'
        + '\n'.join(cues[11:])
    )


def render(draft: dict, day: str, issue: int, image_name: str, history_count: int):
    if (
        date.fromisoformat(day).isoformat() != day
        or issue < 1
        or not re.fullmatch(
            r'gpt-image-2\.5-flare-' + day.replace('-', '') + r'-[0-9a-f]{12,64}\.png', image_name
        )
    ):
        raise ValueError('课件日期、期号或配图名不正确')
    validate(draft, {row['word'] for row in draft['words']})
    lines = [
        f'# 每日英语单词 20 个 · {day}（第 {issue} 期）',
        '',
        '> **词表定位**：CET-6 职场与生活场景。',
        '> **构成**：职场 11 + 生活 9。',
        f'> **去重**：已避开历史 {history_count} 词。',
        f'> **配套**：复习窗口同步追加至 {history_count + 20} 词。',
        '',
        '---',
        '',
        '## ' + HEADINGS[0],
        '',
        f'![场景记忆图](../场景配图/{image_name})',
        '',
    ]
    words = []
    for i, item in enumerate(draft['words'], 1):
        group = HEADINGS[1 if i <= 11 else 2]
        if i in (1, 12):
            lines.extend(['---', '', '## ' + group, ''])
        entry = {k: item[k].strip() for k in FIELDS[:6]}
        words.append(dict(entry, no=i, group=group))
        lines += [
            f'**{i}. {entry["word"]}** {entry["phonetic"]}',
            '- **词义**：' + entry['definition_cn'],
            '- **例句**：' + entry['example_en'],
            '  （' + entry['example_cn'] + '）',
            '- 💡 **记忆提示**：' + entry['memory'],
            '',
        ]
    lines += ['---', '', '## ' + HEADINGS[3], '', '| 单词 | 助记 | 常用搭配 |', '|---|---|---|']
    lines.extend(f'| {r["word"]} | {r["memory"]} | {r["collocation"]} |' for r in draft['words'])
    lines += [
        '',
        '---',
        '',
        '## ' + HEADINGS[4],
        '',
        draft['sentence'],
        '',
        '---',
        '',
        '## ' + HEADINGS[5],
        '',
        '### 职场路线',
        '',
        draft['work_story'],
        '',
        '### 生活路线',
        '',
        draft['life_story'],
        '',
        '---',
        '',
        '## ' + HEADINGS[6],
        '',
        '| 词条 | 易混辨析 |',
        '|---|---|',
    ]
    lines.extend(f'| {r["word"]} | {r["contrast"]} |' for r in draft['words'])
    lines += ['', '---', '', '## ' + HEADINGS[7], '']
    for i, q in enumerate(draft['quiz'], 1):
        lines += [f'**{i}.** {q["question"]}', '']
    lines += ['<details>', '<summary>点击展开答案</summary>', '']
    lines.extend(f'{i}. {q["answer"]}' for i, q in enumerate(draft['quiz'], 1))
    lines += ['', '</details>', '']
    return '\n'.join(lines), words
