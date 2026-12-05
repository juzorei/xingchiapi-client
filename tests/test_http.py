import http.client
import io
import json
import unittest
import urllib.error
from unittest.mock import Mock, patch


class JsonHttpTests(unittest.TestCase):
    def client(self, response=b'{"code":0,"data":{"ok":true}}'):
        from xingchi_http import JsonHttp

        opener = Mock()
        stream = io.BytesIO(response)
        stream.status = 200
        opener.open.return_value = stream
        return JsonHttp(opener=opener), opener

    def test_sends_json_and_bearer_to_management_api(self):
        client, opener = self.client()
        data = client.request(
            'POST', 'https://xingchiapi.com/api/v1/keys',
            body={'name': 'primary', 'group_id': 4}, token='test-token',
        )
        request = opener.open.call_args.args[0]
        self.assertEqual(data, {'ok': True})
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-token')
        self.assertEqual(request.get_header('X-user-ui-request'), '1')
        self.assertEqual(json.loads(request.data), {'name': 'primary', 'group_id': 4})
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 25.0)

    def test_raw_models_response_keeps_data_envelope(self):
        client, _ = self.client(b'{"object":"list","data":[{"id":"model-a"}]}')
        result = client.request('GET', 'https://api.xingchiapi.com/v1/models', token='test-key', raw=True)
        self.assertEqual(result, {'object': 'list', 'data': [{'id': 'model-a'}]})

    def test_rate_limit_is_reported_without_retry_or_secret_echo(self):
        from xingchi_http import ApiError

        client, opener = self.client()
        opener.open.side_effect = urllib.error.HTTPError(
            'https://xingchiapi.com/api/v1/keys', 429, 'Too Many Requests',
            {'Retry-After': '90'}, io.BytesIO(b'{"message":"test-token private-password"}'),
        )
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/keys', token='test-token')
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, '90')
        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn('test-token', str(caught.exception))
        self.assertEqual(opener.open.call_count, 1)

    def test_timeout_after_post_is_uncertain_and_never_retried(self):
        from xingchi_http import ApiError

        client, opener = self.client()
        opener.open.side_effect = TimeoutError('private-password')
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/auth/register', body={'password': 'private-password'})
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn('private-password', str(caught.exception))
        self.assertEqual(opener.open.call_count, 1)

    def test_bad_success_json_after_post_is_uncertain(self):
        from xingchi_http import ApiError

        client, _ = self.client(b'<html>unexpected</html>')
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/keys')
        self.assertTrue(caught.exception.uncertain)

    def test_application_error_does_not_become_success(self):
        from xingchi_http import ApiError

        client, _ = self.client(b'{"code":403,"message":"private-password","data":null}')
        with self.assertRaises(ApiError) as caught:
            client.request('GET', 'https://xingchiapi.com/api/v1/keys')
        self.assertEqual(caught.exception.code, 403)
        self.assertNotIn('private-password', str(caught.exception))

    def test_forbidden_user_not_active_is_account_disabled(self):
        from xingchi_http import AccountDisabled

        for method in ('GET', 'POST'):
            client, opener = self.client()
            opener.open.side_effect = urllib.error.HTTPError(
                'https://xingchiapi.com/api/v1/auth/me', 403, 'Forbidden',
                {'Retry-After': '9'}, io.BytesIO(b'{"code":"USER_NOT_ACTIVE","data":null}'),
            )
            with self.subTest(method=method), self.assertRaises(AccountDisabled) as caught:
                client.request(method, 'https://xingchiapi.com/api/v1/auth/me')
            self.assertEqual(caught.exception.code, 'USER_NOT_ACTIVE')
            self.assertFalse(caught.exception.uncertain)
            self.assertEqual(str(caught.exception), 'Аккаунт отключён на сайте.')
            self.assertEqual(opener.open.call_count, 1)

    def test_forbidden_other_code_keeps_status_retry_and_ordinary_error(self):
        from xingchi_http import AccountDisabled, ApiError

        client, opener = self.client()
        opener.open.side_effect = urllib.error.HTTPError(
            'https://xingchiapi.com/api/v1/auth/me', 403, 'Forbidden',
            {'Retry-After': '9'}, io.BytesIO(b'{"code":"CAPTCHA_REQUIRED","message":"private-password"}'),
        )
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/auth/me')
        self.assertNotIsInstance(caught.exception, AccountDisabled)
        self.assertEqual(caught.exception.status, 403)
        self.assertIsNone(caught.exception.code)
        self.assertEqual(caught.exception.retry_after, '9')
        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn('private-password', str(caught.exception))

    def test_too_many_requests_is_not_account_disabled(self):
        from xingchi_http import AccountDisabled, ApiError

        client, opener = self.client()
        opener.open.side_effect = urllib.error.HTTPError(
            'https://xingchiapi.com/api/v1/auth/me', 429, 'Too Many Requests',
            {'Retry-After': '9'}, io.BytesIO(b'{"code":"USER_NOT_ACTIVE","data":null}'),
        )
        with self.assertRaises(ApiError) as caught:
            client.request('GET', 'https://xingchiapi.com/api/v1/auth/me')
        self.assertNotIsInstance(caught.exception, AccountDisabled)
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, '9')

    def test_user_not_active_string_code_is_account_disabled(self):
        from xingchi_http import AccountDisabled

        for method in ('GET', 'POST'):
            client, _ = self.client(b'{"code":"USER_NOT_ACTIVE","data":null}')
            with self.subTest(method=method), self.assertRaises(AccountDisabled) as caught:
                client.request(method, 'https://xingchiapi.com/api/v1/keys')
            self.assertEqual(caught.exception.code, 'USER_NOT_ACTIVE')
            self.assertFalse(caught.exception.uncertain)
            self.assertEqual(str(caught.exception), 'Аккаунт отключён на сайте.')

    def test_other_string_codes_are_preserved_and_int_code_is_unchanged(self):
        from xingchi_http import AccountDisabled, ApiError

        client, _ = self.client(b'{"code":"RATE_LIMITED","data":null}')
        with self.assertRaises(ApiError) as caught:
            client.request('GET', 'https://xingchiapi.com/api/v1/keys')
        self.assertNotIsInstance(caught.exception, AccountDisabled)
        self.assertEqual(caught.exception.code, 'RATE_LIMITED')
        self.assertFalse(caught.exception.uncertain)

        client, _ = self.client(b'{"code":403,"data":null}')
        with self.assertRaises(ApiError) as caught:
            client.request('GET', 'https://xingchiapi.com/api/v1/keys')
        self.assertEqual(caught.exception.code, 403)

    def test_non_token_string_codes_are_rejected_as_structure(self):
        from xingchi_http import ApiError

        for code in ('0', 'user_not_active', 'AB', 'A' * 66, 'USER_NOT_ACTIVE '):
            with self.subTest(code=code):
                payload = json.dumps({'code': code, 'data': {}}).encode('utf-8')
                client, _ = self.client(payload)
                with self.assertRaises(ApiError) as caught:
                    client.request('GET', 'https://xingchiapi.com/api/v1/keys')
                self.assertNotIn('USER_NOT_ACTIVE', str(caught.exception))

    def test_management_envelope_requires_success_code(self):
        from xingchi_http import ApiError

        for body in (b'{"data":[]}', b'[]', b'{"code":0}'):
            with self.subTest(body=body):
                client, _ = self.client(body)
                with self.assertRaises(ApiError):
                    client.request('GET', 'https://xingchiapi.com/api/v1/keys')

    def test_credentials_never_go_to_unapproved_origin(self):
        from xingchi_http import ApiError

        for url in (
            'http://xingchiapi.com/api/v1/keys',
            'https://xingchiapi.com.evil.example/api/v1/keys',
            'https://name:password@xingchiapi.com/api/v1/keys',
            'https://xingchiapi.com:444/api/v1/keys',
        ):
            with self.subTest(url=url):
                client, opener = self.client()
                with self.assertRaises(ApiError):
                    client.request('GET', url, token='test-key')
                opener.open.assert_not_called()

    def test_incomplete_post_response_is_uncertain_without_retry(self):
        from xingchi_http import ApiError

        client, opener = self.client()
        stream = Mock()
        stream.__enter__ = Mock(return_value=stream)
        stream.__exit__ = Mock(return_value=False)
        stream.read.side_effect = http.client.IncompleteRead(b'private-key')
        opener.open.return_value = stream
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/keys')
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn('private-key', str(caught.exception))
        self.assertEqual(opener.open.call_count, 1)

    def test_post_redirect_is_uncertain_without_following(self):
        from xingchi_http import ApiError

        client, opener = self.client()
        opener.open.side_effect = urllib.error.HTTPError(
            'https://xingchiapi.com/api/v1/keys', 303, 'See Other',
            {'Location': 'https://other.example/'}, io.BytesIO(b''),
        )
        with self.assertRaises(ApiError) as caught:
            client.request('POST', 'https://xingchiapi.com/api/v1/keys')
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(caught.exception.status, 303)
        self.assertEqual(opener.open.call_count, 1)

    def test_invalid_envelope_code_after_post_is_uncertain(self):
        from xingchi_http import ApiError

        for code in (None, False, {}, [], '0'):
            with self.subTest(code=code):
                payload = json.dumps({'code': code, 'data': {}}).encode('utf-8')
                client, _ = self.client(payload)
                with self.assertRaises(ApiError) as caught:
                    client.request('POST', 'https://xingchiapi.com/api/v1/keys')
                self.assertTrue(caught.exception.uncertain)

    def test_inference_does_not_receive_management_ui_header(self):
        client, opener = self.client(b'{"data":[]}')
        client.request('GET', 'https://api.xingchiapi.com/v1/models', token='test-key', raw=True)
        self.assertIsNone(opener.open.call_args.args[0].get_header('X-user-ui-request'))

    def test_malformed_url_is_rejected_before_sending(self):
        from xingchi_http import ApiError

        client, opener = self.client()
        with self.assertRaises(ApiError):
            client.request('GET', 'https://[broken/', token='test-key')
        opener.open.assert_not_called()

    def test_redirect_is_not_followed(self):
        from xingchi_http import NoRedirect

        handler = NoRedirect()
        result = handler.redirect_request(None, None, 302, 'Found', {}, 'https://other.example/')
        self.assertIsNone(result)


