"""A single-repository adapter. GETs are pinned, publication advances main once."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

REPO = 'insistgang/liuji'
API = f'https://api.github.com/repos/{REPO}/'
SITE = 'https://insistgang.top/liuji/'
SOURCE = '每日英语单词/'
INDEX = SOURCE + '已推荐单词索引.md'
REVIEW = SOURCE + '每日20词-复习窗口.md'
VOCAB = 'backend/data/cet6_vocabulary.json'
SCENES = SOURCE + '场景配图/'
LESSONS = SOURCE + '历期词表/'
MAX_FILE = 24 * 1024 * 1024


def lesson_path(day: str) -> str:
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('需要 YYYY-MM-DD 日期')
    return LESSONS + day + '-每日英语单词20个.md'


def image_path(name: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{1,156}\.png', name):
        raise ValueError('不允许的图片文件名')
    return SCENES + name


def blob_id(data: bytes) -> str:
    """Match Git's object ID for raw file bytes."""
    return hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()


def object_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value):
        raise ValueError('Git 对象编号无效')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('服务返回重定向，已停止')


def transfer(req, *, timeout=32, limit=MAX_FILE) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise RuntimeError('响应超出大小限制')
            if response.headers.get('Content-Encoding', '').lower() == 'gzip':
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as zipped:
                    data = zipped.read(limit + 1)
                if len(data) > limit:
                    raise RuntimeError('解压后的响应过大')
            return data
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (403, 429) and (exc.headers or {}).get('X-RateLimit-Remaining') == '0':
            raise RuntimeError('读取额度已用尽，状态未知；待恢复后只重新核对，不重做本期') from None
        raise RuntimeError(f'请求失败，HTTP {exc.code}') from None
    except (OSError, EOFError, TimeoutError, urllib.error.URLError) as exc:
        raise RuntimeError('请求未完成：' + type(exc).__name__) from None


@dataclass
class Snapshot:
    repo: 'GitHub'
    head: str
    tree: str
    files: dict[str, str]
    cache: dict[str, bytes] = field(default_factory=dict, repr=False)

    def read(self, path: str) -> bytes:
        if path not in self.files:
            raise ValueError('仓库快照缺少要求的文件')
        if path not in self.cache:
            sha = self.files[path]
            data = self.repo.request('GET', 'git/blobs/' + object_id(sha), raw=True)
            if blob_id(data) != sha:
                raise ValueError('下载内容与指定版本不匹配')
            self.cache[path] = data
        return self.cache[path]


