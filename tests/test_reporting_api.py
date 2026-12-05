"""Контракты reporting API на синтетических данных, без сети и аккаунтов."""

from __future__ import annotations

import copy
import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from xingchi_api import Service
from xingchi_http import ApiError, JsonHttp


class ReportingApiTests(unittest.TestCase):
    def setUp(self) -> None:
        guard = patch('socket.socket.connect', side_effect=AssertionError('Сеть запрещена в тесте.'))
        guard.start()
        self.addCleanup(guard.stop)

    def service(self, response: object) -> tuple[Service, Mock]:
        http = Mock(spec=JsonHttp)
        http.request.return_value = copy.deepcopy(response)
        return Service(http=http), http

    def invoke(self, service: Service, method: str, **params: object) -> dict:
        operation = getattr(service, method, None)
        self.assertTrue(callable(operation), f'Отсутствует Service.{method}')
        return operation('synthetic-token', **params)

    def assert_get(self, http: Mock, path: str, query: dict | None = None) -> None:
        self.assertEqual(http.request.call_count, 1)
        args, kwargs = http.request.call_args
        self.assertEqual(args[0], 'GET')
        parts = urlsplit(args[1])
        self.assertEqual((parts.scheme, parts.netloc, parts.path), (
            'https', 'xingchiapi.com', '/api/v1' + path,
        ))
        self.assertEqual(kwargs, {'token': 'synthetic-token'})
        self.assertEqual(parse_qs(parts.query), query or {'timezone': ['UTC']})

    def test_dashboard_keeps_metrics_and_projects_platforms_without_secrets(self) -> None:
        payload = {
            'total_api_keys': 4, 'active_api_keys': 2,
            'total_requests': 80, 'today_requests': 3,
            'total_tokens': 300, 'today_tokens': 20,
            'total_input_tokens': 140, 'today_input_tokens': 10,
            'total_output_tokens': 160, 'today_output_tokens': 10,
            'total_cache_creation_tokens': 50, 'today_cache_creation_tokens': 4,
            'total_cache_read_tokens': 60, 'today_cache_read_tokens': 5,
            'total_cost': 2.5, 'today_cost': 0.5,
            'total_actual_cost': 1.25, 'today_actual_cost': 0.25,
            'rpm': 0.5, 'tpm': 3.5, 'average_duration_ms': 120.25,
            'by_platform': [{'platform': 'openai', 'total_requests': 80, 'key': 'secret'}],
            'access_token': 'secret', 'arbitrary': {'password': 'secret'},
        }
        service, http = self.service(payload)
        result = self.invoke(service, 'dashboard_stats')
        self.assertEqual(result, {
            'total_api_keys': 4, 'active_api_keys': 2,
            'total_requests': 80, 'today_requests': 3,
            'total_tokens': 300, 'today_tokens': 20,
            'total_input_tokens': 140, 'today_input_tokens': 10,
            'total_output_tokens': 160, 'today_output_tokens': 10,
            'total_cache_creation_tokens': 50, 'today_cache_creation_tokens': 4,
            'total_cache_read_tokens': 60, 'today_cache_read_tokens': 5,
            'total_cost': 2.5, 'today_cost': 0.5,
            'total_actual_cost': 1.25, 'today_actual_cost': 0.25,
            'rpm': 0.5, 'tpm': 3.5, 'average_duration_ms': 120.25,
            'by_platform': [{'platform': 'openai', 'total_requests': 80}],
        })
        self.assertIn('key', http.request.return_value['by_platform'][0])
        self.assert_get(http, '/usage/dashboard/stats')

    def test_metrics_require_only_total_requests_and_never_invent_zeroes(self) -> None:
        for method in ('dashboard_stats', 'usage_stats'):
            service, _ = self.service({'total_requests': 0})
            with self.subTest(method=method):
                self.assertEqual(self.invoke(service, method), {'total_requests': 0})

    def test_metrics_reject_missing_negative_nonfinite_boolean_and_nested_values(self) -> None:
        for method in ('dashboard_stats', 'usage_stats'):
            for payload in (None, [], {}, {'total_requests': True}, {'total_requests': -1}):
                service, _ = self.service(payload)
                with self.subTest(method=method, payload=payload), self.assertRaises(ApiError):
                    self.invoke(service, method)
            for value in (-1, True, None, 'synthetic-secret', {}, [], float('nan'), float('inf')):
                for field in ('total_requests', 'today_actual_cost', 'rpm', 'average_duration_ms'):
                    service, _ = self.service({'total_requests': 1, field: value})
                    with self.subTest(method=method, field=field, value=value):
                        with self.assertRaises(ApiError) as caught:
                            self.invoke(service, method)
                        self.assertFalse(caught.exception.uncertain)
                        self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_stats_projects_endpoint_rows(self) -> None:
        service, http = self.service({
            'total_requests': 9,
            'endpoints': [{'endpoint': '/v1/responses', 'total_requests': 9, 'password': 'secret'}],
        })
        self.assertEqual(self.invoke(service, 'usage_stats'), {
            'total_requests': 9, 'endpoints': [{'endpoint': '/v1/responses', 'total_requests': 9}],
        })
        self.assert_get(http, '/usage/stats')

    def test_dedicated_balance_preserves_disabled_and_optional_group_data(self) -> None:
        service, http = self.service({
            'enabled': True, 'balance': 3.25, 'spend_groups': [7, 9],
            'week_end': '2026-11-30T00:00:00Z',
            'groups': [{
                'group_id': 7, 'group_name': 'Group A', 'per': 10,
                'amount': 20, 'spent': 4.25, 'next_at': '2026-11-30T00:00:00Z',
                'granted': True, 'access_token': 'secret', 'arbitrary': {'key': 'secret'},
            }], 'password': 'secret',
        })
        self.assertEqual(self.invoke(service, 'dedicated_balance'), {
            'enabled': True, 'balance': 3.25, 'spend_groups': [7, 9],
            'week_end': '2026-11-30T00:00:00Z',
            'groups': [{
                'group_id': 7, 'group_name': 'Group A', 'per': 10,
                'amount': 20, 'spent': 4.25, 'next_at': '2026-11-30T00:00:00Z', 'granted': True,
            }],
        })
        self.assert_get(http, '/user/dedicated-balance')
        service, _ = self.service({'enabled': False})
        self.assertEqual(self.invoke(service, 'dedicated_balance'), {'enabled': False})

    def test_welfare_preserves_rebate_and_tiers_without_defaults(self) -> None:
        service, http = self.service({'rebate': {
            'enabled': True, 'spent': 12.5, 'rebated': 2,
            'next_spend': 20, 'next_rebate': 3,
            'reset_at': '2026-12-01T00:00:00Z',
            'tiers': [{'spend': 20, 'rebate': 3, 'key': 'secret'}], 'password': 'secret',
        }, 'access_token': 'secret'})
        self.assertEqual(self.invoke(service, 'welfare'), {'rebate': {
            'enabled': True, 'spent': 12.5, 'rebated': 2,
            'next_spend': 20, 'next_rebate': 3,
            'reset_at': '2026-12-01T00:00:00Z', 'tiers': [{'spend': 20, 'rebate': 3}],
        }})
        self.assert_get(http, '/user/welfare')
        service, _ = self.service({'rebate': {'enabled': False}})
        self.assertEqual(self.invoke(service, 'welfare'), {'rebate': {'enabled': False}})

    def test_lottery_status_preserves_zero_daily_limit_and_nested_prizes(self) -> None:
        service, http = self.service({
            'enabled': True, 'available_tickets': 2, 'available_blind_boxes': 1,
            'consume_per_ticket': 1.5, 'consumed_toward_next': 0.25,
            'total_tickets': 5, 'used_tickets': 3, 'reset_at': '2026-11-28T00:00:00Z',
            'daily_limit': 0, 'draws_today': 1,
            'prizes': [{'kind': 'balance', 'amount': 0.25, 'name': 'Bonus', 'key': 'secret'}],
            'recent_draws': [{
                'id': 4, 'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 0.25,
                'created_at': '2026-11-27T00:00:00Z', 'payload': {'access_token': 'secret'},
            }],
        })
        self.assertEqual(self.invoke(service, 'lottery_status'), {
            'enabled': True, 'available_tickets': 2, 'available_blind_boxes': 1,
            'consume_per_ticket': 1.5, 'consumed_toward_next': 0.25,
            'total_tickets': 5, 'used_tickets': 3, 'reset_at': '2026-11-28T00:00:00Z',
            'daily_limit': 0, 'draws_today': 1,
            'prizes': [{'kind': 'balance', 'amount': 0.25, 'name': 'Bonus'}],
            'recent_draws': [{
                'id': 4, 'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 0.25,
                'created_at': '2026-11-27T00:00:00Z',
            }],
        })
        self.assert_get(http, '/lottery')

    def test_lottery_status_preserves_optional_remaining_today_zero(self) -> None:
        payload = {'enabled': True, 'available_tickets': 1, 'draws_today': 0,
                   'daily_limit': 0, 'remaining_today': 0}
        service, http = self.service(payload)
        self.assertEqual(self.invoke(service, 'lottery_status'), payload)
        self.assert_get(http, '/lottery')
        for value in (-1, True, 0.5, None, '0', float('nan'), float('inf')):
            service, _ = self.service({**payload, 'remaining_today': value})
            with self.subTest(value=value), self.assertRaises(ApiError):
                self.invoke(service, 'lottery_status')

    def test_blind_box_status_keeps_counts_and_wheel_chance(self) -> None:
        service, http = self.service({
            'enabled': True, 'available': 2, 'total': 3, 'used': 1,
            'wheel_chance': 0.15, 'reset_at': '2026-11-28T00:00:00Z',
            'prizes': [{'kind': 'balance', 'amount': 1}],
            'recent_opens': [{'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 1}],
        })
        self.assertEqual(self.invoke(service, 'blind_box_status'), {
            'enabled': True, 'available': 2, 'total': 3, 'used': 1,
            'wheel_chance': 0.15, 'reset_at': '2026-11-28T00:00:00Z',
            'prizes': [{'kind': 'balance', 'amount': 1}],
            'recent_opens': [{'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 1}],
        })
        self.assert_get(http, '/lottery/blind-box')

    def test_status_requires_boolean_enabled_and_action_counts_only_when_enabled(self) -> None:
        cases = (
            ('lottery_status', {'enabled': True, 'available_tickets': 0, 'draws_today': 0}),
            ('blind_box_status', {'enabled': True, 'available': 0}),
        )
        for method, minimum in cases:
            for payload in ({'enabled': False}, minimum):
                service, _ = self.service(payload)
                with self.subTest(method=method, payload=payload):
                    self.assertEqual(self.invoke(service, method), payload)
            for field in minimum:
                payload = dict(minimum)
                del payload[field]
                service, _ = self.service(payload)
                with self.subTest(method=method, missing=field), self.assertRaises(ApiError):
                    self.invoke(service, method)
        for method in ('lottery_status', 'blind_box_status', 'dedicated_balance'):
            for enabled in (None, 0, 1, 'true', [], {}):
                service, _ = self.service({'enabled': enabled})
                with self.subTest(method=method, enabled=enabled), self.assertRaises(ApiError):
                    self.invoke(service, method)

    def test_status_validates_optional_counts_even_when_disabled(self) -> None:
        cases = (
            ('lottery_status', ('available_tickets', 'available_blind_boxes', 'draws_today',
                                'total_tickets', 'used_tickets', 'daily_limit')),
            ('blind_box_status', ('available', 'total', 'used')),
        )
        for method, fields in cases:
            for field in fields:
                for value in (-1, True, 0.5, None, '2', float('nan'), float('inf')):
                    service, _ = self.service({'enabled': False, field: value})
                    with self.subTest(method=method, field=field, value=value), self.assertRaises(ApiError):
                        self.invoke(service, method)

    def test_known_nested_fields_are_validated_not_arbitrarily_copied(self) -> None:
        cases = (
            ('dedicated_balance', {'enabled': True, 'balance': True}),
            ('dedicated_balance', {'enabled': False, 'spend_groups': [True]}),
            ('dedicated_balance', {'enabled': False, 'groups': [{'group_id': 0}]}),
            ('dedicated_balance', {'enabled': False, 'groups': [{'granted': 1}]}),
            ('dedicated_balance', {'enabled': False, 'week_end': {}}),
            ('welfare', {}), ('welfare', {'rebate': {'enabled': 1}}),
            ('welfare', {'rebate': {'enabled': False, 'next_spend': -1}}),
            ('welfare', {'rebate': {'enabled': False, 'tiers': [{'rebate': 'secret'}]}}),
            ('lottery_status', {'enabled': False, 'consume_per_ticket': float('inf')}),
            ('blind_box_status', {'enabled': False, 'wheel_chance': True}),
            ('lottery_status', {'enabled': False, 'prizes': [{'amount': -1}]}),
            ('blind_box_status', {'enabled': False, 'recent_opens': [{'prize_index': True}]}),
            ('dashboard_stats', {'total_requests': 1, 'by_platform': [{'platform': {}}]}),
            ('usage_stats', {'total_requests': 1, 'endpoints': [{'total_cost': -1}]}),
        )
        for method, payload in cases:
            service, _ = self.service(payload)
            with self.subTest(method=method, payload=payload), self.assertRaises(ApiError):
                self.invoke(service, method)

    def test_collection_fields_require_lists_of_objects(self) -> None:
        cases = (
            ('dashboard_stats', {'total_requests': 0}, 'by_platform'),
            ('usage_stats', {'total_requests': 0}, 'endpoints'),
            ('dedicated_balance', {'enabled': False}, 'groups'),
            ('lottery_status', {'enabled': False}, 'prizes'),
            ('lottery_status', {'enabled': False}, 'recent_draws'),
            ('blind_box_status', {'enabled': False}, 'prizes'),
            ('blind_box_status', {'enabled': False}, 'recent_opens'),
        )
        for method, base, field in cases:
            for value in (None, {}, 'secret', [None], ['secret']):
                service, _ = self.service({**base, field: value})
                with self.subTest(method=method, field=field, value=value), self.assertRaises(ApiError):
                    self.invoke(service, method)

    def test_mutations_send_no_body_and_project_the_success_result(self) -> None:
        cases = (
            ('draw_lottery', '/lottery/draw', {
                'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 0.5,
                'available_tickets': 1, 'available_blind_boxes': 2,
                'draws_today': 3, 'remaining_today': 0,
            }),
            ('open_blind_box', '/lottery/blind-box/open', {
                'available': 0, 'prize_index': 0, 'prize_kind': 'ticket', 'prize_amount': 1,
            }),
        )
        for method, path, expected in cases:
            service, http = self.service({**expected, 'access_token': 'secret', 'arbitrary': {}})
            with self.subTest(method=method):
                self.assertEqual(self.invoke(service, method), expected)
                self.assertEqual(http.request.call_count, 1)
                self.assertEqual(http.request.call_args.args, ('POST', Service.MANAGEMENT + path))
                self.assertEqual(http.request.call_args.kwargs, {'token': 'synthetic-token'})

    def test_malformed_successful_mutation_is_uncertain_without_repeating_post(self) -> None:
        cases = (
            ('draw_lottery', {'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 1,
                              'available_tickets': 0, 'draws_today': 1}),
            ('open_blind_box', {'available': 0, 'prize_index': 0,
                               'prize_kind': 'balance', 'prize_amount': 1}),
        )
        for method, valid in cases:
            invalid = [None, [], {}]
            for field in valid:
                missing = dict(valid)
                del missing[field]
                invalid.append(missing)
            for field in valid:
                for value in (True, -1, float('nan'), 'synthetic-secret', {}, None):
                    if field != 'prize_kind' or not isinstance(value, str):
                        invalid.append({**valid, field: value})
            invalid.extend([{**valid, 'prize_kind': ''}, {**valid, 'prize_index': 0.5}])
            for payload in invalid:
                service, http = self.service(payload)
                with self.subTest(method=method, payload=payload):
                    with self.assertRaises(ApiError) as caught:
                        self.invoke(service, method)
                    self.assertTrue(caught.exception.uncertain)
                    self.assertNotIn('synthetic-secret', str(caught.exception))
                    self.assertEqual(http.request.call_count, 1)

    def test_mutations_preserve_transport_error_metadata_without_service_retries(self) -> None:
        for method in ('draw_lottery', 'open_blind_box'):
            service, http = self.service(None)
            failure = ApiError('Лимит.', status=429, code='LIMIT', retry_after='90')
            http.request.side_effect = failure
            with self.subTest(method=method):
                with self.assertRaises(ApiError) as caught:
                    self.invoke(service, method)
                self.assertIs(caught.exception, failure)
                self.assertEqual(http.request.call_count, 1)

    def test_usage_projects_all_known_fields_and_nested_identity(self) -> None:
        row = {
            'id': 12, 'created_at': '2026-11-27T10:00:00Z',
            'api_key': {'id': 9, 'name': 'Main', 'key': 'secret', 'nested': {'password': 'secret'}},
            'group': {'id': 7, 'name': 'Group A', 'password': 'secret'},
            'model': 'model-a', 'reasoning_effort': 'high', 'inbound_endpoint': '/v1/responses',
            'ip_address': '192.0.2.1', 'request_type': 'stream', 'stream': True,
            'openai_ws_mode': False, 'native_compaction_v2': False, 'billing_mode': 'tokens',
            'input_tokens': 30, 'output_tokens': 20, 'cache_read_tokens': 10,
            'cache_creation_tokens': 5, 'rate_multiplier': 0.5,
            'actual_cost': 0.125, 'total_cost': 0.25, 'first_token_ms': 20.5,
            'duration_ms': 200, 'user_agent': 'synthetic-agent',
            'access_token': 'secret', 'password': 'secret', 'key': 'secret', 'unknown': {},
        }
        service, http = self.service({'items': [row], 'total': 1, 'password': 'secret'})
        result = self.invoke(service, 'usage')
        self.assertEqual(result, {'items': [{
            'id': 12, 'created_at': '2026-11-27T10:00:00Z',
            'api_key': {'id': 9, 'name': 'Main'}, 'group': {'id': 7, 'name': 'Group A'},
            'model': 'model-a', 'reasoning_effort': 'high', 'inbound_endpoint': '/v1/responses',
            'ip_address': '192.0.2.1', 'request_type': 'stream', 'stream': True,
            'openai_ws_mode': False, 'native_compaction_v2': False, 'billing_mode': 'tokens',
            'input_tokens': 30, 'output_tokens': 20, 'cache_read_tokens': 10,
            'cache_creation_tokens': 5, 'rate_multiplier': 0.5,
            'actual_cost': 0.125, 'total_cost': 0.25, 'first_token_ms': 20.5,
            'duration_ms': 200, 'user_agent': 'synthetic-agent',
        }], 'total': 1})
        self.assert_get(http, '/usage')

    def test_usage_minimum_allows_partial_page_and_nullable_ui_fields(self) -> None:
        for payload in (
            {'items': [], 'total': 0},
            {'items': [{'id': 3}], 'total': 10},
            {'items': [{'id': 3, 'group': None, 'api_key': None, 'first_token_ms': None,
                        'duration_ms': None, 'reasoning_effort': None}], 'total': 1},
        ):
            service, _ = self.service(payload)
            with self.subTest(payload=payload):
                self.assertEqual(self.invoke(service, 'usage'), payload)

    def test_usage_rejects_broken_pagination_and_malformed_known_row_fields(self) -> None:
        invalid = [None, [], {}, {'items': [], 'total': True}, {'items': [], 'total': -1},
                   {'items': {}, 'total': 0}, {'items': [None], 'total': 1},
                   {'items': [{'id': 3}], 'total': 0}, {'items': [{}], 'total': 1}]
        for field, value in (
            ('id', True), ('id', 0), ('model', {}), ('api_key', {'id': 0}),
            ('group', []), ('created_at', []), ('input_tokens', True), ('output_tokens', -1),
            ('actual_cost', float('nan')), ('total_cost', float('inf')),
            ('rate_multiplier', -1), ('stream', 'false'), ('openai_ws_mode', 0),
            ('native_compaction_v2', 1), ('duration_ms', -1), ('user_agent', {}),
        ):
            invalid.append({'items': [{'id': 3, field: value}], 'total': 1})
        for payload in invalid:
            service, _ = self.service(payload)
            with self.subTest(payload=payload), self.assertRaises(ApiError):
                self.invoke(service, 'usage')

    def test_trend_models_and_snapshot_project_nested_rows(self) -> None:
        cases = (
            ('usage_trend', '/usage/dashboard/trend', {
                'trend': [{'date': '2026-11-27', 'requests': 2, 'actual_cost': 0.25, 'key': 'secret'}],
            }, {'trend': [{'date': '2026-11-27', 'requests': 2, 'actual_cost': 0.25}]}),
            ('usage_models', '/usage/dashboard/models', {
                'models': [{'model': 'model-a', 'requests': 2, 'total_tokens': 50, 'key': 'secret'}],
            }, {'models': [{'model': 'model-a', 'requests': 2, 'total_tokens': 50}]}),
            ('usage_snapshot', '/usage/dashboard/snapshot-v2', {
                'trend': [{'date': '2026-11-27', 'total_requests': 2}],
                'groups': [{'group_id': 7, 'group_name': 'Group A', 'actual_cost': 0.25,
                            'arbitrary': {'password': 'secret'}}], 'key': 'secret',
            }, {'trend': [{'date': '2026-11-27', 'total_requests': 2}],
                'groups': [{'group_id': 7, 'group_name': 'Group A', 'actual_cost': 0.25}]}),
        )
        for method, path, payload, expected in cases:
            service, http = self.service(payload)
            with self.subTest(method=method):
                self.assertEqual(self.invoke(service, method), expected)
                self.assert_get(http, path)

    def test_report_collections_accept_empty_and_reject_broken_containers(self) -> None:
        for method, field in (('usage_trend', 'trend'), ('usage_models', 'models')):
            service, _ = self.service({field: []})
            with self.subTest(method=method):
                self.assertEqual(self.invoke(service, method), {field: []})
            for payload in ({}, {field: None}, {field: {}}, {field: [None]},
                            {field: [{'total_cost': -1}]}, {field: [{'requests': True}]}):
                service, _ = self.service(payload)
                with self.subTest(method=method, payload=payload), self.assertRaises(ApiError):
                    self.invoke(service, method)
        service, _ = self.service({'trend': [], 'groups': []})
        self.assertEqual(self.invoke(service, 'usage_snapshot'), {'trend': [], 'groups': []})
        for payload in ({}, {'trend': [], 'groups': [None]}):
            service, _ = self.service(payload)
            with self.subTest(payload=payload), self.assertRaises(ApiError):
                self.invoke(service, 'usage_snapshot')

    def test_snapshot_does_not_require_sections_disabled_or_not_requested(self) -> None:
        cases = (
            ({'groups': []}, {'include_trend': False, 'include_group_stats': True}),
            ({'trend': []}, {'include_trend': True, 'include_group_stats': False}),
            ({'trend': []}, {}),
            ({'groups': []}, {}),
            ({}, {'include_trend': False, 'include_group_stats': False,
                  'include_model_stats': False}),
        )
        for payload, params in cases:
            service, _ = self.service(payload)
            with self.subTest(payload=payload, params=params):
                self.assertEqual(self.invoke(service, 'usage_snapshot', **params), payload)
        for params in ({'include_trend': True}, {'include_group_stats': True}):
            service, _ = self.service({})
            with self.subTest(params=params), self.assertRaises(ApiError):
                self.invoke(service, 'usage_snapshot', **params)

    def test_snapshot_can_project_explicitly_requested_models(self) -> None:
        service, _ = self.service({'models': [{
            'model': 'model-a', 'total_requests': 1, 'total_actual_cost': 0.25, 'key': 'secret',
        }]})
        self.assertEqual(self.invoke(service, 'usage_snapshot', include_trend=False,
                                     include_group_stats=False, include_model_stats=True), {
            'models': [{'model': 'model-a', 'total_requests': 1, 'total_actual_cost': 0.25}],
        })
        service, _ = self.service({'trend': []})
        with self.assertRaises(ApiError):
            self.invoke(service, 'usage_snapshot', include_model_stats=True)

    def test_none_page_size_is_omitted_before_response_page_validation(self) -> None:
        service, http = self.service({'items': [{'id': 3}], 'total': 1})
        self.assertEqual(self.invoke(service, 'usage', page=None, page_size=None), {
            'items': [{'id': 3}], 'total': 1,
        })
        self.assert_get(http, '/usage')

    def test_usage_filter_query_is_whitelisted_and_bool_values_are_lowercase(self) -> None:
        service, http = self.service({'items': [], 'total': 0})
        self.invoke(service, 'usage', page=2, page_size=100, start_date='2026-11-01',
                    end_date='2026-11-27', api_key_id=9, model='model a/b', group_id=7,
                    request_type='stream', stream=False, native_compaction_v2=True,
                    billing_type='balance', billing_mode='tokens', sort_by='actual_cost',
                    sort_order='desc', timezone='Asia/Shanghai')
        self.assert_get(http, '/usage', {
            'page': ['2'], 'page_size': ['100'], 'start_date': ['2026-11-01'],
            'end_date': ['2026-11-27'], 'api_key_id': ['9'], 'model': ['model a/b'],
            'group_id': ['7'], 'request_type': ['stream'], 'stream': ['false'],
            'native_compaction_v2': ['true'], 'billing_type': ['balance'],
            'billing_mode': ['tokens'], 'sort_by': ['actual_cost'], 'sort_order': ['desc'],
            'timezone': ['Asia/Shanghai'],
        })

    def test_queries_omit_none_and_preserve_explicit_false_without_injecting_snapshot_flags(self) -> None:
        cases = (
            ('usage_stats', '/usage/stats', {'total_requests': 0},
             {'stream': False, 'start_date': None}, {'timezone': ['UTC'], 'stream': ['false']}),
            ('usage_trend', '/usage/dashboard/trend', {'trend': []},
             {'granularity': 'day', 'period': '30d'},
             {'timezone': ['UTC'], 'granularity': ['day'], 'period': ['30d']}),
            ('usage_models', '/usage/dashboard/models', {'models': []},
             {'model_source': 'requested', 'api_key_id': 9},
             {'timezone': ['UTC'], 'model_source': ['requested'], 'api_key_id': ['9']}),
            ('usage_snapshot', '/usage/dashboard/snapshot-v2', {'trend': [], 'groups': []},
             {'include_trend': True, 'include_model_stats': False, 'include_group_stats': True,
              'timezone': None},
             {'timezone': ['UTC'], 'include_trend': ['true'], 'include_model_stats': ['false'],
              'include_group_stats': ['true']}),
        )
        for method, path, payload, params, expected in cases:
            service, http = self.service(payload)
            with self.subTest(method=method):
                self.invoke(service, method, **params)
                self.assert_get(http, path, expected)
        service, http = self.service({'trend': [], 'groups': []})
        self.invoke(service, 'usage_snapshot')
        self.assert_get(http, '/usage/dashboard/snapshot-v2')

    def test_query_rejects_unknown_or_irrelevant_parameters_before_http(self) -> None:
        for method, params in (
            ('usage', {'access_token': 'secret'}), ('usage', {'password': 'secret'}),
            ('usage', {'unknown': None}), ('usage', {'include_trend': True}),
            ('usage_stats', {'page': 1}), ('usage_trend', {'page_size': 10}),
            ('usage_models', {'sort_order': 'asc'}), ('usage_snapshot', {'page': 1}),
        ):
            service, http = self.service(None)
            with self.subTest(method=method, params=params), self.assertRaises(ApiError):
                self.invoke(service, method, **params)
            http.request.assert_not_called()

    def test_query_validates_positive_bounded_pagination_and_ids_before_http(self) -> None:
        for field in ('page', 'page_size', 'api_key_id', 'group_id'):
            values = (0, -1, True, 1.5, '2', [], {})
            if field == 'page':
                values += (1_000_001,)
            if field == 'page_size':
                values += (101,)
            for value in values:
                service, http = self.service(None)
                with self.subTest(field=field, value=value), self.assertRaises(ApiError):
                    self.invoke(service, 'usage', **{field: value})
                http.request.assert_not_called()
        service, http = self.service({'items': [], 'total': 0})
        self.invoke(service, 'usage', page=1_000_000, page_size=1)
        self.assert_get(http, '/usage', {'timezone': ['UTC'], 'page': ['1000000'], 'page_size': ['1']})

    def test_query_dates_are_strict_iso_calendar_dates_in_order(self) -> None:
        for params in (
            {'start_date': '2026-2-01'}, {'start_date': '2026-02-30'},
            {'start_date': '20261127'}, {'end_date': '2026-W48-5'},
            {'start_date': '2026-11-27T00:00:00Z'}, {'start_date': 20261127},
            {'start_date': '2026-11-28', 'end_date': '2026-11-27'},
        ):
            service, http = self.service(None)
            with self.subTest(params=params), self.assertRaises(ApiError):
                self.invoke(service, 'usage', **params)
            http.request.assert_not_called()
        service, http = self.service({'items': [], 'total': 0})
        self.invoke(service, 'usage', start_date='2024-02-29', end_date='2024-02-29')
        self.assert_get(http, '/usage', {'timezone': ['UTC'],
                                       'start_date': ['2024-02-29'], 'end_date': ['2024-02-29']})

    def test_query_booleans_and_strings_are_not_coerced_from_arbitrary_objects(self) -> None:
        cases = [(field, value) for field in ('stream', 'native_compaction_v2')
                 for value in ('false', 0, 1, {}, [])]
        cases += [(field, value) for field in ('timezone', 'model', 'billing_type', 'sort_by')
                  for value in (True, {}, [], '', 'bad\r\nvalue')]
        for field, value in cases:
            service, http = self.service(None)
            with self.subTest(field=field, value=value), self.assertRaises(ApiError):
                self.invoke(service, 'usage', **{field: value})
            http.request.assert_not_called()
        for value in ('false', 0, [], {}):
            service, http = self.service(None)
            with self.subTest(flag=value), self.assertRaises(ApiError):
                self.invoke(service, 'usage_snapshot', include_trend=value)
            http.request.assert_not_called()

    def test_key_usage_posts_integer_ids_and_keeps_total_actual_cost_name(self) -> None:
        service, http = self.service({'stats': {
            '9': {'today_actual_cost': 0.25, 'total_actual_cost': 3.5, 'key': 'secret'},
            '11': {'today_actual_cost': 0},
        }, 'password': 'secret'})
        self.assertEqual(self.invoke(service, 'key_usage', api_key_ids=[9, 11]), {'stats': {
            '9': {'today_actual_cost': 0.25, 'total_actual_cost': 3.5},
            '11': {'today_actual_cost': 0},
        }})
        self.assertEqual(http.request.call_count, 1)
        self.assertEqual(http.request.call_args.args, (
            'POST', Service.MANAGEMENT + '/usage/dashboard/api-keys-usage',
        ))
        self.assertEqual(http.request.call_args.kwargs, {
            'token': 'synthetic-token', 'body': {'api_key_ids': [9, 11]},
        })

    def test_key_usage_rejects_bad_ids_before_http_and_accepts_empty_selection(self) -> None:
        for ids in (None, {}, '9', (9,), [True], [0], [-1], ['9'], [1.5]):
            service, http = self.service(None)
            with self.subTest(ids=ids), self.assertRaises(ApiError):
                self.invoke(service, 'key_usage', api_key_ids=ids)
            http.request.assert_not_called()
        service, _ = self.service({'stats': {}})
        self.assertEqual(self.invoke(service, 'key_usage', api_key_ids=[]), {'stats': {}})

    def test_key_usage_validates_costs_and_identity_keys_without_synthesizing_data(self) -> None:
        for payload in (None, {}, {'stats': []}, {'stats': {'0': {}}},
                        {'stats': {'09': {}}}, {'stats': {'access_token': 'secret'}},
                        {'stats': {'9': []}}, {'stats': {'9': {'today_actual_cost': True}}},
                        {'stats': {'9': {'total_actual_cost': float('inf')}}},
                        {'stats': {'9': {'total_actual_cost': -1}}}):
            service, http = self.service(payload)
            with self.subTest(payload=payload), self.assertRaises(ApiError):
                self.invoke(service, 'key_usage', api_key_ids=[9])
            self.assertEqual(http.request.call_count, 1)
        service, _ = self.service({'stats': {'9': {}}})
        self.assertEqual(self.invoke(service, 'key_usage', api_key_ids=[9]), {'stats': {'9': {}}})

    def test_key_metadata_keeps_only_known_fields_and_nullable_values(self) -> None:
        row = {
            'id': 9, 'name': 'Main', 'group_id': 7, 'key': 'sk-' + 'x' * 40, 'status': 'active',
            'created_at': '2026-11-27T10:00:00Z', 'expires_at': None,
            'group': {'name': 'Group A', 'id': 7, 'rate_multiplier': 0.5, 'key': 'secret'},
            'quota': 100, 'quota_used': 2.5, 'last_used_at': None,
            'password': 'secret', 'arbitrary': {'access_token': 'secret'},
        }
        service, _ = self.service({'items': [row], 'total': 1, 'pages': 1})
        self.assertEqual(service.keys('synthetic-token'), [{
            'id': 9, 'name': 'Main', 'group_id': 7, 'key': 'sk-' + 'x' * 40, 'status': 'active',
            'created_at': '2026-11-27T10:00:00Z', 'expires_at': None,
            'group': {'name': 'Group A', 'id': 7, 'rate_multiplier': 0.5},
            'quota': 100, 'quota_used': 2.5, 'last_used_at': None,
        }])

    def test_key_metadata_invalid_known_values_fail_closed(self) -> None:
        base = {'id': 9, 'name': 'Main', 'group_id': 7, 'key': 'masked', 'status': 'active'}
        for field, value in (
            ('quota', True), ('quota_used', -1), ('quota', float('nan')),
            ('expires_at', {}), ('created_at', 5), ('last_used_at', []),
            ('group', []), ('group', {'id': True}), ('group', {'rate_multiplier': float('inf')}),
        ):
            service, _ = self.service({'items': [{**base, field: value}], 'total': 1, 'pages': 1})
            with self.subTest(field=field, value=value), self.assertRaises(ApiError):
                service.keys('synthetic-token')

    def test_key_metadata_remains_optional_for_existing_contracts(self) -> None:
        base = {'id': 9, 'name': 'Main', 'group_id': None, 'key': 'masked', 'status': 'active'}
        service, _ = self.service({'items': [base], 'total': 1, 'pages': 1})
        self.assertEqual(service.keys('synthetic-token'), [base])
        service, _ = self.service({'items': [{**base, 'group': None, 'quota': None}],
                                   'total': 1, 'pages': 1})
        self.assertEqual(service.keys('synthetic-token'), [{**base, 'group': None, 'quota': None}])

    def test_real_json_http_does_not_retry_reporting_posts_or_send_draw_body(self) -> None:
        for method, path in (('draw_lottery', '/lottery/draw'),
                             ('open_blind_box', '/lottery/blind-box/open'),
                             ('key_usage', '/usage/dashboard/api-keys-usage')):
            opener = Mock()
            opener.open.side_effect = TimeoutError('synthetic-secret')
            service = Service(http=JsonHttp(opener=opener, max_retries=5))
            params = {'api_key_ids': [9]} if method == 'key_usage' else {}
            with self.subTest(method=method):
                with self.assertRaises(ApiError) as caught:
                    self.invoke(service, method, **params)
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(opener.open.call_count, 1)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, Service.MANAGEMENT + path)
                self.assertEqual(request.get_header('Authorization'), 'Bearer synthetic-token')
                if method == 'key_usage':
                    self.assertEqual(json.loads(request.data), {'api_key_ids': [9]})
                else:
                    self.assertIsNone(request.data)
                self.assertNotIn('synthetic-secret', str(caught.exception))

    def test_malformed_json_success_on_real_draw_transport_is_uncertain(self) -> None:
        for payload in (b'{broken', b'{"code":0,"data":null}', b'{"code":0,"data":{}}'):
            opener = Mock()
            stream = io.BytesIO(payload)
            stream.status = 200
            opener.open.return_value = stream
            service = Service(http=JsonHttp(opener=opener, max_retries=5))
            with self.subTest(payload=payload):
                with self.assertRaises(ApiError) as caught:
                    self.invoke(service, 'draw_lottery')
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(opener.open.call_count, 1)


if __name__ == '__main__':
    unittest.main()
