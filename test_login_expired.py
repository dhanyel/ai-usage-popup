#!/usr/bin/env python3
"""Tests for the "login expired" warning on Claude cards.

Run: python3 -m unittest

When ai-usagebar can no longer refresh an account's OAuth login, it keeps serving the last cached
numbers, appends " ⏸" to `text` and adds the error to the tooltip. The card used to show those old
numbers as if they were current, with every reset reading "now" (the cached reset times had
passed). Seen on 15/12/2026 with a second Claude account whose refresh token had expired.

fixtures/anthropic-account.json is a real `ai-usagebar --vendor anthropic --account work --json`
output from a healthy account; the expired variants below add the two markers ai-usagebar writes
when the data is stale: " ⏸" in `text` and an error line in the tooltip, in the wording of the
installed build ("Refresh token expired") and of upstream (`AUTH_FAILURE_MESSAGE`).
"""
import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
_loader = importlib.machinery.SourceFileLoader('aiusage_login', str(HERE / 'ai-usage-popup'))
_spec = importlib.util.spec_from_loader('aiusage_login', _loader)
mod = importlib.util.module_from_spec(_spec)
_loader.exec_module(mod)

HEALTHY = json.loads((HERE / 'fixtures' / 'anthropic-account.json').read_text())
FRAME = "<span foreground='#61afef'>│</span>"


def stale(error_line):
    """The healthy output turned into what ai-usagebar prints when it serves the cache."""
    lines = HEALTHY['tooltip'].splitlines()
    error = f"{FRAME} <span foreground='#e5c07b'>  {error_line}</span> {FRAME}"
    return {'text': HEALTHY['text'].replace('</span>', ' ⏸</span>'),
            'tooltip': '\n'.join(lines[:-2] + [error] + lines[-2:]),
            'class': HEALTHY['class']}


def run(payload, spec='anthropic@work', config=None):
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / 'config.toml'
        cfg.write_text(config if config is not None else
                       '[[anthropic.accounts]]\nlabel = "work"\n'
                       f'credentials_path = "{Path.home()}/.claude-gmail/.credentials.json"\n')
        with mock.patch.object(mod, 'USAGEBAR_CONFIG', cfg), \
                mock.patch.object(mod.subprocess, 'check_output', return_value=json.dumps(payload)):
            return mod.run_vendor(spec)


class TestLoginExpired(unittest.TestCase):
    def test_refresh_token_expired_becomes_a_login_warning(self):
        data = run(stale('Refresh token expired'))
        self.assertTrue(mod.is_bad(data))
        reason, fix = mod.offline_reason('anthropic@work', data)
        self.assertIn('login expired', reason)
        self.assertEqual(fix, 'CLAUDE_CONFIG_DIR=~/.claude-gmail claude → /login')

    def test_upstream_auth_failure_message_is_recognized_too(self):
        data = run(stale('authentication rejected — credentials may be missing, expired, or invalid'))
        self.assertTrue(mod.is_bad(data))
        self.assertIn('login expired', mod.offline_reason('anthropic@work', data)[0])

    def test_default_account_gets_the_plain_login_command(self):
        data = run(stale('Refresh token expired'), spec='anthropic')
        self.assertEqual(mod.offline_reason('anthropic', data)[1], 'claude → /login')

    def test_account_missing_from_the_config_still_names_the_label(self):
        data = run(stale('Refresh token expired'), config='')
        self.assertEqual(mod.offline_reason('anthropic@work', data)[1], 'claude → /login (account work)')

    def test_stale_without_an_auth_error_keeps_the_numbers(self):
        # a network hiccup also serves the cache with ⏸, but logging in again would not fix it
        data = run(stale('HTTP 503'))
        self.assertFalse(mod.is_bad(data))

    def test_auth_words_without_the_pause_mark_keep_the_numbers(self):
        # fresh data: ai-usagebar only appends ⏸ when it falls back to the cache
        payload = dict(stale('Refresh token expired'), text=HEALTHY['text'])
        self.assertFalse(mod.is_bad(run(payload)))

    def test_healthy_account_keeps_the_numbers(self):
        self.assertFalse(mod.is_bad(run(HEALTHY)))


if __name__ == '__main__':
    unittest.main()
