"""Read-only checks shared by historical replay, staging and deployed-page checks."""

from __future__ import annotations

import json
from hashlib import sha256
from urllib.parse import quote
from urllib.request import Request

import cet6_github as gh
import cet6_indices as indices
import cet6_lesson as lesson
import cet6_providers as providers
from export_frontend_daily_words import parse_lesson_text


def validate_source(day, markdown, expected):
    filename = gh.lesson_path(day).split('/')[-1]
    words, name = parse_lesson_text(markdown, filename)
    keys = [lesson.norm(w['word']) for w in words]
    if set(keys) != set(expected) or len(keys) != 20:
        raise ValueError('课件与推荐索引不符')
    if any(
        not w[k].strip()
        for w in words
        for k in ('definition_cn', 'phonetic', 'example_en', 'example_cn', 'memory')
    ):
        raise ValueError('网站导出字段缺失')
    gh.image_path(name)
    return {
        'date': day,
        'words': words,
        'markdown': markdown,
        'source': gh.lesson_path(day),
        'image': 'images/daily/' + name,
        'sha256': sha256(markdown.encode()).hexdigest(),
    }


class Book:
    def __init__(self, snapshot: gh.Snapshot):
        self.snap = snapshot
        self.index = snapshot.read(gh.INDEX).decode('utf-8')
        self.review = snapshot.read(gh.REVIEW).decode('utf-8')
        self.history, self.issue = indices.read_history(self.index, self.review)
        self.used = {w for words in self.history.values() for w in words}
        self.latest = max(self.history)
        paths = {p for p in snapshot.files if p.startswith(gh.LESSONS) and p.endswith('.md')}
        if paths != {gh.lesson_path(day) for day in self.history}:
            raise ValueError('词表日期与两份索引不一致，停止写入')

    def pool(self, day):
        return lesson.candidates(json.loads(self.snap.read(gh.VOCAB)), self.used, day)

    def status(self, day):
        gh.lesson_path(day)
        if day in self.history:
            self.material(day)
            return 'in_repository'
        if day <= self.latest:
            raise ValueError('历史缺日不允许自动回填')
        date_stamp = day.replace('-', '')
        if any(p.startswith(gh.SCENES) and (date_stamp in p or day in p) for p in self.snap.files):
            raise ValueError('该日已有图片但缺少课件，请先人工核对')
        return 'ready'

    def material(self, day):
        if day not in self.history:
            raise ValueError('该日不在仓库已发布材料中')
        markdown = self.snap.read(gh.lesson_path(day)).decode('utf-8')
        lesson_data = validate_source(day, markdown, self.history[day])
        image = self.snap.read(gh.image_path(lesson_data['image'].split('/')[-1]))
        providers.check_png(image)
        return lesson_data, image

    def summary(self, day):
        state = self.status(day)
        result = dict(
            date=day,
            state=state,
            head=self.snap.head,
            latest=self.latest,
            lessons=len(self.history),
            unique_words=len(self.used),
            max_issue=self.issue,
        )
        if state == 'ready':
            remaining = lesson.unused_words(json.loads(self.snap.read(gh.VOCAB)), self.used)
            result.update(
                candidate_count=len(self.pool(day)),
                available_terms=len(remaining),
                remaining_full_sets=len(remaining) // 20,
            )
        return result


def replay(before: Book, after: Book, day: str):
    """Rebuild a real historical day without invoking a provider or changing any file."""
    if before.status(day) != 'ready' or after.latest != day:
        raise ValueError('回放范围不正确')
    current, image = after.material(day)
    new_index, new_review = indices.add_lesson(
        before.index, before.review, day=day, lesson_md=current['markdown'], words=current['words']
    )
    history, issue = indices.read_history(new_index, new_review)
    if (history, issue) != (after.history, after.issue):
        raise ValueError('回放后，两份索引与实际发布结果不一致')
    old = before.review[before.review.index('## ' + before.latest) :]
    if old not in new_review:
        raise ValueError('原有复习正文被意外改写')
    return dict(
        date=day,
        semantic_match=True,
        preserved_previous_body=True,
        count=sum(map(len, history.values())),
        issue=issue,
        terms=len(current['words']),
        image_bytes=len(image),
        image_dimensions=providers.check_png(image),
        markdown_sha256=current['sha256'],
        mode='historical-replay',
    )


def fetch_site(path: str) -> bytes:
    return gh.transfer(
        Request(
            gh.SITE + quote(path),
            headers={
                'User-Agent': 'CET6-Verify/1.0',
                'Cache-Control': 'no-cache',
                'Accept-Encoding': 'gzip',
            },
        ),
        timeout=65,
    )


def verify_site(book: Book, day: str):
    current, image = book.material(day)
    site = json.loads(fetch_site('data/daily_words.json'))
    lessons = site['lessons']
    if (
        not lessons
        or lessons[0]['date'] != book.latest
        or len(lessons) != len(book.history)
        or {d['date'] for d in lessons} != set(book.history)
        or site['total_words'] != len(book.used)
        or site['review_window'] != book.review
    ):
        raise ValueError('网站的日期、累计数据或复习窗口尚未与仓库一致')
    for item in lessons:
        words = [lesson.norm(w['word']) for w in item['words']]
        if len(words) != 20 or set(words) != set(book.history[item['date']]):
            raise ValueError('网页历史词条与索引不符')
    published = next(x for x in lessons if x['date'] == day)
    if any(published.get(k) != current[k] for k in ('markdown', 'sha256', 'words', 'image')):
        raise ValueError('当期正文、词条或图片引用不匹配')
    if fetch_site(current['image']) != image:
        raise ValueError('网站配图尚未与仓库一致')
    return dict(
        date=day,
        head=book.snap.head,
        matched=day,
        latest=book.latest,
        total=len(book.used),
        count=len(lessons),
        png_verified=True,
        review_verified=True,
        markdown_verified=True,
        mode='published-site',
    )