class GitHub:
    def __init__(self, token: str | None = None):
        self.token = token

    def request(self, method: str, path: str, body=None, *, raw=False):
        if method != 'GET' and not self.token:
            raise ValueError('缺少本仓库的独立写入授权')
        headers = {
            'User-Agent': 'CET6-Lesson/1.0',
            'Accept-Encoding': 'gzip',
            'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
        }
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
        response = transfer(req)
        return response if raw else json.loads(response)

    def current(self) -> str:
        return object_id(self.request('GET', 'commits/main')['sha'])

    def snapshot(self, ref='main') -> Snapshot:
        if ref != 'main':
            object_id(ref)
        commit = self.request('GET', 'commits/' + ref)
        head = object_id(commit['sha'])
        if ref != 'main' and head != ref:
            raise ValueError('提交版本发生变化')
        tree = object_id(commit['commit']['tree']['sha'])
        listing = self.request('GET', 'git/trees/' + tree + '?recursive=1')
        if listing.get('truncated') is not False or listing['sha'] != tree:
            raise ValueError('仓库文件树不完整')
        files = {}
        for item in listing['tree']:
            path = item['path']
            if not (path.startswith(SOURCE) or path == VOCAB):
                continue
            if item['type'] == 'tree':
                continue
            if item['type'] != 'blob' or item['mode'] not in ('100644', '100755') or path in files:
                raise ValueError('词库含重复文件或非普通文件')
            files[path] = object_id(item['sha'])
        if not {INDEX, REVIEW, VOCAB}.issubset(files):
            raise ValueError('仓库缺少词库或索引')
        return Snapshot(self, head, tree, files)

    def publish(self, snap: Snapshot, day: str, payload: dict[str, bytes]) -> str:
        """The caller supplies a previously reviewed, locally revalidated bundle."""
        if not self.token or snap.repo is not self:
            raise ValueError('缺少写入授权或快照不属于本次操作')
        lesson = lesson_path(day)
        images = [p for p in payload if p.startswith(SCENES)]
        if len(images) != 1 or set(payload) != {INDEX, REVIEW, lesson, *images}:
            raise ValueError('只能同时提交当天的四份文件')
        image = images[0]
        stamp = day.replace('-', '')
        if not re.fullmatch(
            re.escape(SCENES) + r'gpt-image-2\.5-flare-' + stamp + r'-[0-9a-f]{12,64}\.png', image
        ):
            raise ValueError('配图日期或名称错误')
        if any(
            p.startswith((LESSONS + day, SCENES + 'gpt-image-2.5-flare-' + stamp + '-'))
            for p in snap.files
        ):
            raise ValueError('同日材料已经存在，拒绝覆盖')
        if any(not isinstance(v, bytes) or not v or len(v) > MAX_FILE for v in payload.values()):
            raise ValueError('文件为空或过大')
        if self.current() != snap.head:
            raise ValueError('远端领先，停止提交并重新核对当天记录')
        entries = []
        for path, data in sorted(payload.items()):
            blob = self.request(
                'POST',
                'git/blobs',
                {'encoding': 'base64', 'content': base64.b64encode(data).decode('ascii')},
            )
            if blob.get('sha') != blob_id(data):
                raise RuntimeError('上传结果与已检查材料不一致，未推进分支')
            entries.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
        tree = object_id(
            self.request('POST', 'git/trees', {'base_tree': snap.tree, 'tree': entries})['sha']
        )
        new = object_id(
            self.request(
                'POST',
                'git/commits',
                {'tree': tree, 'parents': [snap.head], 'message': f'chore: 发布每日英语词表 {day}'},
            )['sha']
        )
        try:
            updated = self.request('PATCH', 'git/refs/heads/main', {'sha': new, 'force': False})
            if updated['object']['sha'] != new:
                raise RuntimeError('分支更新结果不一致')
        except (RuntimeError, ValueError, KeyError, TypeError):
            # A connection can drop *after* a successful write. Never issue another PATCH.
            if self.current() != new:
                raise RuntimeError('更新未确认，请核对线上提交，禁止强推或盲目重试') from None
        return new


class Checkout(GitHub):
    """Explicitly offline adapter. Inspect only committed objects, never the working tree."""

    def __init__(self, root):
        super().__init__(None)
        self.root = root

    def _git(self, *args):
        r = subprocess.run(
            ['git', '--no-optional-locks', *args], cwd=self.root, capture_output=True, timeout=30
        )
        if r.returncode:
            raise ValueError('本地仓库缺少指定快照或对象')
        return r.stdout

    def request(self, method, path, body=None, *, raw=False):
        if method != 'GET' or body is not None:
            raise ValueError('本地快照禁止写入')
        if path.startswith('commits/'):
            ref = path.removeprefix('commits/')
            name = 'refs/heads/main' if ref == 'main' else object_id(ref)
            head = self._git('rev-parse', '--verify', name + '^{commit}').decode().strip()
            tree = self._git('rev-parse', head + '^{tree}').decode().strip()
            return {'sha': head, 'commit': {'tree': {'sha': tree}}}
        if path.startswith('git/trees/'):
            tree = object_id(path.removeprefix('git/trees/').removesuffix('?recursive=1'))
            rows = self._git('ls-tree', '-rz', tree, '--', SOURCE, VOCAB).decode().split('\0')
            entries = []
            for row in rows:
                if not row:
                    continue
                meta, name = row.split('\t', 1)
                mode, kind, sha = meta.split()
                entries.append(dict(path=name, mode=mode, type=kind, sha=sha))
            return {'sha': tree, 'truncated': False, 'tree': entries}
        if raw and path.startswith('git/blobs/'):
            return self._git('cat-file', 'blob', object_id(path.removeprefix('git/blobs/')))
        raise ValueError('非快照操作')