class SafeReadResilienceTests(unittest.TestCase):
    URL = 'https://xingchiapi.com/api/v1/user/checkin'

    @staticmethod
    def response():
        stream = io.BytesIO(b'{"code":0,"data":{"ok":true}}')
        stream.status = 200
        return stream

    def error(self, status, retry_after=None):
        headers = {} if retry_after is None else {'Retry-After': retry_after}
        return urllib.error.HTTPError(
            self.URL, status, 'synthetic-secret', headers,
            io.BytesIO(b'{"message":"synthetic-secret"}'),
        )

    def test_retry_after_keeps_valid_delta_seconds_and_http_dates(self):
        from xingchi_http import ApiError, JsonHttp

        for header in (
            '0', '90', 'Fri, 27 Nov 2026 12:00:00 GMT',
            'Sunday, 06-Nov-94 08:49:37 GMT', 'Sun Nov  6 08:49:37 1994',
        ):
            opener = Mock()
            opener.open.side_effect = self.error(429, header)
            with self.subTest(header=header), self.assertRaises(ApiError) as caught:
                JsonHttp(opener=opener).request('GET', self.URL)
            self.assertEqual(caught.exception.retry_after, header)
            self.assertNotIn('synthetic-secret', str(caught.exception))
            self.assertEqual(opener.open.call_count, 1)

    def test_retry_after_drops_malformed_unbounded_and_injected_values(self):
        from xingchi_http import ApiError, JsonHttp

        for header in (
            '-1', '+1', '1.5', 'NaN', 'inf', '９０', '9' * 11,
            'Fri, 99 Nov 2026 12:00:00 GMT', 'Fri, 27 Nov 2026 12:00:00',
            'Fri, 27 Nov 2026 12:00:00 GMT\r\nX-Secret: injected',
            'Fri, 27 Nov 2026 12:00:00 synthetic-secret',
        ):
            opener = Mock()
            opener.open.side_effect = self.error(429, header)
            with self.subTest(header=header), self.assertRaises(ApiError) as caught:
                JsonHttp(opener=opener).request('GET', self.URL)
            self.assertIsNone(caught.exception.retry_after)
            self.assertNotIn('injected', str(caught.exception))
            self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_safe_read_recovers_once_from_network_or_temporary_http_failure(self):
        from xingchi_http import JsonHttp

        for method in ('GET', 'HEAD'):
            for failure in (TimeoutError('synthetic-secret'), self.error(502), self.error(503), self.error(504)):
                opener = Mock()
                opener.open.side_effect = [failure, self.response()]
                with self.subTest(method=method, failure=type(failure).__name__), patch('time.sleep'):
                    try:
                        result = JsonHttp(opener=opener).request(method, self.URL)
                    except Exception as exc:
                        self.fail(f'Безопасное чтение не восстановилось: {type(exc).__name__}')
                    self.assertEqual(result, {'ok': True})
                    self.assertEqual(opener.open.call_count, 2)

    def test_retry_budget_caps_total_backoff_and_attempt_timeouts(self):
        from xingchi_http import ApiError, JsonHttp

        clock = [0.0]
        sleeps = []

        def wait(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        def fail(request, *, timeout):
            clock[0] += 0.1
            raise TimeoutError('synthetic-secret')

        opener = Mock()
        opener.open.side_effect = fail
        with patch('time.monotonic', side_effect=lambda: clock[0]), patch('time.sleep', side_effect=wait):
            with self.assertRaises(ApiError) as caught:
                JsonHttp(opener=opener, max_retries=5, retry_backoff=0.5, retry_budget=1.0).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(sleeps, [0.5])
        self.assertAlmostEqual(opener.open.call_args_list[0].kwargs['timeout'], 1.0)
        self.assertAlmostEqual(opener.open.call_args_list[1].kwargs['timeout'], 0.4)
        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_retry_after_larger_than_budget_is_not_shortened(self):
        from xingchi_http import ApiError, JsonHttp

        opener = Mock()
        opener.open.side_effect = self.error(503, '90')
        with patch('time.sleep') as sleep, self.assertRaises(ApiError) as caught:
            JsonHttp(opener=opener, max_retries=3, retry_budget=1.0).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.retry_after, '90')

    def test_http_date_retry_delay_is_used_without_real_sleep(self):
        from xingchi_http import JsonHttp

        opener = Mock()
        opener.open.side_effect = [self.error(503, 'Fri, 27 Nov 2026 12:00:02 GMT'), self.response()]
        with patch('time.time', return_value=1795780800.0), patch('time.sleep') as sleep:
            self.assertEqual(JsonHttp(opener=opener).request('GET', self.URL), {'ok': True})
        sleep.assert_called_once_with(2.0)

    def test_post_and_other_methods_never_retry_even_when_enabled(self):
        from xingchi_http import ApiError, JsonHttp

        for method, body in (('POST', {}), ('PUT', {}), ('DELETE', None), ('OPTIONS', None), ('GET', {})):
            for status in (429, 502, 503, 504):
                opener = Mock()
                opener.open.side_effect = self.error(status, '1')
                with self.subTest(method=method, status=status), patch('time.sleep') as sleep:
                    with self.assertRaises(ApiError):
                        JsonHttp(opener=opener, max_retries=3).request(method, self.URL, body=body)
                self.assertEqual(opener.open.call_count, 1)
                sleep.assert_not_called()

    def test_unretryable_http_and_invalid_json_reads_fail_without_retry(self):
        from xingchi_http import ApiError, JsonHttp

        for status in (301, 400, 401, 403, 404, 429, 500, 501):
            opener = Mock()
            opener.open.side_effect = self.error(status)
            with self.subTest(status=status), patch('time.sleep') as sleep, self.assertRaises(ApiError):
                JsonHttp(opener=opener).request('GET', self.URL)
            self.assertEqual(opener.open.call_count, 1)
            sleep.assert_not_called()
        opener = Mock()
        stream = io.BytesIO(b'not-json')
        stream.status = 200
        opener.open.return_value = stream
        with self.assertRaises(ApiError):
            JsonHttp(opener=opener).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 1)

    def test_exhausted_read_keeps_last_http_status_and_retry_after(self):
        from xingchi_http import ApiError, JsonHttp

        opener = Mock()
        opener.open.side_effect = [self.error(502), self.error(503, '2')]
        with patch('time.sleep'), self.assertRaises(ApiError) as caught:
            JsonHttp(opener=opener).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.retry_after, '2')

    def test_configured_retries_stop_at_attempt_limit_with_exponential_backoff(self):
        from xingchi_http import ApiError, JsonHttp

        opener = Mock()
        opener.open.side_effect = [self.error(502), self.error(503), self.error(504, '1')]
        with patch('time.sleep') as sleep, self.assertRaises(ApiError) as caught:
            JsonHttp(opener=opener, max_retries=2).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(caught.exception.retry_after, '1')

    def test_budget_expired_during_backoff_prevents_another_attempt(self):
        from xingchi_http import ApiError, JsonHttp

        opener = Mock()
        opener.open.side_effect = TimeoutError('synthetic-secret')
        with patch('time.monotonic', side_effect=[0.0, 0.1, 2.0]), patch('time.sleep') as sleep:
            with self.assertRaises(ApiError):
                JsonHttp(opener=opener, retry_budget=1.0).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_called_once_with(0.25)

    def test_zero_retry_configuration_is_supported(self):
        from xingchi_http import ApiError, JsonHttp

        opener = Mock()
        opener.open.side_effect = TimeoutError('synthetic-secret')
        with patch('time.sleep') as sleep, self.assertRaises(ApiError):
            JsonHttp(opener=opener, max_retries=0).request('GET', self.URL)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_invalid_retry_configuration_is_rejected(self):
        from xingchi_http import JsonHttp

        for kwargs in (
            {'max_retries': True}, {'max_retries': -1}, {'max_retries': 6}, {'max_retries': 1.5},
            {'retry_backoff': -1}, {'retry_backoff': float('nan')}, {'retry_backoff': float('inf')},
            {'retry_budget': 0}, {'retry_budget': -1}, {'retry_budget': float('nan')},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                JsonHttp(opener=Mock(), **kwargs)


if __name__ == '__main__':
    unittest.main()
