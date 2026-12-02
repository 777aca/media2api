import json
from pathlib import Path
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from services.log_service import LogService, LoggedCall


class LogDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.logs = LogService(Path(temporary.name) / 'logs.jsonl')

    def test_filter_before_pagination_and_legacy_signature(self):
        for index in range(245):
            self.logs.add('call', f'summary {index}', {'status': 'failed' if index < 23 else 'success',
                'requested_model': 'requested', 'actual_model': 'actual', 'channel': 'web',
                'account_id': 'stable-id', 'account_email': 'User@example.test', 'task_type': 'image',
                'request_id': f'req-{index}'})
        self.assertTrue(callable(getattr(self.logs, 'query', None)), 'missing server-side query')
        result = self.logs.query(status='failed', channel='web', model='actual', account='USER@', task_type='image', page=2, page_size=20)
        self.assertEqual(result['total'], 23)
        self.assertEqual(len(result['items']), 3)
        self.assertEqual(result['items'][-1]['detail']['request_id'], 'req-0')
        self.assertEqual(self.logs.query(q='req-0')['total'], 1)
        self.assertEqual(self.logs.query(account='stable-id', model='requested')['total'], 245)
        self.assertEqual(len(self.logs.list('call', '', '', 2)), 2)
        for values in ({'page': 0}, {'page_size': 0}, {'page_size': 101}):
            with self.assertRaises(ValueError):
                self.logs.query(**values)

    def test_large_log_query_keeps_memory_below_file_size(self):
        payload = '测试' * 16_384
        with self.logs.path.open('w', encoding='utf-8') as source:
            for index in range(256):
                row = {'id': str(index), 'type': 'call', 'detail': {'request_text': payload}}
                source.write(json.dumps(row, ensure_ascii=False) + '\n')

        tracemalloc.start()
        try:
            result = self.logs.query(type='call', page=2, page_size=3)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(result['total'], 256)
        self.assertEqual([item['id'] for item in result['items']], ['252', '251', '250'])
        self.assertLess(peak, 6 * 1024 * 1024)

    def test_index_preserves_legacy_id_and_skips_invalid_rows(self):
        first = '{"type":"call","summary":"legacy"}'
        large = json.dumps({'id': 'large', 'type': 'call', 'summary': '测试\u2028' * 50_000}, ensure_ascii=False)
        self.logs.path.write_bytes(first.encode() + b'\r\ninvalid\xff\n\n' + large.encode())

        result = self.logs.query(type='call')
        legacy_id = self.logs._legacy_id(first, 0)
        self.assertEqual(result['total'], 2)
        self.assertEqual([item['id'] for item in result['items']], ['large', legacy_id])
        self.assertEqual(result['items'][0]['summary'], '测试\u2028' * 50_000)
        self.assertEqual(self.logs.delete([legacy_id]), {'removed': 1})
        self.assertEqual(self.logs.list(limit=1)[0]['id'], 'large')
        self.assertTrue(self.logs.path.read_bytes().startswith(b'invalid\xff\n\n'))

    def test_warm_pagination_reuses_offsets_and_only_indexes_new_lines(self):
        for number in range(100):
            self.logs.add('call', str(number))
        self.logs.add('account', 'account update')
        self.assertEqual(self.logs.query(type='call')['total'], 100)

        with patch.object(self.logs, '_parse_line', wraps=self.logs._parse_line) as parse:
            page = self.logs.query(type='call', page=4, page_size=5)
            self.assertEqual(page['total'], 100)
            self.assertEqual([item['summary'] for item in page['items']], ['84', '83', '82', '81', '80'])
            self.assertEqual(parse.call_count, 5)

            parse.reset_mock()
            self.logs.add('call', 'new')
            updated = self.logs.query(type='call', page_size=1)
            self.assertEqual(updated['total'], 101)
            self.assertEqual(updated['items'][0]['summary'], 'new')
            self.assertEqual(parse.call_count, 2)

    def test_date_filters_read_only_rows_on_the_page(self):
        with self.logs.path.open('w', encoding='utf-8') as source:
            for day in ('2026-10-30', '2026-10-31', '2026-10-30'):
                source.write(json.dumps({'type': 'call', 'time': f'{day} 10:00:00+08:00'}) + '\n')
        self.logs.query(type='call')

        with patch.object(self.logs, '_parse_line', wraps=self.logs._parse_line) as parse:
            result = self.logs.query(type='call', start_date='2026-10-30', end_date='2026-10-30', page_size=1)
            self.assertEqual(result['total'], 2)
            self.assertEqual(len(result['items']), 1)
            self.assertEqual(parse.call_count, 1)

    def test_index_refreshes_after_a_partial_append_and_file_replacement(self):
        self.logs.add('call', 'original')
        with self.logs.path.open('ab') as source:
            source.write(b'{"type":"call","summary":"not yet')
            source.flush()
            self.assertEqual(self.logs.query()['total'], 1)
            source.write(b' complete"}\n')
        self.assertEqual(self.logs.query()['total'], 2)

        replaced = self.logs.path.with_suffix('.restored')
        replaced.write_text('{"type":"call","summary":"restored"}\n', encoding='utf-8')
        replaced.replace(self.logs.path)
        result = self.logs.query()
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['summary'], 'restored')

    def test_failed_delete_keeps_original_file(self):
        self.logs.add('call', 'keep on failure')
        original = self.logs.path.read_bytes()
        target = self.logs.list()[0]['id']

        with patch.object(Path, 'replace', side_effect=PermissionError), self.assertRaises(PermissionError):
            self.logs.delete([target])

        self.assertEqual(self.logs.path.read_bytes(), original)
        self.assertEqual(list(self.logs.path.parent.iterdir()), [self.logs.path])

    def test_unknown_model_and_counts_are_not_inferred_from_urls(self):
        call = LoggedCall({}, '/v1/chat/completions', 'alias', 'chat', request_params={'n': 2})
        with patch('services.log_service.log_service', self.logs):
            call.log('done', {'model': 'alias', 'usage': {'total_tokens': 8}, 'url': 'https://example.test'})
        detail = self.logs.list()[0]['detail']
        self.assertEqual(detail.get('requested_model'), 'alias')
        self.assertIsNone(detail['actual_model'])
        self.assertIsNone(detail['output_count'])
        self.assertEqual(detail['requested_count'], 2)
        self.assertEqual(detail['usage'], {'total_tokens': 8})
        self.assertEqual(detail['task_type'], 'chat')
        self.assertTrue(detail['request_id'])

    def test_stream_first_content_usage_and_internal_fields(self):
        call = LoggedCall({}, '/v1/chat/completions', 'alias', 'chat')
        items = [{'choices': [{'delta': {'role': 'assistant'}}]},
                 {'choices': [{'delta': {'content': 'hello'}}], '_account_email': 'synthetic@test'},
                 {'usage': {'total_tokens': 12}}]
        with patch('services.log_service.log_service', self.logs):
            public = list(call.stream(iter(items)))
        detail = self.logs.list()[0]['detail']
        self.assertIsNotNone(detail.get('first_token_ms'))
        self.assertEqual(detail['usage'], {'total_tokens': 12})
        self.assertNotIn('_account_email', str(public))

    def test_empty_stream_has_no_first_token(self):
        call = LoggedCall({}, '/v1/chat/completions', 'alias', 'chat')
        with patch('services.log_service.log_service', self.logs):
            list(call.stream(iter([{'choices': [{'delta': {'role': 'assistant'}}]}])))
        self.assertIsNone(self.logs.list()[0]['detail'].get('first_token_ms'))

    def test_non_wrapper_call_contract_preserves_unknowns(self):
        self.logs.add('call', 'ppt', {'endpoint': '/v1/ppt/generations', 'model': 'alias', 'status': 'success'})
        detail = self.logs.list()[0]['detail']
        self.assertEqual(detail.get('task_type'), 'ppt')
        self.assertIsNone(detail['request_id'])
        self.assertIsNone(detail['actual_model'])
        self.assertIsNone(detail['output_count'])

    def test_api_pagination_validation_and_filters(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api import system
        self.logs.add('call', 'needle', {'status': 'failed', 'account_id': 'stable'})
        app = FastAPI()
        app.include_router(system.create_router('test'))
        with patch.object(system, 'log_service', self.logs), patch.object(system, 'require_admin'), TestClient(app) as client:
            result = client.get('/api/logs?status=failed&account=stable&q=needle').json()
            self.assertEqual(result['total'], 1)
            self.assertEqual((result['page'], result['page_size']), (1, 20))
            for query in ('page=0', 'page_size=0', 'page_size=101'):
                self.assertEqual(client.get('/api/logs?' + query).status_code, 422)

    def test_late_failure_keeps_usage(self):
        call = LoggedCall({}, '/v1/chat/completions', 'alias', 'chat')
        def stream():
            yield {'usage': {'total_tokens': 5}}
            raise RuntimeError('synthetic')
        with patch('services.log_service.log_service', self.logs), self.assertRaises(RuntimeError):
            list(call.stream(stream()))
        self.assertEqual(self.logs.list()[0]['detail']['usage'], {'total_tokens': 5})

    def test_legacy_diagnostics_fill_null_defaults(self):
        self.logs.add('call', '生图任务状态', {'key_id': 'owner', 'endpoint': '/v1/images/generations',
            'image_task_id': 'job', 'image_child_id': 'child', 'channel': 'web', 'phase': 'rejected'})
        self.logs.add('call', 'done', {'key_id': 'owner', 'endpoint': '/v1/images/generations', 'image_task_id': 'job'})
        self.assertEqual(self.logs.list()[0]['detail'].get('channel'), 'web')

class ExecutionEvidenceTests(unittest.TestCase):
    def test_filter_alias_partial_and_model_substring(self):
        from services.log_diagnostics import matches_diagnostics
        row = {'detail': {'channel': 'chatgpt_web', 'actual_model': 'GPT-5-5', 'partial_success': True}}
        self.assertTrue(matches_diagnostics(row, channel='web', model='5-5', status='partial'))
        self.assertTrue(matches_diagnostics({'detail': {'channel': 'grok_web'}}, channel='grok'))

    def test_web_model_and_upload_confirmation_evidence(self):
        import base64
        from io import BytesIO
        from unittest import mock
        from PIL import Image
        from services.openai_backend_api import OpenAIBackendAPI
        from services.diagnostic_context import diagnostic_scope
        image = BytesIO(); Image.new('RGB', (2, 3), 'red').save(image, format='PNG')
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend.base_url = 'https://example.invalid'
        backend.user_agent = 'test'
        backend.account = {'pool_account_id': 'stable', 'email': 'test@example.test', 'access_token': 'SECRET'}
        backend.session = mock.Mock()
        backend.session.post.return_value.status_code = 200
        backend.session.post.return_value.json.return_value = {'file_id': 'file-synthetic', 'upload_url': 'https://example.invalid/?token=SECRET'}
        backend.session.put.return_value.status_code = 200
        evidence = {}
        with diagnostic_scope(evidence), mock.patch.object(backend, '_headers', return_value={}), mock.patch.object(backend, '_image_headers', return_value={}), mock.patch.object(backend, '_image_upstream_model', return_value='actual-backend'):
            ref = backend._upload_image(base64.b64encode(image.getvalue()).decode())
            backend._start_image_generation('draw', mock.Mock(), 'secret-conduit', 'alias', [ref])
        self.assertEqual(evidence['actual_model'], 'actual-backend')
        self.assertEqual(evidence['actual_model_source'], 'upstream_request')
        self.assertEqual(evidence['input_uploads'][0]['status'], 'confirmed')
        self.assertEqual(evidence['submitted_input_count'], 1)
        self.assertEqual(len(evidence['input_uploads'][0]['sha256']), 64)
        self.assertNotIn('SECRET', str(evidence))
        self.assertEqual(evidence['account_id'], 'stable')
        evidence = {}
        backend.session.put.side_effect = RuntimeError('SECRET signed url')
        with diagnostic_scope(evidence), mock.patch.object(backend, '_headers', return_value={}), self.assertRaises(RuntimeError):
            backend._upload_image(base64.b64encode(image.getvalue()).decode())
        self.assertEqual(evidence['input_uploads'][0]['status'], 'failed')
        self.assertEqual(evidence['input_uploads'][0]['phase'], 'upload_bytes')
        self.assertNotIn('SECRET', str(evidence))

    def test_codex_and_grok_models_at_transport(self):
        from unittest import mock
        from types import SimpleNamespace
        from services.diagnostic_context import diagnostic_scope
        from services.codex_image_service import generate_codex_image
        from services.providers.grok_web import GrokWeb
        backend = SimpleNamespace(access_token='SECRET', account={'pool_account_id': 'codex-id'},
                                  base_url='https://example.invalid', session=mock.Mock())
        backend.session.post.return_value.status_code = 200
        backend.session.post.return_value.json.return_value = {}
        evidence = {}
        with diagnostic_scope(evidence), mock.patch('services.codex_image_service.codex_headers', return_value={}), mock.patch('services.codex_image_service.parse_codex_image_response', return_value=[{'b64_json': 'test'}]):
            generate_codex_image(backend, model='gpt-image-2.5-flare', prompt='draw')
        self.assertEqual(evidence.get('actual_model'), backend.session.post.call_args.kwargs['json']['model'])
        client = GrokWeb.__new__(GrokWeb)
        client.account = {'id': 'grok-id', 'sso_token': 'SECRET'}
        client.settings = {'image_timeout': 1}
        client.upload = mock.Mock(return_value='file-id')
        client.request = mock.Mock(side_effect=RuntimeError('stop before network'))
        evidence = {}
        with diagnostic_scope(evidence), self.assertRaises(RuntimeError):
            client.image(SimpleNamespace(model='grok-imagine-image-edit', size='1024x1024', images=['synthetic'], prompt='draw'))
        self.assertEqual(evidence.get('actual_model'), 'imagine-image-edit')
        self.assertEqual(evidence['actual_model_source'], 'upstream_request')
        self.assertEqual(evidence['account_id'], 'grok-id')
        self.assertNotIn('SECRET', str(evidence))

    def test_quota_requires_account_cache_timestamp_and_hides_old_key_quota(self):
        from services.diagnostic_context import diagnostic_scope, account_evidence
        evidence = {}
        with diagnostic_scope(evidence):
            account_evidence({'pool_account_id': 'a', 'quota': 9}, 'web')
        self.assertIsNone(evidence.get('quota_snapshot'))
        with diagnostic_scope(evidence):
            account_evidence({'pool_account_id': 'a', 'quota': 9, 'quota_updated_at': 123}, 'web')
        self.assertEqual(evidence['quota_snapshot']['scope'], 'pool_account_image')
        displayed = LogService._display_item({'detail': {'quota_snapshot': {'scope': 'api_key_image', 'used': 3}}})
        self.assertIsNone(displayed['detail'].get('quota_snapshot'))

    def test_parent_status_and_null_legacy_accounts(self):
        from services.log_diagnostics import matches_diagnostics
        for parent in ({'status': 'partial'}, {'status': 'success', 'partial_success': True},
                       {'status': 'failed', 'requested_count': 3, 'output_count': 1}):
            row = {'detail': {**parent, 'attempted_accounts': None, 'image_tasks': [{'status': 'success'}]}}
            self.assertTrue(matches_diagnostics(row, status='partial'))
            self.assertFalse(matches_diagnostics(row, status='success'))
            self.assertFalse(matches_diagnostics(row, status='failed'))
            self.assertFalse(matches_diagnostics(row, account='missing'))
        self.assertFalse(matches_diagnostics({'detail': {'status': 'failed', 'image_tasks': [{'status': 'success'}]}}, status='success'))

    def test_context_crosses_handler_and_stream_without_response_leaks(self):
        import asyncio
        from services.diagnostic_context import upstream_request
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        logs = LogService(Path(temporary.name) / 'logs.jsonl')
        def handler():
            upstream_request('handler-model', 'web', {'pool_account_id': 'stable'})
            def stream():
                upstream_request('stream-model', 'web', {'pool_account_id': 'stable'})
                yield {'choices': [{'delta': {'content': 'hello'}}]}
            return stream()
        call = LoggedCall({}, '/v1/chat/completions', 'alias', 'test')
        async def run():
            response = await call.run(handler)
            return [chunk async for chunk in response.body_iterator]
        with patch('services.log_service.log_service', logs):
            public = asyncio.run(run())
        self.assertNotIn('actual_model', str(public))
        self.assertEqual(logs.list()[0]['detail']['actual_model'], 'stream-model')

    def test_image_task_id_overrides_response_endpoint_type(self):
        from services.log_diagnostics import normalize_call_detail
        self.assertEqual(normalize_call_detail({'endpoint': '/v1/responses', 'image_task_id': 'job'})['task_type'], 'image')
