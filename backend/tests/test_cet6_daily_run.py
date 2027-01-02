import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_cloud as cloud
import cet6_daily_run as daily_run
import cet6_github as gh
import cet6_lesson as lesson
import cet6_providers as providers
from test_cet6_lesson import fixture
from test_cet6_providers import png, transcript


def _seed_remote(root: Path, *, include_day: str | None = None) -> Path:
    bare = root / 'remote.git'
    seed = root / 'seed'
    subprocess.run(['git', 'init', '--bare', '-q', '-b', 'main', str(bare)], check=True)
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True)
    subprocess.run(['git', 'config', 'user.name', 'tester'], cwd=seed, check=True)
    subprocess.run(['git', 'config', 'user.email', 'tester@example.com'], cwd=seed, check=True)

    # Seed with minimal valid 1-day history + vocab pool
    day0 = '2026-12-31'
    prev_words = [f'hist {chr(97 + i)}' for i in range(20)]
    prev_draft = fixture()
    for row, w in zip(prev_draft['words'], prev_words):
        row['word'] = w
    img0 = 'gpt-image-2.5-flare-20261231-111111111111.png'
    md0, words0 = lesson.render(prev_draft, day0, 1, img0, 0)

    src = seed / '每日英语单词'
    (src / '历期词表').mkdir(parents=True)
    (src / '场景配图').mkdir(parents=True)
    (seed / 'backend' / 'data').mkdir(parents=True)
    (src / '历期词表' / f'{day0}-每日英语单词20个.md').write_text(md0, encoding='utf-8')
    (src / '场景配图' / img0).write_bytes(png())
    (src / '已推荐单词索引.md').write_text(
        '# 已推荐单词索引\n\n## 已推荐单词索引（后续必须避开）\n\n'
        f'### {day0}（第 1 期）\n\n'
        + ', '.join(prev_words)
        + '\n\n## 执行记录\n\n- 2026-12-31（第 1 期）：初始。\n',
        encoding='utf-8',
    )
    rows_table = '\n'.join(
        f'| {w["word"]} | {w["phonetic"]} | {w["definition_cn"]} | 12-31 |'
        for w in sorted(words0, key=lambda x: x['word'])
    )
    work_lines = '\n'.join(
        f'{w["no"]}. **{w["word"]}** {w["phonetic"]} {w["definition_cn"]} -- {w["example_en"]} （{w["example_cn"]}）'
        for w in words0[:11]
    )
    life_lines = '\n'.join(
        f'{w["no"]}. **{w["word"]}** {w["phonetic"]} {w["definition_cn"]} -- {w["example_en"]} （{w["example_cn"]}）'
        for w in words0[11:]
    )
    (src / '每日20词-复习窗口.md').write_text(
        f'---\nmodified: {day0}\n---\n\n'
        '## 总索引（20 词，按字母排序）\n\n'
        '| 单词 | 音标 | 核心词义 | 期次 |\n'
        '|---|---|---|---|\n'
        f'{rows_table}\n\n---\n\n'
        f'## {day0}（第 1 期）\n\n'
        f'![场景记忆图](场景配图/{img0})\n\n'
        f'#### 12-31 词表\n\n**职场 11 词**\n\n{work_lines}\n\n**生活 9 词**\n\n{life_lines}\n',
        encoding='utf-8',
    )
    vocab = [{'word': w, 'tags': '高频'} for w in prev_words + [r['word'] for r in fixture()['words']]]
    (seed / 'backend' / 'data' / 'cet6_vocabulary.json').write_text(
        json.dumps(vocab, ensure_ascii=False), encoding='utf-8'
    )
    subprocess.run(['git', 'add', '.'], cwd=seed, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'seed'], cwd=seed, check=True)
    subprocess.run(['git', 'push', '-q', str(bare), 'main'], cwd=seed, check=True)
    return bare


