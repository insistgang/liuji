"""Single-date foreground operations for the CET-6 handover. No scheduler or daemon."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import cet6_acceptance as acceptance
import cet6_github as gh
import cet6_indices as indices
import cet6_lesson as lesson
import cet6_providers as providers


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n').encode()


@contextmanager
def day_lock(root: Path, day: str):
    gh.lesson_path(day)
    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink() or folder.resolve().parent != root.resolve():
        raise ValueError('工作目录不正确')
    with (folder / 'run.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('已有同日操作运行中') from None
        yield folder


def store_once(path: Path, content: bytes):
    """Publish only complete files and never overwrite a previous checkpoint."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def claim(folder, stage, target):
    marker = folder / (stage + '.request')
    try:
        store_once(marker, encoded({'operation': stage, 'target': target}))
    except FileExistsError:
        raise RuntimeError('已受理过此步骤。请核对上游结果后人工处理，未发起第二次请求') from None


def match(path, data):
    if path.is_symlink():
        raise ValueError('拒绝使用软链接作为检查点')
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('输入或已保存结果发生变化，请重新核对')
    else:
        store_once(path, data)


def build_bundle(book, day, draft, png):
    """The generated Markdown must round-trip through the actual website parser."""
    lesson.validate(draft, set(book.pool(day)))
    providers.check_png(png)
    name = f'gpt-image-2.5-flare-{day.replace("-", "")}-{sha256(png).hexdigest()[:12]}.png'
    markdown, words = lesson.render(draft, day, book.issue + 1, name, len(book.used))
    exported = acceptance.validate_source(day, markdown, [w['word'] for w in words])
    if any(any(row[k] != word[k] for k in word) for row, word in zip(exported['words'], words)):
        raise ValueError('网站解析器不能完整读回本期内容')
    index, review = indices.add_lesson(book.index, book.review, day=day, lesson_md=markdown, words=words)
    if '(场景配图/' + name + ')' not in review or review.count('(场景配图/' + name + ')') != 1:
        raise ValueError('复习窗口中未找到唯一的本期配图')
    return {
        gh.lesson_path(day): markdown.encode(),
        gh.INDEX: index.encode(),
        gh.REVIEW: review.encode(),
        gh.image_path(name): png,
    }


def bundle_digest(files):
    return sha256(encoded({k: sha256(v).hexdigest() for k, v in files.items()})).hexdigest()


def _can_charge(client, book, key, confirm_cost):
    if not confirm_cost or not key:
        raise ValueError('此步骤需要明确的用量许可及专用授权')
    if client.current() != book.snap.head:
        raise ValueError('仓库已变化，未提交请求')


def _text(
    folder, day, book, client, tencent, confirm_cost, *, probe=False, fallback_model=None
):
    output = folder / ('probe.json' if probe else 'draft.json')
    allowed_models = {lesson.MODEL, lesson.FALLBACK_MODEL} if fallback_model else {lesson.MODEL}
    if not output.exists():
        _can_charge(client, book, tencent, confirm_cost)
        if not shutil.which('codebuddy-lowmem'):
            raise RuntimeError('未安装核准的腾讯低内存 CLI')
        prompt = (
            '只回复一个 JSON 对象 {"ok":true}，不要调用工具。'
            if probe
            else lesson.text_prompt(book.pool(day), day)
        )
        claim(folder, 'probe' if probe else 'text', lesson.MODEL)
        if fallback_model:
            data, meta = providers.generate_text(prompt, tencent, fallback_model=fallback_model)
        else:
            data, meta = providers.generate_text(prompt, tencent)
        if meta.get('model') not in allowed_models:
            raise ValueError('模型不匹配')
        if probe:
            if data != {'ok': True}:
                raise ValueError('小额核对未通过')
        else:
            lesson.validate(data, set(book.pool(day)))
        store_once(output, encoded({'payload': data, 'usage': meta}))
    loaded = json.loads(output.read_bytes())
    match(folder / (output.stem + '.sha256'), sha256(output.read_bytes()).hexdigest().encode())
    return dict(date=day, step=output.stem, **loaded['usage'])


def _read_draft(folder, book, day):
    raw = (folder / 'draft.json').read_bytes()
    if (folder / 'draft.sha256').read_text() != sha256(raw).hexdigest():
        raise ValueError('候选正文发生变化')
    record = json.loads(raw)
    draft = record['payload']
    usage = record['usage']
    if usage.get('model') not in (lesson.MODEL, lesson.FALLBACK_MODEL) or usage.get('credits') is None:
        raise ValueError('尚未核准腾讯返回的模型和积分，停止后续操作')
    lesson.validate(draft, set(book.pool(day)))
    return draft, usage['credits']


