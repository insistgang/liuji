#!/usr/bin/env python3
"""Automated daily runner for CET-6 cloud generation and GitHub Pages publishing.

Runs once per day at 08:40 Asia/Shanghai via systemd timer, then exits (0 MB idle RAM).
Preserves every safety invariant from cet6_cloud.py:
- Idempotent skip if today's lesson is already in main (zero API calls).
- Persistent per-stage checkpoints and single-attempt paid request markers (no double billing).
- Round-trip verification through export_frontend_daily_words before publishing.
- Single-repo SSH Deploy Key push (port 22 -> 443 fallback), committing only the 4 lesson files.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cet6_cloud as cloud
import cet6_github as gh
import cet6_lesson as lesson

BJT = ZoneInfo('Asia/Shanghai')


def build_client(args) -> gh.GitHub:
    if args.checkout:
        return gh.Checkout(args.checkout)
    if args.transport == 'api':
        return gh.GitHub(os.environ.get('CET6_GITHUB_TOKEN'))
    return gh.GitSSH(
        Path(args.repo_dir),
        key_path=Path(args.ssh_key) if args.ssh_key else None,
        known_hosts=Path(args.known_hosts) if args.known_hosts else None,
        repo_slug=os.environ.get('CET6_REPO_SLUG', gh.REPO).strip() or gh.REPO,
        git_name=os.environ.get('CET6_GIT_NAME', 'cet6-cloud').strip() or 'cet6-cloud',
        git_email=(
            os.environ.get('CET6_GIT_EMAIL', 'cet6-cloud@users.noreply.github.com').strip()
            or 'cet6-cloud@users.noreply.github.com'
        ),
        remote_override=args.remote_override,
    )


def run_daily(
    client: gh.GitHub,
    day: str,
    state_dir: Path,
    *,
    tencent: str | None,
    flare: str | None,
    confirm_cost: bool,
    dry_run: bool = False,
) -> dict:
    check = cloud.execute(client, 'check', day)
    if check['state'] == 'in_repository':
        return {
            'skipped': True,
            'reason': '当日材料已在主分支，未调用模型或写入',
            'date': day,
            'head': check['head'],
            'lessons': check['lessons'],
            'unique_words': check['unique_words'],
        }

    text_res = cloud.execute(
        client,
        'text',
        day,
        state_dir,
        tencent=tencent,
        confirm_cost=confirm_cost,
        fallback_model=lesson.FALLBACK_MODEL,
    )
    if text_res.get('skipped'):
        return text_res

    image_res = cloud.execute(
        client, 'image', day, state_dir, flare=flare, confirm_cost=confirm_cost
    )
    if image_res.get('skipped'):
        return image_res

    review_res = cloud.execute(client, 'review', day, state_dir)
    if review_res.get('skipped'):
        return review_res

    if dry_run:
        return {
            'date': day,
            'step': 'dry-run-reviewed',
            'issue': review_res['issue'],
            'count': review_res['count'],
            'credits': text_res.get('credits'),
            'dimensions': image_res.get('dimensions'),
            'digest': review_res['digest'],
        }

    pub_res = cloud.execute(
        client, 'publish', day, state_dir, approve=review_res['digest']
    )
    return {
        'date': day,
        'step': 'published',
        'issue': review_res['issue'],
        'count': review_res['count'],
        'credits': text_res.get('credits'),
        'dimensions': image_res.get('dimensions'),
        'commit': pub_res['commit'],
        'base': pub_res['base'],
        'digest': review_res['digest'],
    }


def main(argv=None) -> int:
    today = datetime.now(BJT).date().isoformat()
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=('run', 'probe', 'check', 'verify'), default='run', nargs='?')
    p.add_argument('--date', default=today, help='北京时间 YYYY-MM-DD（默认当天）')
    p.add_argument(
        '--state-dir',
        type=Path,
        default=Path(os.environ.get('CET6_STATE_DIR', '/var/lib/cet6-cloud/runs')),
    )
    p.add_argument(
        '--repo-dir',
        type=Path,
        default=Path(os.environ.get('CET6_REPO_DIR', '/var/lib/cet6-cloud/repo')),
    )
    p.add_argument(
        '--ssh-key',
        default=os.environ.get('CET6_SSH_KEY', '/etc/cet6-cloud/github-deploy.key'),
    )
    p.add_argument(
        '--known-hosts',
        default=os.environ.get('CET6_KNOWN_HOSTS', '/etc/cet6-cloud/github-known-hosts'),
    )
    p.add_argument('--transport', choices=('ssh', 'api'), default='ssh')
    p.add_argument('--checkout', type=Path, help='离线本地仓库（仅 check）')
    p.add_argument('--remote-override', help=argparse.SUPPRESS)
    p.add_argument('--dry-run', action='store_true', help='生成并验收四份文件但不推送')
    p.add_argument('--confirm-cost', action='store_true', help='显式确认允许发起付费 API 调用')
    args = p.parse_args(argv)

    try:
        client = build_client(args)
        if args.mode == 'check':
            result = cloud.execute(client, 'check', args.date)
        elif args.mode == 'verify':
            result = cloud.execute(client, 'verify', args.date)
        elif args.mode == 'probe':
            result = cloud.execute(
                client,
                'probe',
                args.date,
                args.state_dir,
                tencent=os.environ.get('CODEBUDDY_API_KEY'),
                confirm_cost=args.confirm_cost,
            )
        else:
            if args.date != today:
                raise ValueError('自动日更只允许处理北京时间当天')
            result = run_daily(
                client,
                args.date,
                args.state_dir,
                tencent=os.environ.get('CODEBUDDY_API_KEY'),
                flare=os.environ.get('LIUJI_IMAGE_API_KEY'),
                confirm_cost=args.confirm_cost,
                dry_run=args.dry_run,
            )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        detail = str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
        print('停止，未自动重试。' + detail, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
