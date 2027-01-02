"""One foreground request at a time. No credentials on disk, automatic retries or fallbacks."""

from __future__ import annotations

import base64
import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
import urllib.request
import zlib
from pathlib import Path

from cet6_github import transfer
from cet6_lesson import FALLBACK_MODEL, IMAGE_MODEL, MODEL
from generate_daily_images import BASE_URL

ALLOWED_MODELS = {MODEL, MODEL + '-free', FALLBACK_MODEL}


def check_png(data: bytes) -> tuple[int, int]:
    """Check a complete, reasonably sized, non-interlaced RGB(A) PNG before review."""
    if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 16 * 1024 * 1024:
        raise ValueError('预期一张完整的 PNG')
    pos, pixels, dimensions = 8, bytearray(), None
    while pos + 12 <= len(data):
        length, tag = struct.unpack_from('>I4s', data, pos)
        end = pos + 12 + length
        if end > len(data):
            raise ValueError('PNG 数据截断')
        chunk = data[pos + 8 : end - 4]
        if (zlib.crc32(tag + chunk) & 0xFFFFFFFF) != struct.unpack_from('>I', data, end - 4)[0]:
            raise ValueError('PNG 完整性验证失败')
        if tag == b'IHDR' and pos == 8 and length == 13:
            w, h, depth, kind, compression, filtering, interlace = struct.unpack('>IIBBBBB', chunk)
            if (
                min(w, h) < 256
                or w * h > 12_000_000
                or depth != 8
                or kind not in (2, 6)
                or compression
                or filtering
                or interlace
            ):
                raise ValueError('图片尺寸或像素格式异常，需人工核实')
            dimensions = (w, h)
            rowbytes = 1 + w * (3 if kind == 2 else 4)
        elif not dimensions or tag in (b'IHDR', b'acTL'):
            raise ValueError('预期单帧图片')
        elif tag == b'IDAT':
            pixels.extend(chunk)
        elif tag == b'IEND':
            if end != len(data) or length or not pixels:
                raise ValueError('PNG 结束标记异常')
            decoder = zlib.decompressobj()
            try:
                raw = decoder.decompress(pixels, rowbytes * h + 1)
            except zlib.error:
                raise ValueError('PNG 不能解码') from None
            if (
                not decoder.eof
                or decoder.unused_data
                or len(raw) != rowbytes * h
                or any(x > 4 for x in raw[::rowbytes])
            ):
                raise ValueError('PNG 像素数据不完整')
            return dimensions
        pos = end
    raise ValueError('PNG 缺少结束标记')


def parse_response(stream: str, *, expected_model: str = MODEL) -> tuple[dict, dict]:
    """Require the actual model. A missing credit count is unknown, never free."""
    allowed = {expected_model, expected_model + '-free'} if expected_model == MODEL else {expected_model}
    models, observed, results = set(), set(), []
    final_usage = {}
    for line in stream.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get('type') == 'system' and event.get('subtype') == 'init':
            if event.get('model'):
                models.add(event['model'])
        if event.get('type') == 'assistant':
            message = event.get('message') or {}
            if message.get('model'):
                observed.add(message['model'])
            if any(
                isinstance(x, dict) and x.get('type') == 'tool_use' for x in message.get('content', [])
            ):
                raise RuntimeError('文本服务发起了未允许的工具请求')
        usage = (event.get('_meta') or {}).get('codebuddy.ai/turnUsage') or {}
        stages = usage.get('stages') or ([usage['stage']] if usage.get('stage') else [])
        for stage in stages:
            if stage.get('source') == 'tool':
                raise RuntimeError('文本阶段不得调用其他工具')
            if stage.get('model'):
                observed.add(stage['model'])
        if usage.get('kind') == 'snapshot':
            final_usage = usage.get('total') or {}
        if event.get('type') == 'result':
            results.append(event)
    if len(results) != 1 or results[0].get('is_error') or results[0].get('subtype') != 'success':
        raise RuntimeError('腾讯返回的结果不完整，请核对用量')
    if not observed or not observed.issubset(allowed) or not models.issubset(allowed):
        raise RuntimeError('没有确认使用指定的 DeepSeek 模型')
    result = results[0].get('result')
    if not isinstance(result, str) or len(result) > 160_000:
        raise ValueError('模型返回值异常')
    cleaned = result.strip()
    if cleaned.startswith('```') and cleaned.endswith('```'):
        lines = cleaned.splitlines()
        if len(lines) >= 3 and lines[0].strip() in ('```', '```json', '```JSON') and lines[-1].strip() == '```':
            cleaned = '\n'.join(lines[1:-1]).strip()
    amount = final_usage.get('credits')
    if (
        final_usage.get('creditStatus') != 'known'
        or type(amount) not in (float, int)
        or not math.isfinite(amount)
        or amount < 0
    ):
        amount = None
    return json.loads(cleaned), {'model': expected_model, 'credits': amount}


