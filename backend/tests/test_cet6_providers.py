import base64
import json
import struct
import subprocess
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cet6_providers as p
from cet6_lesson import IMAGE_MODEL, MODEL


def png():
    """Small compressed fixture for tests only, with correct PNG checksums."""

    def chunk(tag, payload):
        return (
            struct.pack('>I', len(payload))
            + tag
            + payload
            + struct.pack('>I', zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    body = struct.pack('>IIBBBBB', 600, 400, 8, 2, 0, 0, 0)
    raw = (b'\0' + b'\x01\x02\x03' * 600) * 400
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', body)
        + chunk(b'IDAT', zlib.compress(raw))
        + chunk(b'IEND', b'')
    )


def transcript(model=MODEL, value='{"text":"test"}'):
    events = [
        dict(type='system', subtype='init', model=model),
        dict(type='assistant', message=dict(model=model, content=[dict(type='text', text=value)])),
        dict(type='result', subtype='success', result=value, is_error=False),
    ]
    return '\n'.join(json.dumps(e) for e in events)


class ProviderTests(unittest.TestCase):
    def test_uses_final_charge_only_no_double_count_or_free_assumption(self):
        rows = [json.loads(x) for x in transcript().splitlines()]
        self.assertIsNone(p.parse_response(transcript())[1]['credits'])
        usage = dict(
            kind='snapshot',
            total={'credits': 1.25, 'creditStatus': 'known'},
            stages=[{'source': 'model', 'model': MODEL, 'credits': 1.25}],
        )
        rows[-1]['_meta'] = {'codebuddy.ai/turnUsage': usage}
        rows.insert(-1, dict(type='system', subtype='usage_update', _meta=rows[-1]['_meta']))

        def result():
            return p.parse_response('\n'.join(map(json.dumps, rows)))

        self.assertEqual(result()[1]['credits'], 1.25)
        usage['total']['creditStatus'] = 'unknown'
        self.assertIsNone(result()[1]['credits'])
        usage['stages'][0]['model'] = 'fallback-model'
        with self.assertRaises(RuntimeError):
            result()

    def test_wrong_model_unknown_model_tool_or_error_blocked(self):
        cases = [
            transcript('different'),
            transcript().replace(MODEL, ''),
            transcript().replace('"is_error": false', '"is_error": true'),
            transcript().replace('"type": "text"', '"type": "tool_use"'),
            transcript().replace('"model": "' + MODEL + '"', '"model": "new-model"', 1),
        ]
        for response in cases:
            with self.assertRaises((RuntimeError, ValueError)):
                p.parse_response(response)
        self.assertEqual(p.parse_response(transcript())[0], {'text': 'test'})
        # Tencent domestic tier may report the free variant of the exact requested model.
        self.assertEqual(p.parse_response(transcript(MODEL + '-free'))[0], {'text': 'test'})

    def test_credential_isolation_and_fixed_model(self):
        called = []

        def fake_run(argv, **kw):
            called.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, transcript(), '')

        with (
            patch.object(p.subprocess, 'run', fake_run),
            patch.object(p.shutil, 'which', return_value='/stub/cli'),
        ):
            draft, meta = p.generate_text('public terms only', 'unit-test-only')
        self.assertEqual(len(called), 1)
        argv, kw = called[0]
        self.assertNotIn('unit-test-only', ' '.join(argv))
        self.assertNotIn('public terms only', ' '.join(argv))
        self.assertEqual(kw['input'], 'public terms only')
        self.assertEqual(kw['env']['CODEBUDDY_INTERNET_ENVIRONMENT'], 'internal')
        self.assertNotIn('GITHUB_TOKEN', kw['env'])
        self.assertNotIn('LIUJI_IMAGE_API_KEY', kw['env'])
        self.assertEqual(argv[argv.index('--model') + 1], MODEL)
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertNotIn('-y', argv)
        self.assertEqual(meta['model'], MODEL)

    def test_cli_error_output_not_reprinted(self):
        with (
            patch.object(p.shutil, 'which', return_value='/stub/cli'),
            patch.object(
                p.subprocess,
                'run',
                return_value=subprocess.CompletedProcess([], 1, 'sensitive', 'sensitive'),
            ) as fn,
        ):
            with self.assertRaises(RuntimeError) as ex:
                p.generate_text('test', 'test-key')
        self.assertEqual(fn.call_count, 1)
        self.assertNotIn('sensitive', str(ex.exception))

    def test_corrupt_truncated_wrong_or_extra_png(self):
        good = png()
        self.assertEqual(p.check_png(good), (600, 400))
        bad = bytearray(good)
        bad[62] ^= 16
        for obj in (b'test', good[:-14], bytes(bad), good + b'garbage'):
            with self.assertRaises(ValueError):
                p.check_png(obj)

    def test_fixed_image_no_redirect_or_retry(self):
        with patch.object(
            p,
            'transfer',
            return_value=json.dumps({'data': [{'b64_json': base64.b64encode(png()).decode()}]}).encode(),
        ) as transport:
            got = p.generate_image('scene', 'fixture')
            self.assertEqual(got, png())
            req = transport.call_args.args[0]
            self.assertTrue(req.full_url.startswith('https://'))
            self.assertTrue(req.full_url.endswith('/v1/images/generations'))
            self.assertEqual(json.loads(req.data)['model'], IMAGE_MODEL)
            self.assertEqual(json.loads(req.data)['n'], 1)
        with patch.object(p, 'transfer', side_effect=RuntimeError('timeout')) as transport:
            with self.assertRaises(RuntimeError):
                p.generate_image('scene', 'fixture')
            self.assertEqual(transport.call_count, 1)

    def test_no_fallback_to_other_outputs(self):
        for result in (
            {'data': []},
            {'data': [{'url': 'https://example.invalid'}]},
            {'model': 'different', 'data': [{'b64_json': 'AQ=='}]},
            {'data': [{'b64_json': 'AQ=='}, {'b64_json': 'AQ=='}]},
        ):
            with patch.object(p, 'transfer', return_value=json.dumps(result).encode()):
                with self.assertRaises(ValueError):
                    p.generate_image('test', 'test-key')


if __name__ == '__main__':
    unittest.main()
