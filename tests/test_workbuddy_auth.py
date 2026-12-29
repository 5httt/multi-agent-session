"""Isolated desktop ACP peer, no real accounts, browser or model traffic."""
import json
import sqlite3
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from backend import room_app
from backend.agents import installations, local_agents, workbuddy_auth
from tests.test_framework import FrameworkFixture


PEER = r'''
import json, sys
from pathlib import Path

folder = Path(__file__).parent
mode = (folder / 'mode').read_text()
restored = False
for line in sys.stdin:
    req = json.loads(line)
    op = req['method']
    with (folder / 'calls').open('a') as f:
        print(op, file=f)
    reply = dict(id=req['id'], result={})
    if op == 'initialize':
        reply['result'] = dict(protocolVersion=1, agentCapabilities={'auth': {'status': {}}},
                               authMethods=[{'id':'external', 'type':'terminal' if mode == 'terminal' else 'agent'}])
        if mode == 'multiple':
            reply['result']['authMethods'].append({'id':'alternative'})
    elif op == 'auth/status':
        reply['result'] = dict(state='unauthenticated' if mode == 'logged_out' else 'authenticated')
    elif op == 'authenticate':
        assert req['params'] == {'methodId':'external'}
        if mode == 'login_link':
            print(json.dumps(dict(method='_codebuddy.ai/authUrl',params={'authUrl':'https://example.org/private'})), flush=True)
        reply['result'] = {'_meta': {'codebuddy.ai/userinfo': {'token': 'never-publish'}}}
        restored = True
    elif op in ('session/new', 'session/load'):
        if mode == 'internal' or (mode not in ('ready', 'prompt_error') and not restored) or mode == 'rejected':
            reply = dict(id=req['id'],error=dict(code=-32603 if mode == 'internal' else -32000,
                                                 message='Internal error' if mode == 'internal' else 'Authentication required'))
        else:
            reply['result'] = dict(sessionId=req['params'].get('sessionId', 'fresh'))
    elif op == 'session/prompt':
        if mode == 'prompt_error':
            reply = dict(id=req['id'], error=dict(code=-32000, message='Authentication required'))
        else:
            print(json.dumps(dict(method='session/update',params=dict(sessionId=req['params']['sessionId'],
                update=dict(sessionUpdate='agent_message_chunk',content=dict(type='text',text='ok'))))), flush=True)
            reply['result'] = {'stopReason':'end_turn'}
    print(json.dumps(reply), flush=True)
'''


