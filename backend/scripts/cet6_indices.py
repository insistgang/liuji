"""Validate and extend the two public CET-6 Markdown indexes in memory.

No filesystem, network, image generation, publishing, or scheduling operations occur
here. Invalid historical records are rejected, never silently repaired.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date

from cet6_lesson import HEADINGS as _SECTIONS
from export_frontend_daily_words import parse_lesson_text

_DATE = r'\d{4}-\d{2}-\d{2}'
_WORD = re.compile(r"[a-z]+(?:[ '\-][a-z]+)*\Z")
_PERIOD = re.compile(r'第\s*(\d+)\s*[期次]')
_SUMMARY_WORD = re.compile(r'^\s*(\d+)\.\s+\*\*([^*]+)\*\*\s+/[^/\n]+/', re.MULTILINE)
_PHONETIC = re.compile(r'/[^/\n\s][^/\n]*/')
_FIELDS = ('word', 'group', 'phonetic', 'definition_cn', 'example_en', 'example_cn', 'memory')
# Exact SHA-256 of newline-joined normalized words, respectively index/review.
# These four already-published blocks use different word orders. Their contents
# and both orders remain pinned; the exception cannot admit new permutations.
_LEGACY_ORDERS = {
    '2026-10-24': (
        'c0130bd45a09c4c0ddd21aa2d797cd61eb3cf91ca26b1ee449e4f0796acc6b9a',
        '655f07a993431a7a71e14deaa0e2f2c1f0e220fc4f7ece29e88a4d9b63423321',
    ),
    '2026-11-05': (
        '80f4f2fb72d909dfcebc7bc8bb2796e4ea922125d00375f68732dde910b87051',
        'abc658d700a986dec4e14302b43c3ecf3a5fa92b128fcd89deb71a8e97aa3be3',
    ),
    '2026-12-25': (
        'cdc16894e879c01bbc77dce169e9cc6d6dd44bb8c8ce4a012042f7ee4c993bf1',
        '6fd16e160311f6d7ac3d69bb4599e226cbac310325b50f96a8e926e9ef43ec65',
    ),
    '2026-12-26': (
        '7c114f0542d4517b350015f7897520bfa4add76a94bcff4e48d5a7e547eec05b',
        '7229d66b0e1a1ececcaa0a2e7de96138f7b2d6947aac6b5a331ffe5a3d62d4f7',
    ),
}


def _day(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(_DATE, value):
        raise ValueError('Expected an ISO calendar date')
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid calendar date') from None
    return value


def _word(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError('Expected a complete English word or phrase')
    value = value.strip()
    if '\n' in value or '\r' in value:
        raise ValueError('Expected a complete English word or phrase')
    result = re.sub(r' +', ' ', value.lower())
    if not _WORD.fullmatch(result):
        raise ValueError('Invalid English word or phrase')
    return result


def _text(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or '\r' in value or '\x00' in value:
        raise ValueError('Expected nonempty LF Markdown text')


def _headings(text: str, prefix: str) -> list[re.Match]:
    return list(re.finditer(r'^' + re.escape(prefix) + r' (.+)$', text, re.MULTILINE))


def _date_heading(value: str, *, allow_backfill: bool = False) -> tuple[str, int | None]:
    match = re.fullmatch(r'(' + _DATE + r')（([^\n]+)）', value)
    if not match:
        raise ValueError('Malformed historical date heading')
    day = _day(match[1])
    periods = list(_PERIOD.finditer(match[2]))
    if not periods and allow_backfill and day == '2026-10-24' and '补录' in match[2]:
        return day, None
    if len(periods) != 1 or int(periods[0][1]) < 1:
        raise ValueError('Missing or invalid historical lesson number')
    return day, int(periods[0][1])


def _index_parts(text: str) -> tuple[re.Match, re.Match]:
    headings = _headings(text, '##')
    index = [m for m in headings if m[1] == '已推荐单词索引（后续必须避开）']
    records = [m for m in headings if m[1] == '执行记录']
    if len(index) != 1 or len(records) != 1 or index[0].end() >= records[0].start():
        raise ValueError('Missing or ambiguous index/record sections')
    return index[0], records[0]


def _index_history(text: str) -> tuple[dict[str, list[str]], dict[str, int | None]]:
    index, records = _index_parts(text)
    area = text[index.end() : records.start()]
    headings = _headings(area, '###')
    if not headings or area[: headings[0].start()].strip():
        raise ValueError('Missing or malformed historical word blocks')
    history, periods = {}, {}
    for i, heading in enumerate(headings):
        day, number = _date_heading(heading[1], allow_backfill=True)
        body = area[heading.end() : headings[i + 1].start() if i + 1 < len(headings) else len(area)]
        # One historical block uses a trailing comma after its twentieth word.
        names = [_word(part) for part in body.strip().removesuffix(',').split(',')]
        if day in history or len(names) != 20 or len(set(names)) != 20:
            raise ValueError('Duplicate date or incomplete historical word block')
        history[day], periods[day] = names, number
    return history, periods


def _review_parts(text: str) -> tuple[re.Match, list[re.Match], list[tuple[str, str, str]]]:
    headings = _headings(text, '##')
    tables = [m for m in headings if re.fullmatch(r'总索引（\d+ 词，按字母排序）', m[1])]
    sections = [m for m in headings if re.match(r'\d', m[1])]
    if len(tables) != 1 or not sections or tables[0].start() >= sections[0].start():
        raise ValueError('Missing review table or daily sections')
    if len(headings) != len(sections) + 1:
        raise ValueError('Unexpected review section heading')
    area_start, area_end = tables[0].end(), sections[0].start()
    table_area = text[area_start:area_end]
    table_matches = list(re.finditer(r'^\|[^\n]*\|[ \t]*$', table_area, re.MULTILINE))
    if len(table_matches) < 3:
        raise ValueError('Missing review table rows')
    if (
        table_area[: table_matches[0].start()].strip()
        or table_area[table_matches[-1].end() :].strip() != '---'
        or any(
            table_area[left.end() : right.start()] != '\n'
            for left, right in zip(table_matches, table_matches[1:])
        )
    ):
        raise ValueError('Unexpected text or malformed lines in the review table')
    rows = []
    for i, match in enumerate(table_matches):
        line = match[0]
        cells = [cell.strip() for cell in line.split('|')[1:-1]]
        if len(cells) != 4:
            raise ValueError('Malformed review table row')
        if i == 0:
            if cells != ['单词', '音标', '核心词义', '期次']:
                raise ValueError('Unexpected review table header')
        elif i == 1:
            if any(not re.fullmatch(r':?-+:?', cell) for cell in cells):
                raise ValueError('Malformed review table separator')
        else:
            name = _word(cells[0])
            if not cells[1] or not cells[2] or not re.fullmatch(r'(?:\d{4}-)?\d{2}-\d{2}', cells[3]):
                raise ValueError('Incomplete review table row')
            rows.append((name, cells[3], line))
    declared = int(re.search(r'\d+', tables[0][1])[0])
    names = [row[0] for row in rows]
    if declared != len(rows) or names != sorted(names) or len(set(names)) != len(names):
        raise ValueError('Incorrect review count, duplicate words, or alphabetical order')
    return tables[0], sections, rows


def read_history(index_md: str, review_md: str) -> tuple[dict[str, list[str]], int]:
    """Return full lowercase phrases by ascending ISO day and the maximum issue.

    Legacy execution-count labels before the 2026-10-24 backfill, the unnumbered
    backfill block, and the recorded absent issue 58 are preserved explicitly.
    Physical index block order is historically mixed; review sections must be in
    descending date order. Neither document is rewritten by this function.
    """
    _text(index_md)
    _text(review_md)
    history, index_periods = _index_history(index_md)
    _, sections, rows = _review_parts(review_md)
    review_history, periods = {}, {}
    for i, heading in enumerate(sections):
        day, number = _date_heading(heading[1])
        body = review_md[
            heading.end() : sections[i + 1].start() if i + 1 < len(sections) else len(review_md)
        ]
        # Numbered answers occur later in some documents, so only inspect the
        # word-list area before the first mnemonic/story/exercise heading.
        body = re.split(
            r'^#{2,6} [^\n]*(?:助记|串记|记忆宫殿|排雷|自测)', body, maxsplit=1, flags=re.MULTILINE
        )[0]
        matches = list(_SUMMARY_WORD.finditer(body))
        names = [_word(m[2]) for m in matches]
        numbers = [int(m[1]) for m in matches]
        legacy_restart = day == '2026-12-14' and numbers == list(range(1, 12)) + list(range(1, 10))
        if (numbers != list(range(1, 21)) and not legacy_restart) or day in review_history:
            raise ValueError('Incomplete, misnumbered, or duplicate review word block')
        review_history[day], periods[day] = names, number
    if list(review_history) != sorted(review_history, reverse=True):
        raise ValueError('Review daily sections must be in descending date order')
    if history.keys() != review_history.keys():
        raise ValueError('The two indexes differ in dates')
    for day, names in history.items():
        other = review_history[day]
        if day in _LEGACY_ORDERS:
            digests = tuple(
                hashlib.sha256('\n'.join(sequence).encode()).hexdigest() for sequence in (names, other)
            )
            if digests != _LEGACY_ORDERS[day] or set(names) != set(other):
                raise ValueError('A pinned legacy word block was modified')
        elif names != other:
            raise ValueError('The two indexes differ in complete words or word order')
    ordered = dict(sorted(history.items()))
    previous_number, previous_day = 0, None
    all_words = []
    for day, names in ordered.items():
        number = periods[day]
        increment = (
            2
            if (previous_day, day, previous_number, number) == ('2026-12-19', '2026-12-21', 57, 59)
            else 1
        )
        if number != previous_number + increment:
            raise ValueError('Historical lesson numbers are not consecutive')
        recorded = index_periods[day]
        legacy = '2026-10-25' <= day <= '2026-11-04' and recorded == number - 1
        backfill = day == '2026-10-24' and recorded is None and number == 3
        if recorded != number and not legacy and not backfill:
            raise ValueError('The two indexes disagree on a lesson number')
        previous_day, previous_number = day, number
        all_words.extend(names)
    if len(set(all_words)) != len(all_words):
        raise ValueError('Historical lessons repeat words or phrases')
    lookup = {name: day for day, names in ordered.items() for name in names}
    if {name for name, _, _ in rows} != set(lookup):
        raise ValueError('Review table does not contain the complete history')
    if any(stamp not in (lookup[name], lookup[name][5:]) for name, stamp, _ in rows):
        raise ValueError('Review table word dates differ from daily blocks')
    frontmatter = re.match(r'\A---\n(.*?)\n---(?:\n|$)', review_md, re.DOTALL)
    modified = re.findall(r'^modified: (.+)$', frontmatter[1], re.MULTILINE) if frontmatter else []
    if len(modified) != 1 or _day(modified[0]) != max(ordered):
        raise ValueError('Missing or inconsistent review modified date')
    return ordered, max(periods.values())


def _validate_words(words: list[dict], historical: set[str]) -> list[dict]:
    if not isinstance(words, list) or len(words) != 20:
        raise ValueError('A lesson must contain exactly 20 complete words')
    clean = []
    for i, word in enumerate(words, 1):
        if not isinstance(word, dict) or type(word.get('no')) is not int or word['no'] != i:
            raise ValueError('Word numbers must be exactly 1 through 20')
        if any(
            not isinstance(word.get(k), str)
            or not word[k].strip()
            or any(c in word[k] for c in '\r\n\x00|')
            for k in _FIELDS
        ):
            raise ValueError('Missing or invalid lesson word fields')
        item = dict(word, word=_word(word['word']))
        expected_group = _SECTIONS[1] if i <= 11 else _SECTIONS[2]
        if item['group'] != expected_group or not _PHONETIC.search(item['phonetic']):
            raise ValueError('Expected 11 workplace and 9 life words with phonetics')
        if item['word'] in historical or any(old['word'] == item['word'] for old in clean):
            raise ValueError('New lesson repeats a historical or current word')
        clean.append(item)
    return clean


def _validate_lesson(text: str, day: str, number: int, words: list[dict]) -> list[tuple[str, str]]:
    _text(text)
    if text.splitlines()[0] != f'# 每日英语单词 20 个 · {day}（第 {number} 期）':
        raise ValueError('Lesson title has the wrong date or issue number')
    headings = _headings(text, '##')
    if tuple(m[1] for m in headings) != _SECTIONS:
        raise ValueError('Lesson must contain the current eight sections in order')
    sections = [
        (m[1], text[m.end() : headings[i + 1].start() if i + 1 < len(headings) else len(text)])
        for i, m in enumerate(headings)
    ]
    images = re.findall(r'!\[[^\]\n]*\]\(([^)\n]+)\)', text)
    if len(images) != 1 or any(
        not re.fullmatch(r'\.\./场景配图/[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:png|jpg|jpeg|webp)', p)
        or '..' in p.removeprefix('../')
        for p in images
    ):
        raise ValueError('Lesson images must use safe relative scene-image links')
    parsed, _ = parse_lesson_text(text, day + '-每日英语单词20个.md')
    for row in parsed:
        row['word'] = _word(row['word'])
    if len(parsed) != 20 or any(
        any(a.get(k) != b.get(k) for k in ('no',) + _FIELDS) for a, b in zip(parsed, words)
    ):
        raise ValueError('Lesson Markdown and supplied words disagree')
    if any(not re.sub(r'\s|---', '', body) for _, body in sections):
        raise ValueError('Lesson contains an empty required section')
    return sections


def add_lesson(
    index_md: str, review_md: str, *, day: str, lesson_md: str, words: list[dict]
) -> tuple[str, str]:
    """Validate and return both updated texts, preserving all historical body text."""
    history, maximum = read_history(index_md, review_md)
    day = _day(day)
    if day <= max(history):
        raise ValueError('New lesson day must be later than all historical dates')
    words = _validate_words(words, {name for names in history.values() for name in names})
    number = maximum + 1
    sections = _validate_lesson(lesson_md, day, number, words)
    index_heading, _ = _index_parts(index_md)
    block = f'\n\n### {day}（第 {number} 期）\n\n' + ', '.join(w['word'] for w in words) + '\n'
    new_index = index_md[: index_heading.end()] + block + index_md[index_heading.end() :]
    old_count = sum(map(len, history.values()))
    record = (
        f'- {day}（第 {number} 期）：避开历史 {old_count} 词，新增职场 11（'
        + '/'.join(w['word'] for w in words[:11])
        + '）+ 生活 9（'
        + '/'.join(w['word'] for w in words[11:])
        + f'）；复习窗口总索引 {old_count}→{old_count + 20} 词；两索引一致，历史正文完整保留。\n'
    )
    new_index += ('' if new_index.endswith('\n') else '\n') + record

    table_heading, daily, rows = _review_parts(review_md)
    area = review_md[table_heading.end() : daily[0].start()]
    table_rows = list(re.finditer(r'^\|[^\n]*\|[ \t]*$', area, re.MULTILINE))
    updated_rows = {name: line for name, _, line in rows}
    updated_rows.update(
        {
            w['word']: f'| {w["word"]} | {w["phonetic"]} | {w["definition_cn"]} | {day[5:]} |'
            for w in words
        }
    )
    new_table = '\n'.join(updated_rows[name] for name in sorted(updated_rows))
    start = table_heading.end() + table_rows[2].start()
    end = table_heading.end() + table_rows[-1].end()
    new_review = review_md[:start] + new_table + review_md[end:]
    new_review = (
        new_review[: table_heading.start()]
        + re.sub(r'\d+', str(old_count + 20), table_heading[0], count=1)
        + new_review[table_heading.end() :]
    )
    new_review = re.sub(r'^modified: .+$', f'modified: {day}', new_review, count=1, flags=re.MULTILINE)

    lines = [
        f'## {day}（第 {number} 期）',
        '',
        f'> 本期 20 词（职场 11 + 生活 9），避开历史 {old_count} 词。',
        '',
        sections[0][1].strip().replace('(../场景配图/', '(场景配图/'),
        '',
        f'#### {day[5:]} 词表',
        '',
        '**职场 11 词**',
        '',
    ]
    for i, word in enumerate(words, 1):
        if i == 12:
            lines.extend(['', '**生活 9 词**', ''])
        lines.append(
            f'{i}. **{word["word"]}** {word["phonetic"]} {word["definition_cn"]} -- '
            f'{word["example_en"]} （{word["example_cn"]}）'
        )
    for label, body in sections[3:]:
        lines.extend(
            ['', f'#### {day[5:]} {label}', '', body.strip().replace('(../场景配图/', '(场景配图/')]
        )
    lines.extend(['', '---', '', ''])
    insert_at = re.search(r'^## ' + _DATE + r'（', new_review, re.MULTILINE).start()
    new_review = new_review[:insert_at] + '\n'.join(lines) + new_review[insert_at:]
    # A final read validates the complete synthesized pair before returning it.
    read_history(new_index, new_review)
    return new_index, new_review
