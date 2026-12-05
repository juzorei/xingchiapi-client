import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from xingchi_http import ApiError


class ServiceTests(unittest.TestCase):
    def service(self, response):
        from xingchi_api import Service

        http = Mock()
        http.request.return_value = response
        return Service(http=http), http

    def test_public_settings_uses_management_host_without_timezone(self):
        settings = {
            'registration_enabled': True,
            'email_verify_enabled': False,
            'invitation_code_enabled': False,
            'turnstile_enabled': True,
            'tencent_captcha_enabled': False,
            'aliyun_captcha_enabled': False,
        }
        service, http = self.service(settings)
        self.assertEqual(service.public_settings(), settings)
        args = http.request.call_args.args
        self.assertEqual(args[0], 'GET')
        self.assertEqual(urlsplit(args[1]).netloc, 'xingchiapi.com')
        self.assertEqual(urlsplit(args[1]).path, '/api/v1/settings/public')
        self.assertNotIn('timezone', parse_qs(urlsplit(args[1]).query))

    def test_missing_or_invalid_registration_flags_fail_closed(self):
        for settings in ({}, {'registration_enabled': 'true'}, []):
            with self.subTest(settings=settings):
                service, _ = self.service(settings)
                with self.assertRaises(ApiError):
                    service.public_settings()

    def test_groups_are_a_direct_list(self):
        groups = [{'id': 7, 'name': 'GPT公益'}]
        service, http = self.service(groups)
        self.assertEqual(service.groups('access-token'), groups)
        self.assertEqual(urlsplit(http.request.call_args.args[1]).path, '/api/v1/groups/available')
        self.assertEqual(http.request.call_args.kwargs['token'], 'access-token')

    def test_invalid_group_list_is_not_treated_as_empty(self):
        for value in ({'items': []}, [None], [{'id': True, 'name': 'x'}]):
            with self.subTest(value=value):
                service, _ = self.service(value)
                with self.assertRaises(ApiError):
                    service.groups('access-token')

    def test_create_key_sends_only_name_and_group(self):
        key = {'id': 9, 'name': 'primary', 'group_id': 7, 'key': 'sk-' + 'k' * 40, 'status': 'active'}
        service, http = self.service(key)
        self.assertEqual(service.create_key('access-token', 'primary', 7), key)
        self.assertEqual(http.request.call_args.args, ('POST', 'https://xingchiapi.com/api/v1/keys'))
        self.assertEqual(http.request.call_args.kwargs, {
            'token': 'access-token', 'body': {'name': 'primary', 'group_id': 7},
        })

    def test_create_key_sends_requested_quota_and_omits_missing_one(self):
        key = {'id': 9, 'name': 'primary', 'group_id': 7, 'key': 'sk-' + 'k' * 40, 'status': 'active'}
        for quota in (0, 12.5):
            service, http = self.service(key)
            with self.subTest(quota=quota):
                self.assertEqual(service.create_key('access-token', 'primary', 7, quota=quota), key)
                self.assertEqual(http.request.call_args.kwargs['body'], {
                    'name': 'primary', 'group_id': 7, 'quota': quota,
                })
        service, http = self.service(key)
        service.create_key('access-token', 'primary', 7)
        self.assertNotIn('quota', http.request.call_args.kwargs['body'])

    def test_create_key_rejects_invalid_quota_before_network_without_echo(self):
        for quota in (-1, -0.5, float('nan'), float('inf'), float('-inf'),
                      True, '12.5', 'synthetic-secret'):
            service, http = self.service({})
            with self.subTest(quota=quota):
                with self.assertRaises(ApiError) as caught:
                    service.create_key('access-token', 'primary', 7, quota=quota)
                http.request.assert_not_called()
                self.assertFalse(caught.exception.uncertain)
                self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_create_key_failure_never_echoes_response_key(self):
        secret = 'sk-' + 's' * 40
        service, _ = self.service({
            'id': 9, 'name': 'primary', 'group_id': 7, 'key': secret, 'status': 'inactive',
        })
        with self.assertRaises(ApiError) as caught:
            service.create_key('access-token', 'primary', 7)
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn(secret, str(caught.exception))

    def test_bad_key_creation_response_is_uncertain(self):
        for value in (None, {}, {'id': 9, 'key': 'sk-***', 'status': 'active'}):
            with self.subTest(value=value):
                service, _ = self.service(value)
                with self.assertRaises(ApiError) as caught:
                    service.create_key('access-token', 'primary', 7)
                self.assertTrue(caught.exception.uncertain)

    def test_models_uses_inference_host_and_raw_response(self):
        service, http = self.service({'object': 'list', 'data': [{'id': 'model-a'}, {'id': 'model-b'}]})
        self.assertEqual(service.models('sk-' + 'k' * 40), ['model-a', 'model-b'])
        args, kwargs = http.request.call_args
        self.assertEqual(args, ('GET', 'https://api.xingchiapi.com/v1/models'))
        self.assertTrue(kwargs['raw'])
        self.assertEqual(kwargs['token'], 'sk-' + 'k' * 40)

    def test_invalid_catalog_is_not_success(self):
        for value in ({}, {'data': []}, {'data': [{}]}, {'data': [{'id': 4}]}, {'data': [None]}):
            with self.subTest(value=value):
                service, _ = self.service(value)
                with self.assertRaises(ApiError):
                    service.models('sk-' + 'k' * 40)

    def test_masked_key_never_reaches_network(self):
        service, http = self.service({'data': []})
        for key in ('sk-' + '*' * 40, 'sk-' + 'k' * 30 + '…', 'short', 'sk-' + 'k' * 30 + '\r\n'):
            with self.subTest(key=key):
                with self.assertRaises(ApiError):
                    service.models(key)
        http.request.assert_not_called()

    def test_register_and_login_extract_access_token(self):
        for method in ('register', 'login'):
            with self.subTest(method=method):
                service, http = self.service({'access_token': 'access-token', 'user': {'id': 1}})
                result = getattr(service, method)('owner@example.org', 'private-password', 'captcha-once')
                self.assertEqual(result, 'access-token')
                self.assertEqual(http.request.call_args.args, (
                    'POST', 'https://xingchiapi.com/api/v1/auth/' + method,
                ))
                self.assertEqual(http.request.call_args.kwargs, {'body': {
                    'email': 'owner@example.org', 'password': 'private-password',
                    'turnstile_token': 'captcha-once',
                }})

    def test_auth_omits_missing_captcha(self):
        service, http = self.service({'access_token': 'access-token'})
        service.login('owner@example.org', 'private-password')
        self.assertNotIn('turnstile_token', http.request.call_args.kwargs['body'])

    def test_invalid_success_auth_response_is_uncertain(self):
        for value in (None, {}, {'access_token': ''}, {'access_token': 'bad\r\ntoken'}):
            with self.subTest(value=value):
                service, http = self.service(value)
                with self.assertRaises(ApiError) as caught:
                    service.register('owner@example.org', 'private-password')
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(http.request.call_count, 1)

    def test_unsupported_captcha_stops_at_settings(self):
        for flag in ('tencent_captcha_enabled', 'aliyun_captcha_enabled'):
            settings = dict.fromkeys((
                'registration_enabled', 'email_verify_enabled', 'invitation_code_enabled',
                'turnstile_enabled', 'tencent_captcha_enabled', 'aliyun_captcha_enabled',
            ), False)
            settings['registration_enabled'] = True
            settings[flag] = True
            service, http = self.service(settings)
            with self.subTest(flag=flag), self.assertRaises(ApiError):
                service.public_settings()
            self.assertEqual(http.request.call_count, 1)

    def test_checkin_status_uses_server_fields(self):
        status = {
            'enabled': True, 'claimed_today': False, 'amount': 300,
            'total_count': 2, 'total_amount': 600,
        }
        service, http = self.service(status)
        self.assertEqual(service.checkin_status('access-token'), status)
        args, kwargs = http.request.call_args
        self.assertEqual(args[0], 'GET')
        self.assertEqual(urlsplit(args[1]).path, '/api/v1/user/checkin')
        self.assertEqual(kwargs['token'], 'access-token')

    def test_unknown_or_disabled_checkin_is_not_claimed(self):
        for value in (
            {}, {'enabled': True, 'claimed_today': 'false'},
            {'enabled': False, 'claimed_today': False},
            {'enabled': True, 'claimed_today': False, 'amount': float('nan')},
        ):
            service, _ = self.service(value)
            with self.subTest(value=value), self.assertRaises(ApiError):
                service.checkin_status('access-token')

    def test_checkin_post_has_no_body_or_captcha(self):
        response = {'status': {'enabled': True, 'claimed_today': True}, 'amount': 300}
        service, http = self.service(response)
        self.assertEqual(service.checkin('access-token'), response)
        self.assertEqual(http.request.call_args.args, (
            'POST', 'https://xingchiapi.com/api/v1/user/checkin',
        ))
        self.assertEqual(http.request.call_args.kwargs, {'token': 'access-token'})

    def test_invalid_success_checkin_response_is_uncertain(self):
        for value in (None, {}, {'status': {'enabled': True, 'claimed_today': False}, 'amount': 300}):
            service, http = self.service(value)
            with self.subTest(value=value), self.assertRaises(ApiError) as caught:
                service.checkin('access-token')
            self.assertTrue(caught.exception.uncertain)
            self.assertEqual(http.request.call_count, 1)

    def test_keys_reads_all_pages_before_returning(self):
        from xingchi_api import Service

        rows = [
            {'id': i, 'name': 'primary', 'group_id': 7, 'key': 'sk-' + 'k' * 40, 'status': 'active'}
            for i in (1, 2)
        ]
        http = Mock()
        http.request.side_effect = [
            {'items': [rows[0]], 'total': 2, 'pages': 2},
            {'items': [rows[1]], 'total': 2, 'pages': 2},
        ]
        service = Service(http=http)
        self.assertEqual(service.keys('access-token'), rows)
        self.assertEqual(http.request.call_count, 2)
        queries = [parse_qs(urlsplit(call.args[1]).query) for call in http.request.call_args_list]
        self.assertEqual([q['page'] for q in queries], [['1'], ['2']])
        self.assertTrue(all(q['timezone'] == ['UTC'] for q in queries))

    def test_keys_empty_list_is_valid_only_with_consistent_totals(self):
        service, _ = self.service({'items': [], 'total': 0, 'pages': 0})
        self.assertEqual(service.keys('access-token'), [])
        service, _ = self.service({'items': [], 'total': 0, 'pages': 1})
        self.assertEqual(service.keys('access-token'), [])
        for value in (
            [], {}, {'items': [], 'total': 1, 'pages': 1},
            {'items': [], 'total': True, 'pages': 0},
            {'items': [], 'total': 0, 'pages': -1},
            {'items': [None], 'total': 1, 'pages': 1},
        ):
            service, _ = self.service(value)
            with self.subTest(value=value), self.assertRaises(ApiError):
                service.keys('access-token')

    def test_keys_rejects_repeated_pages_and_changing_totals(self):
        from xingchi_api import Service

        row = {'id': 1, 'name': 'primary', 'group_id': 7, 'key': 'sk-' + 'k' * 40, 'status': 'active'}
        for last in (
            {'items': [row], 'total': 2, 'pages': 2},
            {'items': [dict(row, id=2)], 'total': 3, 'pages': 2},
        ):
            http = Mock()
            http.request.side_effect = [{'items': [row], 'total': 2, 'pages': 2}, last]
            with self.subTest(last=last), self.assertRaises(ApiError):
                Service(http=http).keys('access-token')

    def test_unknown_create_response_recovers_key_from_list_once(self):
        from xingchi_api import Service

        key = {'id': 9, 'name': 'primary', 'group_id': 7, 'key': 'sk-' + 'k' * 40, 'status': 'active'}
        http = Mock()
        http.request.side_effect = [None, {'items': [key], 'total': 1, 'pages': 1}]
        self.assertEqual(Service(http=http).create_key('access-token', 'primary', 7), key)
        self.assertEqual([call.args[0] for call in http.request.call_args_list], ['POST', 'GET'])

    def test_unresolved_create_does_not_repeat_post(self):
        from xingchi_api import Service

        http = Mock()
        http.request.side_effect = [{}, {'items': [], 'total': 0, 'pages': 0}]
        with self.assertRaises(ApiError) as caught:
            Service(http=http).create_key('access-token', 'primary', 7)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual([call.args[0] for call in http.request.call_args_list], ['POST', 'GET'])

    def test_me_returns_balance_separately_from_rewards(self):
        profile = {'id': 1, 'balance': 0.0, 'rewards': 900}
        service, http = self.service(profile)
        self.assertEqual(service.me('access-token'), profile)
        self.assertEqual(http.request.call_args.args, (
            'GET', 'https://xingchiapi.com/api/v1/auth/me',
        ))
        self.assertEqual(http.request.call_args.kwargs, {'token': 'access-token'})

    def test_me_rejects_missing_nonfinite_negative_or_boolean_balance(self):
        for value in (
            None, {}, {'rewards': 300}, {'balance': True}, {'balance': -1},
            {'balance': float('nan')}, {'balance': float('inf')},
            {'balance': -float('inf')}, {'balance': '300'},
            {'balance': None}, {'balance': 'synthetic-secret'},
        ):
            service, _ = self.service(value)
            with self.subTest(value=value):
                with self.assertRaises(ApiError) as caught:
                    service.me('access-token')
                self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_me_accepts_finite_nonnegative_numeric_balance(self):
        for balance in (0, 1, 0.25, 10**100):
            service, _ = self.service({'balance': balance})
            with self.subTest(balance=balance):
                self.assertEqual(service.me('access-token')['balance'], balance)

    def test_nonpublic_management_get_keeps_utc_timezone(self):
        service, http = self.service([{'id': 7, 'name': 'test'}])
        service.groups('access-token')
        self.assertEqual(parse_qs(urlsplit(http.request.call_args.args[1]).query)['timezone'], ['UTC'])

    def test_key_reconciliation_preserves_cooldown_from_read_failure(self):
        from xingchi_api import Service

        http = Mock()
        http.request.side_effect = [
            {}, ApiError('Лимит запросов.', status=429, retry_after='90'),
        ]
        with self.assertRaises(ApiError) as caught:
            Service(http=http).create_key('access-token', 'primary', 7)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, '90')


if __name__ == '__main__':
    unittest.main()