class WorkBuddyAuthTests(FrameworkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.use_http()
        self.request = self.api
        script = self.root / installations.BUNDLED_WORKBUDDY.name
        script.write_text(PEER, 'utf8')
        self.command = [sys.executable, str(script), *installations.WORKBUDDY_ARGS]
        self.agent = self.request('POST', '/api/agents', dict(name='Buddy', source_kind='acp', command=self.command))
        self.url = '/api/agents/' + self.agent['id']
        self.src = self.service.framework.sources
        self.source = dict(kind='acp', agent_name='Buddy', agent_id=self.agent['id'], command=self.command)

    def mode(self, value):
        (self.root / 'mode').write_text(value)
        (self.root / 'calls').write_text('')

    def trace(self):
        return (self.root / 'calls').read_text().splitlines()

    def dispatch(self, native=None):
        return local_agents.call(self.source, 'test', native, self.root, {}, lambda *_: None, threading.Event())

    def test_recover_before_new_or_load_once_without_replaying_prompt(self):
        for native in (None, 'old'):
            with self.subTest(native=native):
                self.mode('recover')
                reply, sid = self.dispatch(native)
                self.assertEqual((reply, sid), ('ok', native or 'fresh'))
                method = 'session/load' if native else 'session/new'
                self.assertEqual(self.trace(), ['initialize', 'auth/status', method, 'authenticate', method, 'session/prompt'])

    def test_no_retry_for_logout_interaction_internal_error_or_after_prompt(self):
        for mode, calls, auth, prompts in [('logged_out', 0, 0, 0), ('login_link', 1, 1, 0), ('terminal', 1, 0, 0),
                                           ('internal', 1, 0, 0), ('rejected', 2, 1, 0), ('prompt_error', 1, 0, 1)]:
            with self.subTest(mode=mode):
                self.mode(mode)
                with self.assertRaises(RuntimeError) as ctx:
                    self.dispatch()
                self.assertNotIn('private', str(ctx.exception))
                self.assertEqual(self.trace().count('session/new'), calls)
                self.assertEqual(self.trace().count('authenticate'), auth)
                self.assertEqual(self.trace().count('session/prompt'), prompts)

    def test_account_check_is_lightweight_and_cannot_erase_a_rejection(self):
        self.mode('rejected')
        result = self.request('POST', self.url + '/models/refresh', {})
        self.assertEqual(result['login_status'], 'session_rejected')
        self.assertNotIn('never-publish', json.dumps(result))
        self.mode('ready')
        self.assertEqual(self.request('POST', self.url + '/check', {})['login'], 'session_rejected')
        self.assertEqual(self.trace(), ['initialize', 'auth/status'])
        client = next(c for c in self.request('GET', '/api/accounts')['clients'] if c.get('agent_id') == self.agent['id'])
        self.assertEqual(client['workbuddy_auth']['session_status'], 'rejected')
        self.assertTrue(client['workbuddy_auth']['checked_at'])
        result = self.request('POST', self.url + '/models/refresh', {})
        self.assertEqual(result['login_status'], 'logged_in')
        self.assertEqual(result['workbuddy_auth']['session_status'], 'verified')

    def test_multiple_methods_require_the_previous_explicit_choice(self):
        self.mode('multiple')
        with self.assertRaises(workbuddy_auth.AuthRequired):
            self.dispatch()
        self.assertNotIn('authenticate', self.trace())
        self.source['local_catalog'] = {'workbuddy_method':'external'}
        self.assertEqual(self.dispatch(), ('ok', 'fresh'))
        self.assertEqual(self.trace().count('authenticate'), 1)
        self.assertEqual(self.trace().count('session/prompt'), 1)

    def test_logged_out_dispatch_does_not_claim_a_session_was_attempted(self):
        self.api('POST', '/participants', dict(id='buddy', agent_id=self.agent['id']))
        self.mode('logged_out')
        self.send('@buddy check')
        self.wait(lambda s: s['runs'] and s['runs'][-1]['status'] == 'failed')
        self.assertEqual(self.trace(), ['initialize', 'auth/status'])
        cat = self.request('GET', self.url + '/models')
        self.assertEqual(cat['login_status'], 'needs_login')
        self.assertEqual(cat['workbuddy_auth']['session_status'], 'unknown')
        self.assertIsNone(cat['workbuddy_auth']['session_checked_at'])
        self.mode('ready')
        self.assertEqual(self.request('POST', self.url + '/check', {})['login'], 'account_only')

    def test_check_does_not_open_session_or_convert_timeout_to_logout(self):
        self.mode('ready')
        self.assertEqual(self.request('POST', self.url + '/check', {})['login'], 'account_only')
        self.assertEqual(self.trace(), ['initialize', 'auth/status'])
        with patch.object(installations, 'acp_probe', side_effect=TimeoutError('private')):
            view = self.request('POST', self.url + '/check', {})
        self.assertEqual(view['login'], 'temporarily_unavailable')
        self.assertNotIn('private', json.dumps(view))
        self.assertEqual(self.request('POST', self.url + '/check', {})['login'], 'account_only')
        self.mode('logged_out')
        self.assertEqual(self.request('POST', self.url + '/check', {})['login'], 'needs_login')
        self.assertEqual(self.trace(), ['initialize', 'auth/status'])

    def test_real_dispatch_rejection_survives_reopen_and_clears_on_success(self):
        self.api('POST', '/participants', dict(id='buddy', agent_id=self.agent['id']))
        self.mode('rejected')
        self.send('@buddy check')
        self.wait(lambda s: s['runs'] and s['runs'][-1]['status'] == 'failed')
        self.assertNotIn('session/prompt', self.trace())
        self.assertEqual(self.trace().count('authenticate'), 1)
        old = self.request('GET', self.url + '/models')
        self.assertEqual(old['login_status'], 'session_rejected')
        self.assertEqual(old['workbuddy_auth']['account_status'], 'logged_in')
        copy = self.root / 'reopen'
        copy.mkdir()
        with self.service.condition, closing(sqlite3.connect(copy / 'rooms.sqlite')) as db:
            self.service.db.backup(db)
        with closing(room_app.RoomService(copy, runner=self.run_turn, native_store=False)) as service:
            with service.condition:
                cat = service.framework.sources.agent_catalog(self.agent['id'])
                self.assertEqual(cat['workbuddy_auth'], old['workbuddy_auth'])
                self.assertEqual(cat['login_status'], 'session_rejected')
        self.mode('recover')
        self.send('@buddy check again')
        # A streamed delta arrives before the transaction that verifies the session.
        self.wait(lambda s: s['runs'][-1]['status'] == 'completed' and
                  any(e['kind'] == 'message' and e['text'] == 'ok' for e in s['events']))
        self.assertEqual(self.trace().count('session/prompt'), 1)
        cat = self.request('GET', self.url + '/models')
        self.assertEqual(cat['login_status'], 'logged_in')
        self.assertEqual(cat['workbuddy_auth']['session_status'], 'verified')
        self.assertIsNone(cat['login_error'])

    def test_shared_probe_cannot_overwrite_newer_session_result(self):
        peer = self.request('POST', '/api/agents', dict(name='Buddy 2', source_kind='acp', command=self.command))
        started, release = threading.Event(), threading.Event()
        def delayed(*args):
            started.set()
            self.assertTrue(release.wait(4))
            return dict(login_status='needs_login')
        with patch.object(workbuddy_auth, 'probe', side_effect=delayed) as probe, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.src.check_workbuddy, self.agent)
            self.assertTrue(started.wait(2))
            waiting = threading.Event()
            original = self.service.condition.wait_for
            def track_wait(*args, **kwargs):
                waiting.set()
                return original(*args, **kwargs)
            with patch.object(self.service.condition, 'wait_for', side_effect=track_wait):
                second = pool.submit(self.src.check_workbuddy, peer)
                self.assertTrue(waiting.wait(2))
                with self.service.tx() as db:
                    self.src.record_local_result(db, self.source)
                release.set()
                self.assertEqual(first.result(timeout=3)['login_status'], 'logged_in')
                self.assertEqual(second.result(timeout=3)['login_status'], 'needs_login')
            self.assertEqual(probe.call_count, 1)

    def test_auto_checks_only_verified_desktop_and_never_run_a_custom_command(self):
        base = self.root / 'WorkBuddyAI'
        script = base / installations.BUNDLED_WORKBUDDY
        script.parent.mkdir(parents=True)
        script.touch()
        source = dict(command=['node', str(script), *installations.WORKBUDDY_ARGS], discovered_from=str(script),
                      verified_capabilities={'chat':'protocol_ready'})
        with patch.object(installations.cli_paths, 'which', return_value='node'):
            self.assertTrue(workbuddy_auth.managed(source))
            self.assertFalse(workbuddy_auth.managed(dict(source, verified_capabilities={})))
            # The desktop updater discards old capabilities. An explicit native check verifies the new entry point.
            updated = dict(source, verified_capabilities={}, local_catalog={'checked_at': 100, 'auth_methods': []})
            self.assertTrue(workbuddy_auth.managed(updated))
            self.assertFalse(workbuddy_auth.managed(dict(source, command=['other', *source['command'][1:]])))
            self.assertFalse(workbuddy_auth.managed(dict(source, command=[*source['command'], 'extra'])))
            self.assertFalse(workbuddy_auth.managed(dict(source, discovered_from='')))

    def test_background_checks_back_off_and_do_not_start_a_session(self):
        from backend.agents import agent_sources
        self.mode('ready')
        self.request('PATCH', self.url, {'discovered_from':self.command[1]})
        times = iter([0, 10, 30, 90, 389, 390])
        clock = 0
        original_wait = self.service.stop.wait
        test_thread = threading.current_thread()
        def wake(delay):
            nonlocal clock
            if threading.current_thread() is not test_thread:
                return original_wait(delay)
            clock = next(times, None)
            return clock is None
        calls = []
        def check(*args):
            calls.append(clock)
            if len(calls) < 3:
                raise TimeoutError()
            return dict(login_status='logged_in')
        with patch.object(self.service.stop, 'wait', side_effect=wake), \
                patch.object(agent_sources, 'time', wraps=agent_sources.time) as timer, \
                patch.object(workbuddy_auth, 'managed', return_value=True), \
                patch.object(workbuddy_auth, 'probe', side_effect=check):
            timer.monotonic.side_effect = lambda: clock
            self.src.maintain_workbuddy()
        self.assertEqual(calls, [0, 30, 90, 390])
        self.assertEqual(self.trace(), [])
        self.assertEqual(self.request('GET', self.url + '/models')['login_status'], 'account_only')