def _invoke_cli(binary: str, model: str, prompt: str, key: str) -> subprocess.CompletedProcess[str]:
    # Fresh working directory avoids the Mac user profile, project plugins and other keys.
    with tempfile.TemporaryDirectory(prefix='cet6-run-') as scratch:
        env = {
            'HOME': scratch,
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'LANG': 'C.UTF-8',
            'TZ': 'Asia/Shanghai',
            'CODEBUDDY_INTERNET_ENVIRONMENT': 'internal',
            'CODEBUDDY_API_KEY': key,
            'CODEBUDDY_CONFIG_DIR': str(Path(scratch) / '.codebuddy'),
        }
        argv = [
            binary,
            '-p',
            '--model',
            model,
            '--tools',
            '',
            '--strict-mcp-config',
            '--no-session-persistence',
            '--permission-mode',
            'dontAsk',
            '--max-turns',
            '1',
            '--output-format',
            'stream-json',
        ]
        try:
            return subprocess.run(
                argv,
                env=env,
                cwd=scratch,
                input=prompt,
                encoding='utf-8',
                capture_output=True,
                timeout=720,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise RuntimeError('腾讯请求状态未知，请先核对积分明细') from None


def _zero_billed_failure(stream: str) -> bool:
    """Allow fallback only when the failed free-tier call definitely billed 0 credits."""
    billed = 0.0
    saw_error = False
    for line in stream.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get('type') == 'error' or (event.get('type') == 'result' and event.get('is_error')):
            saw_error = True
        usage = (event.get('_meta') or {}).get('codebuddy.ai/turnUsage') or {}
        total = usage.get('total') or {}
        if total.get('creditStatus') == 'known' and isinstance(total.get('credits'), (int, float)):
            billed = max(billed, float(total['credits']))
    return saw_error and billed == 0.0


def generate_text(
    prompt: str, key: str, *, fallback_model: str | None = None
) -> tuple[dict, dict]:
    binary = shutil.which('codebuddy-lowmem')
    if not key or not binary:
        raise RuntimeError('需要独立腾讯授权及已核准的 CLI')
    r = _invoke_cli(binary, MODEL, prompt, key)
    if r.returncode == 0:
        try:
            return parse_response(r.stdout, expected_model=MODEL)
        except RuntimeError:
            if not (fallback_model and _zero_billed_failure(r.stdout)):
                raise
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError('未取得有效的课件 JSON，请核对 CLI 结果和用量') from None
    elif not (fallback_model and _zero_billed_failure(r.stdout)):
        raise RuntimeError('腾讯 CLI 未成功，需人工核对授权和积分；未再次提交')

    r2 = _invoke_cli(binary, fallback_model, prompt, key)
    if r2.returncode:
        raise RuntimeError('腾讯 CLI 兜底模型未成功，需人工核对授权和积分；未再次提交')
    try:
        return parse_response(r2.stdout, expected_model=fallback_model)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError('未取得有效的课件 JSON，请核对 CLI 结果和用量') from None


def _image_endpoint(base_url: str | None = None) -> str:
    raw = (base_url or os.environ.get('LIUJI_IMAGE_BASE_URL') or BASE_URL).strip().rstrip('/')
    if not raw.startswith('https://'):
        raise ValueError('生图接口必须使用 HTTPS 地址')
    if raw.endswith('/v1'):
        raw = raw[:-3]
    return raw + '/v1/images/generations'


def generate_image(prompt: str, key: str, *, base_url: str | None = None) -> bytes:
    if not key:
        raise RuntimeError('缺少批准的生图专用授权')
    req = urllib.request.Request(
        _image_endpoint(base_url),
        method='POST',
        data=json.dumps(
            {
                'model': IMAGE_MODEL,
                'n': 1,
                'prompt': prompt,
                'size': 'auto',
                'quality': 'auto',
                'output_format': 'png',
                'background': 'auto',
                'stream': False,
            }
        ).encode('utf8'),
        headers={
            'Authorization': 'Bearer ' + key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'CET6-Flare/1.0',
        },
    )
    result = json.loads(transfer(req, timeout=600, limit=48 * 1024 * 1024))
    if (
        not isinstance(result, dict)
        or result.get('model', IMAGE_MODEL) != IMAGE_MODEL
        or not isinstance(result.get('data'), list)
        or len(result['data']) != 1
        or not isinstance(result['data'][0], dict)
    ):
        raise ValueError('未收到单张指定模型的结果')
    encoded = result['data'][0].get('b64_json')
    if not isinstance(encoded, str):
        raise ValueError('生图返回格式异常')
    data = base64.b64decode(encoded, validate=True)
    check_png(data)
    return data
