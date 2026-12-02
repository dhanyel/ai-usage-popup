#!/usr/bin/env python3
"""Tests for the Grok card (SuperGrok weekly limit read from the CLI chat proxy).

Run: python3 -m unittest
"""
import copy
import datetime
import importlib.machinery
import importlib.util
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_loader = importlib.machinery.SourceFileLoader(
    'aiusage', str(Path(__file__).parent / 'ai-usage-popup'))
_spec = importlib.util.spec_from_loader('aiusage', _loader)
mod = importlib.util.module_from_spec(_spec)
_loader.exec_module(mod)

# Real account response captured on 2026-12-02 (GET /v1/billing?format=credits).
REAL_RESPONSE = {"config": {
    "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY",
                      "start": "2026-12-02T00:52:27.119+00:00",
                      "end": "2026-12-09T00:52:27.119+00:00"},
    "creditUsagePercent": 5.0,
    "productUsage": [{"product": "Api", "usagePercent": 3.0},
                     {"product": "GrokBot", "usagePercent": 2.0}],
    "isUnifiedBillingUser": True, "prepaidBalance": {"val": 0},
    "topUpMethod": "TOP_UP_METHOD_SAVED_PAYMENT_METHOD",
    "additionalUsageLimit": {"state": "STATE_NONE", "spent": {"val": 0},
                             "resetsAt": "2027-01-01T00:00:00+00:00"},
    "billingPeriodStart": "2026-12-02T00:52:27.119+00:00",
    "billingPeriodEnd": "2026-12-09T00:52:27.119+00:00"}}

NOW = datetime.datetime(2026, 12, 2, 14, 0, tzinfo=datetime.timezone.utc)


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def auth_file(tmp, expires_at='2026-12-02T19:34:30.962+00:00', key='tok'):
    path = Path(tmp) / 'auth.json'
    path.write_text(json.dumps({'https://auth.x.ai::client': {
        'key': key, 'refresh_token': 'never-used', 'expires_at': expires_at}}))
    return path


class GrokInfoTests(unittest.TestCase):
    def test_real_response_becomes_weekly_meter(self):
        with mock.patch.object(mod.time, 'time', return_value=NOW.timestamp()):
            info = mod.grok_info(copy.deepcopy(REAL_RESPONSE))
        self.assertEqual(len(info['meters']), 1)
        meter = info['meters'][0]
        self.assertEqual(meter['name'], 'Weekly')
        self.assertEqual(meter['pct'], 5.0)
        self.assertEqual(meter['reset'], '6d 10h')
        self.assertEqual(info['extras'], ['Api 3% · GrokBot 2%'])

    def test_missing_percent_is_an_error_not_zero(self):
        bad = copy.deepcopy(REAL_RESPONSE)
        del bad['config']['creditUsagePercent']
        with self.assertRaises(ValueError):
            mod.grok_info(bad)

    def test_plain_billing_shape_is_rejected(self):
        # what `/v1/billing` WITHOUT `?format=credits` answers: no weekly percent at all
        with self.assertRaises(ValueError):
            mod.grok_info({"config": {"monthlyLimit": {"val": 0}, "used": {"val": 0}}})

    def test_unknown_period_keeps_raw_name(self):
        odd = copy.deepcopy(REAL_RESPONSE)
        odd['config']['currentPeriod']['type'] = 'USAGE_PERIOD_TYPE_FORTNIGHT'
        self.assertEqual(mod.grok_info(odd)['meters'][0]['name'], 'USAGE_PERIOD_TYPE_FORTNIGHT')

    def test_bad_reset_date_degrades_to_dash(self):
        odd = copy.deepcopy(REAL_RESPONSE)
        odd['config']['currentPeriod']['end'] = 'soon'
        self.assertEqual(mod.grok_info(odd)['meters'][0]['reset'], '—')


