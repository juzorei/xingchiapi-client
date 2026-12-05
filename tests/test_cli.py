import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.legacy = self.root / 'legacy.json'
        self.journal = self.root / 'account.jsonl'
        self.state = {
            'site': 'https://xingchiapi.com',
            'email': 'owner@example.org',
            'password': 'private-password-for-test',
            'stage': 'checked_in',
            'api_key': 'sk-' + 'a' * 40,
            'api_key_name': 'zcode-primary',
            'api_group': 'GPT公益',
            'api_base_url': 'https://api.xingchiapi.com/v1',
        }
        self.legacy.write_text(json.dumps(self.state), encoding='utf-8')

    def invoke(self, *arguments):
        import xingchi

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = xingchi.main([*arguments, '--execution-mode', 'http'])
        return code, out.getvalue(), err.getvalue()

    def test_status_imports_legacy_and_checks_key_without_login(self):
        with patch('xingchi.Service') as factory:
            factory.return_value.models.return_value = ['model-a']
            before = self.legacy.read_bytes()
            code, out, err = self.invoke(
                'status', '--state', str(self.journal), '--import-state', str(self.legacy),
            )
            self.assertEqual(code, 0, err)
            result = json.loads(out)
            self.assertEqual(result['models'], ['model-a'])
            self.assertEqual(result['email'], 'owner@example.org')
            self.assertNotIn(self.state['api_key'], out + err)
            self.assertNotIn(self.state['password'], out + err)
            self.assertEqual(self.legacy.read_bytes(), before)
            factory.return_value.login.assert_not_called()
            factory.return_value.register.assert_not_called()
            factory.return_value.checkin.assert_not_called()
            self.assertTrue(self.journal.exists())

    def test_status_without_key_returns_failure(self):
        self.state.pop('api_key')
        self.legacy.write_text(json.dumps(self.state), encoding='utf-8')
        with patch('xingchi.Service') as factory:
            code, out, err = self.invoke('status', '--state', str(self.journal), '--import-state', str(self.legacy))
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertTrue(err.strip())
        factory.return_value.models.assert_not_called()

    def test_network_failure_is_nonzero_and_hides_private_exception_data(self):
        from xingchi_http import ApiError

        with patch('xingchi.Service') as factory:
            factory.return_value.models.side_effect = ApiError('Сетевая ошибка.')
            code, out, err = self.invoke('status', '--state', str(self.journal), '--import-state', str(self.legacy))
        self.assertEqual(code, 2)
        self.assertNotIn(self.state['api_key'], out + err)
        self.assertNotIn('Traceback', err)

    def test_checkin_uses_saved_account_without_mutating_an_already_claimed_journal(self):
        from xingchi_state import StateStore

        email = 'owner@example.org'
        password = 'private-password-for-test'
        captcha = 'synthetic-checkin-turnstile'
        login_token = 'synthetic-checkin-login-token'
        management = 'https://xingchiapi.com/api/v1'
        checkin_status = {'enabled': True, 'claimed_today': True, 'total_count': 4, 'total_amount': 301.5}
        saved = dict(self.state)
        saved.update(stage='complete', check_in=checkin_status, checkin_pending=False)
        StateStore(self.journal).append(saved)
        before = self.journal.read_bytes()

        with patch.dict(os.environ, {'XINGCHI_TURNSTILE_TOKEN': captcha}):
            with patch(
                'xingchi_api.JsonHttp.request',
                side_effect=[{'access_token': login_token}, checkin_status],
            ) as http:
                code, out, err = self.invoke('checkin', '--state', str(self.journal))

        self.assertEqual(code, 0, err)
        self.assertEqual(err, '')
        self.assertEqual(http.call_args_list, [
            call(
                'POST', management + '/auth/login',
                body={'email': email, 'password': password, 'turnstile_token': captcha},
            ),
            call('GET', management + '/user/checkin?timezone=UTC', token=login_token),
        ])
        result = json.loads(out)
        self.assertEqual(result['email'], email)
        self.assertEqual(result['stage'], 'complete')
        self.assertTrue(result['claimed_today'])
        self.assertEqual(result['check_in'], checkin_status)
        self.assertEqual(result['state_file'], str(self.journal.resolve()))
        for secret in (password, captcha, login_token, self.state['api_key']):
            self.assertNotIn(secret, out + err)
        self.assertEqual(self.journal.read_bytes(), before)

    def test_checkin_posts_once_for_unclaimed_day_and_outputs_server_amount(self):
        from xingchi_state import StateStore

        email = 'owner@example.org'
        password = 'private-password-for-test'
        captcha = 'synthetic-checkin-turnstile'
        login_token = 'synthetic-checkin-login-token'
        management = 'https://xingchiapi.com/api/v1'
        unclaimed = {'enabled': True, 'claimed_today': False, 'total_count': 4, 'total_amount': 301.5}
        claimed = {'enabled': True, 'claimed_today': True, 'total_count': 5, 'total_amount': 601.5}
        saved = dict(self.state)
        saved.update(stage='complete', check_in=unclaimed, checkin_pending=False)
        StateStore(self.journal).append(saved)

        with patch.dict(os.environ, {'XINGCHI_TURNSTILE_TOKEN': captcha}):
            with patch(
                'xingchi_api.JsonHttp.request',
                side_effect=[
                    {'access_token': login_token},
                    unclaimed,
                    {'amount': 300.0, 'status': claimed},
                    claimed,
                ],
            ) as http:
                code, out, err = self.invoke('checkin', '--state', str(self.journal))

        self.assertEqual(code, 0, err)
        self.assertEqual(http.call_args_list, [
            call(
                'POST', management + '/auth/login',
                body={'email': email, 'password': password, 'turnstile_token': captcha},
            ),
            call('GET', management + '/user/checkin?timezone=UTC', token=login_token),
            call('POST', management + '/user/checkin', token=login_token),
            call('GET', management + '/user/checkin?timezone=UTC', token=login_token),
        ])
        result = json.loads(out)
        self.assertEqual(result['amount'], 300.0)
        self.assertTrue(result['claimed_today'])
        self.assertEqual(result['stage'], 'complete')
        for secret in (password, captcha, login_token, self.state['api_key']):
            self.assertNotIn(secret, out + err)
        records = [json.loads(line) for line in self.journal.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(records[-2]['checkin_pending'], True)
        self.assertEqual(records[-2]['stage'], 'complete')
        self.assertEqual(records[-1]['checkin_pending'], False)
        self.assertEqual(records[-1]['stage'], 'complete')
        self.assertEqual(records[-1]['check_in'], claimed)

    def test_checkin_parser_rejects_email_and_import_options(self):
        import xingchi

        for option in ('--email', '--import-state'):
            with self.subTest(option=option):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as raised:
                        xingchi.parser().parse_args(['checkin', option, 'value'])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn('unrecognized arguments', err.getvalue())

    def test_run_provisions_account_and_resumes_without_duplicate_mutations(self):
        from xingchi_state import StateStore

        checked_at = datetime(2026, 11, 27, 12, 34, 56, tzinfo=timezone.utc)
        email = 'cli-integration@example.invalid'
        password = 'synthetic-cli-password'
        captcha = 'synthetic-cli-turnstile-token'
        registered_token = 'synthetic-register-token'
        login_token = 'synthetic-login-token'
        api_key = 'sk-cli-integration-0123456789abcdef0123456789abcdef3456'
        key_name = 'cli-integration-primary'
        management = 'https://xingchiapi.com/api/v1'
        models_url = 'https://api.xingchiapi.com/v1/models'
        keys_url = management + '/keys?timezone=UTC&page=1&page_size=100&sort_by=created_at&sort_order=asc'
        settings = {
            'registration_enabled': True, 'email_verify_enabled': False,
            'invitation_code_enabled': False, 'turnstile_enabled': True,
            'tencent_captcha_enabled': False, 'aliyun_captcha_enabled': False,
        }
        unclaimed = {'enabled': True, 'claimed_today': False, 'total_count': 0, 'total_amount': 0}
        claimed = {'enabled': True, 'claimed_today': True, 'total_count': 1, 'total_amount': 1.25}
        groups = [{'id': 17, 'name': 'GPT公益'}]
        key_record = {'id': 73, 'name': key_name, 'group_id': 17, 'key': api_key, 'status': 'active'}
        model_response = {'data': [{'id': 'model-a'}, {'id': 'model-b'}]}
        auth_body = {'email': email, 'password': password, 'turnstile_token': captcha}
        scenarios = [
            (
                ('run', '--state', str(self.journal), '--email', email, '--key-name', key_name),
                [
                    (call('GET', management + '/settings/public', token=None), settings),
                    (call('POST', management + '/auth/register', body=auth_body), {'access_token': registered_token}),
                    (call('GET', management + '/user/checkin?timezone=UTC', token=registered_token), unclaimed),
                    (call('POST', management + '/user/checkin', token=registered_token), {'amount': 1.25, 'status': claimed}),
                    (call('GET', management + '/user/checkin?timezone=UTC', token=registered_token), claimed),
                    (call('GET', management + '/auth/me', token=registered_token), {'balance': 912.375}),
                    (call('GET', management + '/groups/available?timezone=UTC', token=registered_token), groups),
                    (call('GET', keys_url, token=registered_token), {'items': [], 'total': 0, 'pages': 0}),
                    (call('POST', management + '/keys', token=registered_token, body={'name': key_name, 'group_id': 17}), key_record),
                    (call('GET', models_url, token=api_key, raw=True), model_response),
                ],
            ),
            (
                ('run', '--state', str(self.journal)),
                [
                    (call('POST', management + '/auth/login', body=auth_body), {'access_token': login_token}),
                    (call('GET', management + '/user/checkin?timezone=UTC', token=login_token), claimed),
                    (call('GET', management + '/auth/me', token=login_token), {'balance': 912.375}),
                    (call('GET', management + '/groups/available?timezone=UTC', token=login_token), groups),
                    (call('GET', keys_url, token=login_token), {'items': [key_record], 'total': 1, 'pages': 1}),
                    (call('GET', models_url, token=api_key, raw=True), model_response),
                ],
            ),
        ]
        expected_state = {
            'site': 'https://xingchiapi.com', 'email': email, 'password': password,
            'stage': 'complete', 'api_key': api_key, 'api_key_name': key_name,
            'api_group': 'GPT公益', 'api_base_url': 'https://api.xingchiapi.com/v1',
            'api_keys': [{
                'id': 73, 'name': key_name, 'group': 'GPT公益', 'group_id': 17,
                'key': api_key, 'status': 'active', 'quota': None,
            }],
            'api_key_pending_group_id': None, 'api_key_pending_name': None,
            'check_in': claimed, 'checkin_pending': False, 'models': ['model-a', 'model-b'],
            'check_in_checked_at': '2026-11-27T12:34:56+00:00',
            'check_in_date': '2026-11-27',
            'balance': 912.375, 'balance_checked_at': '2026-11-27T12:34:56+00:00',
            'balance_error': None,
        }
        expected_summary = {
            'email': email, 'stage': 'complete', 'api_key_masked': 'sk-cli…3456',
            'api_base_url': 'https://api.xingchiapi.com/v1',
            'models': ['model-a', 'model-b'], 'state_file': str(self.journal.resolve()),
        }
        previous_records = []
        self.assertFalse(self.journal.exists())
        with patch.dict(os.environ, {'XINGCHI_PASSWORD': password, 'XINGCHI_TURNSTILE_TOKEN': captcha}):
            for run_number, (arguments, exchanges) in enumerate(scenarios, start=1):
                balance_checked_at = (
                    '2026-11-27T12:34:56+00:00' if run_number == 1 else '2026-11-27T13:34:56+00:00'
                )
                expected_state['balance_checked_at'] = balance_checked_at
                with (
                    patch('xingchi_api.JsonHttp.request', side_effect=[response for _, response in exchanges]) as http,
                    patch('xingchi_checkin.datetime', wraps=datetime) as clock,
                    patch('xingchi_flow.utc_now', return_value=balance_checked_at),
                ):
                    clock.now.return_value = checked_at if run_number == 1 else checked_at.replace(hour=13)
                    code, out, err = self.invoke(*arguments)
                self.assertEqual(code, 0, f'Запуск {run_number}: {err}')
                self.assertEqual(err, '')
                self.assertEqual(http.call_args_list, [request for request, _ in exchanges])
                self.assertEqual(json.loads(out), expected_summary)
                for secret in (password, captcha, registered_token, login_token, api_key):
                    self.assertNotIn(secret, out + err)

                journal_text = self.journal.read_text(encoding='utf-8')
                records = [json.loads(line) for line in journal_text.splitlines()]
                self.assertGreater(len(records), len(previous_records))
                self.assertEqual(records[:len(previous_records)], previous_records)
                self.assertEqual(records[-1], expected_state)
                self.assertEqual(StateStore(self.journal).load(), expected_state)
                checkin_date_fields = {'check_in_checked_at', 'check_in_date'}
                balance_fields = {'balance', 'balance_checked_at', 'balance_error'}
                for record in records:
                    self.assertTrue(
                        (expected_state.keys()
                         - {'checkin_pending', 'api_keys', 'api_key_pending_group_id',
                            'api_key_pending_name'}
                         - checkin_date_fields - balance_fields)
                        <= record.keys()
                    )
                    if record['stage'] in ('prepared', 'registering', 'registered'):
                        self.assertEqual(checkin_date_fields & record.keys(), set())
                    else:
                        for field in checkin_date_fields:
                            self.assertEqual(record[field], expected_state[field])
                for secret in (captcha, registered_token, login_token):
                    self.assertNotIn(secret, journal_text)
                if run_number == 1:
                    self.assertEqual([record['stage'] for record in records], [
                        'prepared', 'registering', 'registered', 'checking_in',
                        'checked_in', 'checked_in', 'creating_key', 'key_created', 'complete',
                    ])
                    for record in records[:5]:
                        self.assertEqual(balance_fields & record.keys(), set())
                else:
                    self.assertTrue(all(record['stage'] == 'complete' for record in records[len(previous_records):]))
                balance_records = records[5:] if run_number == 1 else records[len(previous_records):]
                for record in balance_records:
                    for field in balance_fields:
                        self.assertEqual(record[field], expected_state[field])
                previous_records = records

    def test_run_reads_password_and_captcha_only_from_environment(self):
        with patch.dict(os.environ, {'XINGCHI_PASSWORD': 'test-password', 'XINGCHI_TURNSTILE_TOKEN': 'one-use-token'}):
            with patch('xingchi.Service'), patch('xingchi.Provisioner') as flow:
                flow.return_value.run.return_value = self.state
                code, out, err = self.invoke('run', '--state', str(self.journal), '--email', 'owner@example.org')
        self.assertEqual(code, 0, err)
        self.assertEqual(flow.return_value.run.call_args.kwargs['password'], 'test-password')
        self.assertEqual(flow.return_value.run.call_args.kwargs['captcha_token'], 'one-use-token')
        self.assertNotIn('one-use-token', out + err)
        self.assertNotIn('test-password', out + err)

    def test_foreign_site_import_is_rejected_before_writing_or_sending_key(self):
        self.state['site'] = 'https://other-provider.invalid'
        self.legacy.write_text(json.dumps(self.state), encoding='utf-8')
        before = self.legacy.read_bytes()
        with patch('xingchi_api.JsonHttp.request', return_value={'data': [{'id': 'model-a'}]}) as network:
            code, out, err = self.invoke(
                'status', '--state', str(self.journal), '--import-state', str(self.legacy),
            )
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertTrue(err.strip())
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.legacy.read_bytes(), before)
        self.assertNotIn(self.state['api_key'], err)
        network.assert_not_called()

    def test_status_rejects_loaded_foreign_site_before_sending_key(self):
        from xingchi_state import StateStore

        self.state['site'] = 'https://other-provider.invalid'
        StateStore(self.journal).append(self.state)
        before = self.journal.read_bytes()
        with patch('xingchi_api.JsonHttp.request', return_value={'data': [{'id': 'model-a'}]}) as network:
            code, out, err = self.invoke('status', '--state', str(self.journal))
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertTrue(err.strip())
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertNotIn(self.state['api_key'], err)
        network.assert_not_called()

    def test_existing_journal_cannot_be_replaced_by_different_legacy_email(self):
        from xingchi_state import StateStore

        store = StateStore(self.journal)
        store.append(self.state)
        before = self.journal.read_bytes()
        self.state['email'] = 'different@example.org'
        self.legacy.write_text(json.dumps(self.state), encoding='utf-8')
        with patch('xingchi.Service'):
            code, _, _ = self.invoke('status', '--state', str(self.journal), '--import-state', str(self.legacy))
        self.assertEqual(code, 2)
        self.assertEqual(self.journal.read_bytes(), before)


    def test_checkin_text_format_is_human_readable_and_hides_secrets(self):
        from xingchi_state import StateStore

        email = 'owner@example.org'
        password = 'private-password-for-test'
        captcha = 'synthetic-checkin-turnstile'
        login_token = 'synthetic-checkin-login-token'
        management = 'https://xingchiapi.com/api/v1'
        claimed = {'enabled': True, 'claimed_today': True, 'total_count': 5, 'total_amount': 601.5}
        saved = dict(self.state)
        saved.update(stage='complete', check_in=claimed, checkin_pending=False)
        StateStore(self.journal).append(saved)

        with patch.dict(os.environ, {'XINGCHI_TURNSTILE_TOKEN': captcha}):
            with patch(
                'xingchi_api.JsonHttp.request',
                side_effect=[{'access_token': login_token}, claimed],
            ):
                code, out, err = self.invoke('checkin', '--state', str(self.journal), '--format', 'text')

        self.assertEqual(code, 0, err)
        self.assertEqual(err, '')
        self.assertIn('Аккаунт: ' + email, out)
        self.assertIn('Отметка за сегодня: получена', out)
        self.assertIn('Всего накоплено: 601.5', out)
        self.assertIn('Дней отмечено: 5', out)
        self.assertIn(str(self.journal.resolve()), out)
        for secret in (password, captcha, login_token, self.state['api_key']):
            self.assertNotIn(secret, out + err)

    def test_run_text_format_reports_stage_and_models(self):
        state = dict(self.state)
        state.update(stage='complete', models=['model-a', 'model-b'])
        with patch('xingchi.Service'), patch('xingchi.Provisioner') as flow:
            flow.return_value.run.return_value = state
            code, out, err = self.invoke('run', '--state', str(self.journal), '--format', 'text')

        self.assertEqual(code, 0, err)
        self.assertIn('Этап: complete', out)
        self.assertIn('API-ключ: sk-aaa…aaaa', out)
        self.assertIn('Моделей доступно: 2 (model-a, model-b)', out)
        self.assertNotIn(self.state['api_key'], out + err)
        self.assertNotIn(self.state['password'], out + err)


if __name__ == '__main__':
    unittest.main()