class GitSSH(Checkout):
    """Single-repo Deploy Key adapter using shallow Git SSH (port 22 -> 443 fallback)."""

    def __init__(
        self,
        repo_dir: Path,
        *,
        key_path: Path | None = None,
        known_hosts: Path | None = None,
        repo_slug: str = REPO,
        git_name: str = 'cet6-cloud',
        git_email: str = 'cet6-cloud@users.noreply.github.com',
        remote_override: str | None = None,
    ):
        super().__init__(Path(repo_dir))
        self.token = 'deploy-key'
        self.key_path = Path(key_path) if key_path else None
        self.known_hosts = Path(known_hosts) if known_hosts else None
        self.repo_slug = repo_slug
        self.git_name = git_name
        self.git_email = git_email
        self.remote_override = remote_override
        self._remotes = self._build_remotes()
        self._env = self._build_env()
        self._ensure_repo()

    def _build_remotes(self) -> list[tuple[str, str]]:
        if self.remote_override:
            return [('custom', self.remote_override)]
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', self.repo_slug):
            raise ValueError('仓库标识无效')
        return [
            ('SSH 22', f'git@github.com:{self.repo_slug}.git'),
            ('SSH 443', f'ssh://git@ssh.github.com:443/{self.repo_slug}.git'),
            ('SSH 443 retry', f'ssh://git@ssh.github.com:443/{self.repo_slug}.git'),
        ]

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ, GIT_TERMINAL_PROMPT='0', LC_ALL='C')
        if not self.remote_override:
            if (
                not self.key_path
                or not self.key_path.is_file()
                or not self.known_hosts
                or not self.known_hosts.is_file()
            ):
                raise ValueError('缺少单仓库 SSH 部署密钥或 known_hosts')
            env['GIT_SSH_COMMAND'] = ' '.join(
                shlex.quote(part)
                for part in (
                    'ssh',
                    '-i',
                    str(self.key_path),
                    '-o',
                    'IdentitiesOnly=yes',
                    '-o',
                    f'UserKnownHostsFile={self.known_hosts}',
                    '-o',
                    'StrictHostKeyChecking=yes',
                    '-o',
                    'BatchMode=yes',
                    '-o',
                    'UpdateHostKeys=no',
                    '-o',
                    'ConnectTimeout=10',
                )
            )
        return env

    def _run_git(
        self,
        *args: str,
        timeout: int = 90,
        input_bytes: bytes | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        env = self._env if not extra_env else {**self._env, **extra_env}
        proc = subprocess.run(
            ['git', '--no-optional-locks', *args],
            cwd=self.root,
            env=env,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=True,
        )
        return proc.stdout

    def _git(self, *args):
        """Override Checkout._git so partial-clone lazy blob fetches inherit GIT_SSH_COMMAND."""
        try:
            return self._run_git(*args, timeout=120)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            raise ValueError('本地仓库缺少指定快照或对象') from None

    def _git_remote(self, make_args) -> str:
        last: Exception | None = None
        for idx, (_, remote) in enumerate(self._remotes):
            try:
                return self._run_git(*make_args(remote), timeout=120).decode().strip()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last = exc
                if idx < len(self._remotes) - 1:
                    time.sleep(2)
        raise RuntimeError('Git SSH 远端操作失败：' + type(last).__name__) from None

    def _ensure_repo(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / '.git').is_dir():
            self._run_git('init', '-q', '-b', 'main')
        self._run_git('config', 'user.name', self.git_name)
        self._run_git('config', 'user.email', self.git_email)
        self._run_git('config', 'extensions.partialClone', 'origin')

    def sync(self) -> str:
        """Blobless shallow fetch so 180 MB of historical PNGs are never downloaded."""
        last: Exception | None = None
        for idx, (_, remote) in enumerate(self._remotes):
            try:
                self._run_git('config', 'remote.origin.url', remote)
                if not self.remote_override:
                    self._run_git('config', 'remote.origin.promisor', 'true')
                    self._run_git('config', 'remote.origin.partialclonefilter', 'blob:none')
                    self._run_git('fetch', '--depth=1', '--filter=blob:none', '--quiet', 'origin', 'main', timeout=120)
                else:
                    self._run_git('fetch', '--depth=1', '--quiet', 'origin', 'main', timeout=120)
                head = object_id(self._run_git('rev-parse', 'FETCH_HEAD').decode().strip())
                self._run_git('update-ref', 'refs/heads/main', head)
                return head
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last = exc
                if idx < len(self._remotes) - 1:
                    time.sleep(2)
        raise RuntimeError('Git SSH 远端同步失败：' + type(last).__name__) from None

    def current(self) -> str:
        out = self._git_remote(lambda remote: ('ls-remote', remote, 'refs/heads/main'))
        parts = out.split()
        if not parts:
            raise RuntimeError('无法读取远端 main 提交号')
        return object_id(parts[0])

    def snapshot(self, ref='main') -> Snapshot:
        if ref == 'main':
            self.sync()
        return super().snapshot(ref)

    def publish(self, snap: Snapshot, day: str, payload: dict[str, bytes]) -> str:
        if snap.repo is not self:
            raise ValueError('快照不属于本次操作')
        lesson = lesson_path(day)
        images = [p for p in payload if p.startswith(SCENES)]
        if len(images) != 1 or set(payload) != {INDEX, REVIEW, lesson, *images}:
            raise ValueError('只能同时提交当天的四份文件')
        image = images[0]
        stamp = day.replace('-', '')
        if not re.fullmatch(
            re.escape(SCENES) + r'gpt-image-2\.5-flare-' + stamp + r'-[0-9a-f]{12,64}\.png', image
        ):
            raise ValueError('配图日期或名称错误')
        if any(
            p.startswith((LESSONS + day, SCENES + 'gpt-image-2.5-flare-' + stamp + '-'))
            for p in snap.files
        ):
            raise ValueError('同日材料已经存在，拒绝覆盖')
        if any(not isinstance(v, bytes) or not v or len(v) > MAX_FILE for v in payload.values()):
            raise ValueError('文件为空或过大')
        if self.current() != snap.head:
            raise ValueError('远端领先，停止提交并重新核对当天记录')

        # Build the new tree strictly in Git plumbing without checking out historical PNGs.
        with tempfile.TemporaryDirectory(prefix='cet6-idx-') as tmp:
            idx_env = {'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
            self._run_git('read-tree', snap.tree, extra_env=idx_env)
            for rel, data in sorted(payload.items()):
                sha = object_id(self._run_git('hash-object', '-w', '--stdin', input_bytes=data).decode().strip())
                if sha != blob_id(data):
                    raise RuntimeError('本地写入对象哈希不一致')
                self._run_git('update-index', '--add', '--cacheinfo', f'100644,{sha},{rel}', extra_env=idx_env)
            new_tree = object_id(self._run_git('write-tree', extra_env=idx_env).decode().strip())
        commit_env = {
            'GIT_AUTHOR_NAME': self.git_name,
            'GIT_AUTHOR_EMAIL': self.git_email,
            'GIT_COMMITTER_NAME': self.git_name,
            'GIT_COMMITTER_EMAIL': self.git_email,
        }
        new_head = object_id(
            self._run_git(
                'commit-tree',
                new_tree,
                '-p',
                snap.head,
                '-m',
                f'chore: 发布每日英语词表 {day}',
                extra_env=commit_env,
            )
            .decode()
            .strip()
        )
        try:
            self._git_remote(lambda remote: ('push', remote, f'{new_head}:refs/heads/main'))
        except RuntimeError:
            if self.current() != new_head:
                raise RuntimeError('推送未确认，请核对线上提交，禁止强推或盲目重试') from None
        self._run_git('update-ref', 'refs/heads/main', new_head)
        return new_head