def execute(
    client,
    action,
    day,
    root=None,
    *,
    tencent=None,
    flare=None,
    confirm_cost=False,
    approve=None,
    base=None,
    head=None,
    fallback_model=None,
):
    gh.lesson_path(day)
    if action != 'replay' and (base or head):
        raise ValueError('仅历史回放允许指定版本')
    book = acceptance.Book(client.snapshot(gh.object_id(head) if head else 'main'))
    if action == 'check':
        return book.summary(day)
    if action == 'verify':
        return acceptance.verify_site(book, day)
    if action == 'replay':
        if not base:
            raise ValueError('历史验证需要上一期基线提交')
        return acceptance.replay(acceptance.Book(client.snapshot(gh.object_id(base))), book, day)
    if action not in ('probe', 'text', 'image', 'review', 'publish') or root is None:
        raise ValueError('必须明确指定单次操作和独立状态目录')
    if action != 'probe' and book.status(day) != 'ready':
        return dict(
            skipped=True, reason='当日材料已在主分支，未调用模型或写入', date=day, head=book.snap.head
        )
    with day_lock(root, day) as folder:
        if action == 'probe':
            return _text(folder, day, book, client, tencent, confirm_cost, probe=True)
        # A new unrelated site commit is acceptable only when all inputs are identical.
        sources = {p: book.snap.files[p] for p in (gh.INDEX, gh.REVIEW, gh.VOCAB)}
        match(folder / 'inputs.json', encoded(sources))
        if action == 'text':
            return _text(
                folder,
                day,
                book,
                client,
                tencent,
                confirm_cost,
                fallback_model=fallback_model,
            )
        draft, credits = _read_draft(folder, book, day)
        image_path = folder / 'scene.png'
        if action == 'image' and not image_path.exists():
            _can_charge(client, book, flare, confirm_cost)
            prompt = lesson.image_prompt(draft)
            claim(folder, 'image', lesson.IMAGE_MODEL)
            png = providers.generate_image(prompt, flare)
            providers.check_png(png)
            store_once(image_path, png)
        image = image_path.read_bytes()
        size = providers.check_png(image)
        if action == 'image':
            match(folder / 'scene.sha256', sha256(image).hexdigest().encode())
            return dict(date=day, step='image', model=lesson.IMAGE_MODEL, dimensions=size)
        if (folder / 'scene.sha256').read_text() != sha256(image).hexdigest():
            raise ValueError('配图发生变化，停止发布')
        files = build_bundle(book, day, draft, image)
        digest = bundle_digest(files)
        review = folder / 'review'
        if action == 'review':
            review.mkdir(exist_ok=True)
            for rel, data in files.items():
                out = review / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                match(out, data)
            match(folder / 'review.sha256', digest.encode())
            return dict(
                date=day,
                issue=book.issue + 1,
                count=len(book.used) + 20,
                credits=credits,
                dimensions=size,
                step='review',
                digest=digest,
                review=str(review),
                status='仅供检查，尚未获准发布',
            )
        if (
            not client.token
            or not approve
            or approve != digest
            or (folder / 'review.sha256').read_text() != digest
        ):
            raise ValueError('发布需要授权，且人工核对的四文件摘要必须完全匹配')
        if any((review / rel).read_bytes() != data for rel, data in files.items()):
            raise ValueError('已审阅的文件被改动，停止发布')
        if client.current() != book.snap.head:
            raise ValueError('主分支已经变化，先重新核对')
        claim(folder, 'publish', digest)
        commit = client.publish(book.snap, day, files)
        record = dict(
            date=day,
            step='submitted',
            commit=commit,
            base=book.snap.head,
            digest=digest,
            status='只确认仓库提交，仍需检查 Pages',
        )
        store_once(folder / 'publication.json', encoded(record))
        return record


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        'action', choices=('check', 'verify', 'replay', 'probe', 'text', 'image', 'review', 'publish')
    )
    p.add_argument('--date', required=True, help='北京时间 YYYY-MM-DD')
    p.add_argument('--base', help='仅历史回放使用的上期提交')
    p.add_argument('--head', help='历史回放的目标提交，默认取主分支')
    p.add_argument('--checkout', type=Path, help='仅 check / replay 可指定现有 Git 仓库，在本地只读核对')
    p.add_argument('--state-dir', type=Path, help='仅使用专用、持久且不在仓库内的工作目录')
    p.add_argument('--confirm-cost', action='store_true', help='本次请求的额度和费用已获许可')
    p.add_argument('--approve-digest', help='人工核对四份待发布内容后确认的完整摘要')
    args = p.parse_args(argv)
    if args.checkout and args.action not in ('check', 'replay'):
        p.error('本地快照仅用于只读检查或历史回放')
    if (
        args.action in ('probe', 'text', 'image', 'publish')
        and args.date != datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    ):
        p.error('正式操作只处理北京时间当天，历史日期请使用 replay 或 verify')
    if args.action in ('text', 'image', 'probe', 'review', 'publish'):
        if not args.state_dir or not args.state_dir.is_absolute():
            p.error('必须指定隔离的状态目录绝对路径')
        state = args.state_dir.resolve()
        if any((d / '.git').exists() for d in (state, *state.parents)):
            p.error('状态文件不得写入 Git 仓库')
    if args.action == 'publish' and not args.approve_digest:
        p.error('必须指定已验收的内容摘要')
    # No implicit gh/ssh/browser identity. Each provider sees only its own credential.
    token = os.environ.get('CET6_GITHUB_TOKEN') if args.action == 'publish' else None
    try:
        report = execute(
            gh.Checkout(args.checkout) if args.checkout else gh.GitHub(token),
            args.action,
            args.date,
            args.state_dir,
            tencent=os.environ.get('CODEBUDDY_API_KEY') if args.action in ('probe', 'text') else None,
            flare=os.environ.get('LIUJI_IMAGE_API_KEY') if args.action == 'image' else None,
            confirm_cost=args.confirm_cost,
            approve=args.approve_digest,
            base=args.base,
            head=args.head,
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        detail = str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
        print('停止，未自动重试。' + detail, file=sys.stderr)
        return 1
    if args.checkout:
        report['source'] = 'local-checkout'
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
