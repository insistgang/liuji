"""Validate and publish locally generated daily lessons without unrelated changes."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
# 只提交真源目录；前端导出 JSON 与配图副本由 export_frontend_daily_words.py 生成，
# 已在 .gitignore 中排除，由 CI 构建时重新生成。
SCOPE = ['每日英语单词']
PREFIX = 'chore: 发布每日英语词表 '

# 允许随词表一起推送的提交标题前缀。自动词表提交之外，
# SOP 自身的修复/加固提交也必须能推出去——否则一旦这类提交卡在本地，
# 兜底任务的补发就会被"非自动词表提交尚未推送"拦死，形成新的死锁。
# 注意：无论标题如何，范围外的文件一律拒绝，安全边界不变。
PUSHABLE_PREFIXES = (
    PREFIX,
    'fix(单词SOP)',
    'feat(单词SOP)',
    'chore(单词SOP)',
    'refactor(单词SOP)',
)


TRANSPORT_ERRORS = ('Connection closed', 'Could not read from remote repository',
                    'Connection timed out', 'Connection refused', 'Permission denied (publickey)',
                    'ssh: connect to host', 'port 22', 'port 443', 'SSL_ERROR_SYSCALL',
                    'Could not resolve host', 'early EOF', 'kex_exchange_identification')

# 推送通道优先级：SSH over 443 → SSH 22 → HTTPS。
# 本机网络下 github.com:443 与 22 端口都会被中间设备拦截，ssh.github.com:443 最稳；
# 而 launchd 环境默认不带代理变量，所以必须显式指定 ssh.github.com 而不是依赖 remote 配置。
SSH_443_URL = 'ssh://git@ssh.github.com:443/insistgang/liuji.git'
SSH_22_URL = 'git@github.com:insistgang/liuji.git'
HTTPS_URL = 'https://github.com/insistgang/liuji.git'

SSH_443_CMD = ('ssh -o BatchMode=yes -o ConnectTimeout=15 -p 443 '
               '-o HostName=ssh.github.com')
SSH_22_CMD = 'ssh -o BatchMode=yes -o ConnectTimeout=15'


def _exec(prefix: list[str], args: tuple[str, ...]) -> str:
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    result = subprocess.run(['git', '-c', 'core.quotePath=false', *prefix, *args],
                            cwd=PROJECT, text=True, capture_output=True, timeout=180, env=env)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def _is_transport_error(error: RuntimeError) -> bool:
    text = str(error)
    return any(hint in text for hint in TRANSPORT_ERRORS) or text.startswith('fatal: remote error')


def _network_prefix(url: str, ssh_cmd: str) -> list[str]:
    """构造把 origin 远端改写到指定 URL 的 git -c 参数。"""
    return [
        '-c', f'url.{url}.insteadOf=origin',
        '-c', f'url.{url}.insteadOf={HTTPS_URL}',
        '-c', f'url.{url}.insteadOf={SSH_443_URL}',
        '-c', f'url.{url}.insteadOf={SSH_22_URL}',
        '-c', f'core.sshCommand={ssh_cmd}',
    ]


def git(*args: str, network: bool = False) -> str:
    """网络命令按「SSH 443 → SSH 22 → HTTPS」依次回退。

    本机实测：github.com:443 被代理拦截（SSL_ERROR_SYSCALL）、
    22 端口 banner 超时，而 ssh.github.com:443 稳定可用。
    只对 fetch/push 这类网络命令回退，本地命令失败一律按原样抛错。
    """
    if not network:
        return _exec([], args)

    # 第一级：SSH over 443
    try:
        return _exec(_network_prefix(SSH_443_URL, SSH_443_CMD), args)
    except RuntimeError as error:
        if not _is_transport_error(error):
            raise
        print(f'SSH 443 通道不可用（{str(error).splitlines()[0]}），回退 SSH 22 重试。',
              file=sys.stderr, flush=True)

    # 第二级：SSH 22
    try:
        return _exec(_network_prefix(SSH_22_URL, SSH_22_CMD), args)
    except RuntimeError as error:
        if not _is_transport_error(error):
            raise
        print(f'SSH 22 通道不可用（{str(error).splitlines()[0]}），回退 HTTPS 重试。',
              file=sys.stderr, flush=True)

    # 第三级：HTTPS
    return _exec([], args)



def validate(date: str) -> None:
    source = PROJECT / '每日英语单词'
    lesson = source / '历期词表' / f'{date}-每日英语单词20个.md'
    if not lesson.is_file():
        raise ValueError(f'等待当天词表：{lesson.name}')
    text = lesson.read_text(encoding='utf-8')
    refs = re.findall(r'!\[[^]]*\]\(\.\./场景配图/([^)]+)\)', text)
    if not refs:
        raise ValueError('当天词表尚未引用场景配图，等待生成完成')
    for name in refs:
        path = source / '场景配图' / name
        if Path(name).name != name or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f'配图缺失或路径异常：{name}')
    if not (source / '每日20词-复习窗口.md').is_file():
        raise ValueError('累计复习窗口缺失')


def in_scope(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + '/') for prefix in SCOPE)


def in_push_scope(path: str) -> bool:
    """允许随词表一起推送的路径范围。

    词表真源之外，还包含发布管线自身的脚本——SOP 的修复提交必须能推出去，
    否则一旦卡在本地，兜底补发就会被安全校验拦死。
    """
    if in_scope(path):
        return True
    return path.startswith('backend/scripts/publish_daily_words.py') \
        or path.startswith('backend/scripts/export_frontend_daily_words.py')


def available_dates() -> list[str]:
    """词表真源里已存在的日期，升序。"""
    source = PROJECT / '每日英语单词' / '历期词表'
    return sorted(p.name[:10] for p in source.glob('*-每日英语单词20个.md'))


def published_dates(ref: str = 'HEAD') -> set[str]:
    """某个 git 引用里已入库的词表日期集合。

    判定依据是词表文件本身是否已入库，而不是提交信息格式——早期日期由
    feat/docs 批量入库，逐日发布从 11-05 起才用 PREFIX 提交，两种都算数。

    ref 默认为本地 HEAD；断档自愈需要以远端为准（本地提交了但没推上去时，
    HEAD 里有、远端里没有，缺口只有对着 origin/main 看才看得出来）。
    """
    result: set[str] = set()
    listing = git('-c', 'core.quotePath=false', 'ls-tree', '-r', '--name-only', ref,
                  '--', '每日英语单词/历期词表')
    for line in listing.splitlines():
        name = line.strip().rsplit('/', 1)[-1]
        if name.endswith('-每日英语单词20个.md'):
            date = name[:10]
            if len(date) == 10:
                result.add(date)
    return result


def pending_dates() -> list[str]:
    """真源里有词表、但远端还没发布的日期，升序。

    优先用 origin/main 判定；取不到远端时退回本地 HEAD，
    避免在离线环境下把所有日期都误判成待补发。
    """
    try:
        remote = published_dates('origin/main')
    except (RuntimeError, subprocess.SubprocessError):
        remote = published_dates('HEAD')
    if not remote:
        remote = published_dates('HEAD')
    return [d for d in available_dates() if d not in remote]


def date_scope(date: str) -> list[str]:
    """提交范围：当期词表 + 当期配图 + 两份累积索引。

    累积索引（复习窗口、已推荐索引）必须随任一期一起提交，
    否则前台与真源会脱节；但配图目录整体纳入，保证当期新图不漏。
    """
    return [f'{SCOPE[0]}/历期词表/{date}-每日英语单词20个.md',
            f'{SCOPE[0]}/场景配图/',
            f'{SCOPE[0]}/每日20词-复习窗口.md',
            f'{SCOPE[0]}/已推荐单词索引.md']


def publish(date: str, dry_run: bool = False) -> None:
    validate(date)
    subprocess.run([sys.executable, str(PROJECT / 'backend/scripts/export_frontend_daily_words.py')],
                   cwd=PROJECT, check=True, timeout=120)
    if dry_run:
        print(f'校验通过：{date}；dry-run 不提交、不推送。')
        return
    if git('branch', '--show-current') != 'main':
        raise ValueError('当前不在 main，拒绝自动切换分支')
    if git('diff', '--cached', '--name-only'):
        raise ValueError('暂存区已有改动，拒绝混入自动提交')
    git('fetch', 'origin', 'main', network=True)
    behind = int(git('rev-list', '--count', 'HEAD..origin/main'))
    if behind:
        raise ValueError('远端有尚未合入的提交，需要人工检查；不自动覆盖本地文件')
    for sha in git('rev-list', 'origin/main..HEAD').splitlines():
        subject = git('show', '-s', '--format=%s', sha)
        if not subject.startswith(PUSHABLE_PREFIXES):
            raise ValueError(f'有非词表提交尚未推送，拒绝顺带上传：{subject[:60]}')
        paths = git('diff-tree', '--no-commit-id', '--name-only', '-r', sha).splitlines()
        if not all(in_push_scope(path) for path in paths):
            raise ValueError('待推提交包含范围外文件')

    # 工作区有改动才提交；没有改动但本地领先远端时，说明提交已在本地做好、
    # 只是没推上去（正是断档自愈要处理的情况），此时直接推送已有提交。
    dirty = bool(git('status', '--porcelain', '--', *SCOPE))
    ahead = int(git('rev-list', '--count', 'origin/main..HEAD'))
    if not dirty and not ahead:
        print(f'{date} 没有词表或配图改动，跳过本次发布。')
        return

    if dirty:
        git('add', '--', *date_scope(date))
        staged = git('-c', 'core.quotePath=false', 'diff', '--cached', '--name-only').splitlines()
        if not all(in_scope(path) for path in staged):
            raise ValueError('暂存文件越界，停止发布')
        if staged:
            git('diff', '--cached', '--check')
            git('commit', '-m', PREFIX + date)
    else:
        print(f'{date} 工作区无改动，但本地有 {ahead} 个提交未推送，直接推送已有提交。')

    git('push', 'origin', 'main:main', network=True)
    sha = git('rev-parse', 'HEAD')
    print(f'推送成功：{date} {sha}。GitHub Actions 将构建和发布；推送成功不等于部署成功。')


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--now', action='store_true', help='忽略11点时间限制，手动发布')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--date', help='明确指定已有词表日期，用于手动校验或补发')
    parser.add_argument('--backfill', action='store_true',
                        help='补发所有尚未发布的词表日期（按日期升序逐日提交推送）')
    parser.add_argument('--list-pending', action='store_true',
                        help='只列出尚未发布的词表日期，不做任何写入')
    args = parser.parse_args()
    now = datetime.now().astimezone()
    print(now.isoformat(timespec='seconds'), flush=True)
    if not args.now and not args.dry_run and not args.date and not args.backfill \
            and not args.list_pending and now.hour < 11:
        print('尚未到本机时间11点，跳过。')
        return 0
    state_dir = PROJECT / '.git/daily-publish'
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / 'lock').open('w') as lock, (state_dir / 'content').open('w') as content_lock:
        fcntl.flock(content_lock, fcntl.LOCK_EX)

        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('已有发布进程，跳过。')
            return 0
        try:
            if args.list_pending:
                pending = pending_dates()
                print('尚未发布的词表日期：' + ('、'.join(pending) if pending else '无'))
                return 0
            if args.backfill:
                pending = pending_dates()
                if not pending:
                    print('没有待补发的词表日期。')
                    return 0
                print(f'开始补发 {len(pending)} 个日期：{"、".join(pending)}', flush=True)
                for day in pending:
                    print(f'--- 补发 {day} ---', flush=True)
                    publish(day, args.dry_run)
                print(f'补发完成：{"、".join(pending)}', flush=True)
                return 0
            date = args.date or now.date().isoformat()
            datetime.strptime(date, '%Y-%m-%d')
            # 缺口自愈：真源里已有词表但还没发布的日期，先按日期升序补齐，
            # 避免"当天缺一天 → 之后每天都是同样的报错"这种静默卡死。
            missing = pending_dates()
            if missing:
                print(f'检测到断档，开始补发：{"、".join(missing)}', flush=True)
                for day in missing:
                    print(f'--- 补发 {day} ---', flush=True)
                    try:
                        publish(day, args.dry_run)
                    except (ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        # 单日补发失败不阻断后续日期与当天发布
                        print(f'补发 {day} 失败：{error}', file=sys.stderr, flush=True)
            publish(date, args.dry_run)
            if not args.dry_run:
                (state_dir / 'last-success.json').write_text(json.dumps({
                    'date': date, 'pushed_at': now.isoformat(), 'sha': git('rev-parse', 'HEAD')
                }), encoding='utf-8')
            return 0
        except (ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f'发布未完成：{error}', file=sys.stderr)
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