class DailyRunTests(unittest.TestCase):
    def test_fenced_json_and_image_base_url_normalization(self):
        fenced = '```json\n{"text":"ok"}\n```'
        data, _ = providers.parse_response(transcript(value=fenced))
        self.assertEqual(data, {'text': 'ok'})
        self.assertEqual(
            providers._image_endpoint('https://us.insistgang.top/v1'),
            'https://us.insistgang.top/v1/images/generations',
        )
        self.assertEqual(
            providers._image_endpoint('https://us.insistgang.top/'),
            'https://us.insistgang.top/v1/images/generations',
        )

    def test_end_to_end_daily_run_and_idempotent_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = _seed_remote(root)
            client = gh.GitSSH(root / 'mirror', remote_override=str(bare))
            state = root / 'state'
            day = '2027-01-01'

            with (
                patch.object(cloud.shutil, 'which', return_value='/stub/codebuddy-lowmem'),
                patch.object(
                    providers,
                    'generate_text',
                    return_value=(fixture(), {'model': lesson.MODEL, 'credits': 1.5}),
                ) as text_mock,
                patch.object(providers, 'generate_image', return_value=png()) as img_mock,
            ):
                res = daily_run.run_daily(
                    client, day, state, tencent='test-k', flare='test-i', confirm_cost=True
                )
                self.assertEqual(res['step'], 'published')
                self.assertEqual(res['issue'], 2)
                self.assertEqual(res['count'], 40)
                self.assertEqual(text_mock.call_count, 1)
                self.assertEqual(img_mock.call_count, 1)

                # Re-running the same day skips without invoking paid providers
                again = daily_run.run_daily(
                    client, day, state, tencent='test-k', flare='test-i', confirm_cost=True
                )
                self.assertTrue(again['skipped'])
                self.assertEqual(text_mock.call_count, 1)
                self.assertEqual(img_mock.call_count, 1)

            log = subprocess.check_output(
                ['git', '-c', 'core.quotepath=false', '--git-dir', str(bare), 'log', '-n', '1', '--name-only', 'main'],
                text=True,
            )
            self.assertIn(f'chore: 发布每日英语词表 {day}', log)
            self.assertIn(f'{day}-每日英语单词20个.md', log)
            self.assertIn('gpt-image-2.5-flare-20270101-', log)

    def test_free_tier_zero_billed_error_falls_back_to_paid(self):
        err_stream = json.dumps(
            {
                'type': 'result',
                'subtype': 'error_during_execution',
                'is_error': True,
                '_meta': {'codebuddy.ai/turnUsage': {'total': {'credits': 0, 'creditStatus': 'known'}}},
            }
        )
        ok_stream = transcript(model=lesson.FALLBACK_MODEL, value='{"ok":true}')
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv[argv.index('--model') + 1])
            if len(calls) == 1:
                return subprocess.CompletedProcess(argv, 0, err_stream, '')
            return subprocess.CompletedProcess(argv, 0, ok_stream, '')

        with (
            patch.object(providers.shutil, 'which', return_value='/stub/cli'),
            patch.object(providers.subprocess, 'run', fake_run),
        ):
            data, meta = providers.generate_text(
                'prompt', 'key', fallback_model=lesson.FALLBACK_MODEL
            )
        self.assertEqual(calls, [lesson.MODEL, lesson.FALLBACK_MODEL])
        self.assertEqual(data, {'ok': True})
        self.assertEqual(meta['model'], lesson.FALLBACK_MODEL)

    def test_timeout_does_not_fallback(self):
        with (
            patch.object(providers.shutil, 'which', return_value='/stub/cli'),
            patch.object(
                providers.subprocess,
                'run',
                side_effect=subprocess.TimeoutExpired(['cli'], 720),
            ) as mocked,
        ):
            with self.assertRaises(RuntimeError):
                providers.generate_text('prompt', 'key', fallback_model=lesson.FALLBACK_MODEL)
        self.assertEqual(mocked.call_count, 1)


if __name__ == '__main__':
    unittest.main()