class GrokTokenTests(unittest.TestCase):
    def test_valid_token(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mod, 'GROK_AUTH', auth_file(tmp)):
            self.assertEqual(mod.grok_token(NOW), ('tok', False))

    def test_expired_token(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mod, 'GROK_AUTH', auth_file(tmp, '2026-12-02T13:59:30+00:00')):
            self.assertEqual(mod.grok_token(NOW), ('tok', True))

    def test_real_cli_format_with_nanoseconds_and_z(self):
        # exactly what the CLI writes: 9 fractional digits and a `Z` — must NOT read as expired,
        # or every refresh cycle would spawn the grok agent for nothing
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mod, 'GROK_AUTH', auth_file(tmp, '2026-12-02T19:34:30.962312199Z')):
            self.assertEqual(mod.grok_token(NOW), ('tok', False))

    def test_unparseable_expiry_counts_as_expired(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mod, 'GROK_AUTH', auth_file(tmp, 'tomorrow')):
            self.assertEqual(mod.grok_token(NOW), ('tok', True))

    def test_no_file_means_not_logged_in(self):
        with mock.patch.object(mod, 'GROK_AUTH', Path('/nonexistent/auth.json')):
            self.assertEqual(mod.grok_token(NOW), ('', False))


class RunGrokTests(unittest.TestCase):
    def run_with(self, tmp, urlopen, expires_at='2099-01-01T00:00:00+00:00', refresh=None):
        with mock.patch.object(mod, 'GROK_AUTH', auth_file(tmp, expires_at)), \
                mock.patch.object(mod.urllib.request, 'urlopen', urlopen), \
                mock.patch.object(mod, 'grok_refresh', refresh or mock.Mock()) as ref:
            return mod.run_grok(), ref

    def test_success_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            resp = FakeResponse(json.dumps(REAL_RESPONSE).encode())
            urlopen = mock.Mock(return_value=resp)
            result, ref = self.run_with(tmp, urlopen)
        self.assertEqual(result['text'], '5%')
        self.assertEqual(result['class'], mod.klass_of(5.0))
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, mod.GROK_URL)
        self.assertEqual(req.get_header('Authorization'), 'Bearer tok')
        ref.assert_not_called()

    def test_http_401_is_unavailable(self):
        def boom(*a, **k):
            raise urllib.error.HTTPError(mod.GROK_URL, 401, 'no', {}, io.BytesIO(b''))
        with tempfile.TemporaryDirectory() as tmp:
            result, _ = self.run_with(tmp, boom)
        self.assertTrue(mod.is_bad(result))
        self.assertEqual(mod.offline_reason('grok', result), ('HTTP 401', 'grok login'))

    def test_expired_token_asks_grok_to_refresh_then_reads_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = auth_file(tmp, '2000-01-01T00:00:00+00:00', key='old')

            def refresh():   # what the CLI does: rewrite auth.json with a fresh token
                auth_file(tmp, '2099-01-01T00:00:00+00:00', key='new')
                return True
            urlopen = mock.Mock(return_value=FakeResponse(json.dumps(REAL_RESPONSE).encode()))
            with mock.patch.object(mod, 'GROK_AUTH', path), \
                    mock.patch.object(mod.urllib.request, 'urlopen', urlopen), \
                    mock.patch.object(mod, 'grok_refresh', side_effect=refresh) as ref:
                result = mod.run_grok()
        ref.assert_called_once()
        self.assertEqual(urlopen.call_args.args[0].get_header('Authorization'), 'Bearer new')
        self.assertEqual(result['text'], '5%')

    def test_refresh_that_fails_never_sends_the_dead_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            urlopen = mock.Mock()
            result, ref = self.run_with(tmp, urlopen, expires_at='2000-01-01T00:00:00+00:00',
                                        refresh=mock.Mock(return_value=False))
        ref.assert_called_once()
        urlopen.assert_not_called()
        self.assertTrue(mod.is_bad(result))

    def test_toolbar_block_shows_the_single_weekly_meter_once(self):
        info = mod.grok_info(copy.deepcopy(REAL_RESPONSE))
        window, weekly = mod.pick_strip_meters(info)
        self.assertEqual(window['name'], 'Weekly')
        self.assertIsNone(weekly)

    def test_grok_is_in_the_card_list(self):
        self.assertIn(('grok', 'Grok'), mod.VENDORS)

    def test_unexpected_exception_does_not_escape(self):
        with mock.patch.object(mod, 'run_grok', side_effect=RuntimeError('x')):
            self.assertTrue(mod.is_bad(mod.run_vendor('grok')))


if __name__ == '__main__':
    unittest.main()
