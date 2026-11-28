"""API and auto-auth regression tests for new task controls, cookie-only auth, and token resume flow."""
import base64
import json
import time
import unittest
from unittest.mock import MagicMock, patch

import app as app_module
import auth as auth_module
import auto_auth as auto_auth_module
from auth import TokenManager, extract_auth_from_input, merge_cookie_strings
from auto_auth import AutoAuth
from config import DEFAULT_LIMIT
from stockbit_client import StockbitClient


def _make_jwt(uid: int = 12345, exp_offset: int = 3600) -> str:
    header = base64.urlsafe_b64encode(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode()).decode().rstrip('=')
    payload = base64.urlsafe_b64encode(
        json.dumps({'data': {'uid': uid}, 'exp': int(time.time()) + exp_offset}).encode()
    ).decode().rstrip('=')
    sig = 's' * 32
    return f'{header}.{payload}.{sig}'


class TestJobsApi(unittest.TestCase):
    def setUp(self):
        app_module.app.config['TESTING'] = True
        self.client = app_module.app.test_client()

    def test_task_action_endpoint_calls_manager(self):
        with patch.object(app_module.job_manager, 'task_action', return_value=True) as task_action:
            response = self.client.post(
                '/api/jobs/j1/tasks/action',
                json={
                    'ticker': 'BBCA',
                    'date': '2024-01-02',
                    'action': 'retry_after',
                    'delay_seconds': 30,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'success': True})
        task_action.assert_called_once_with('j1', 'BBCA', '2024-01-02', 'retry_after', 30.0)

    def test_credentials_endpoints(self):
        with patch.object(app_module.credentials_manager, 'set_credentials', return_value={'success': True}), \
             patch.object(app_module.credentials_manager, 'get_status', return_value={'has_credentials': True, 'email': 'ab***@x.com'}):
            response = self.client.post('/api/credentials', json={'email': 'a@x.com', 'password': 'pw'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['success'])

        with patch.object(app_module.credentials_manager, 'clear_credentials', return_value={'success': True}):
            response = self.client.delete('/api/credentials')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'success': True})

    def test_job_defaults_round_trip(self):
        defaults = {'delay': 5, 'limit': DEFAULT_LIMIT, 'pause_on_rate_limit': True}
        with patch.object(app_module.settings_store, 'set_job_defaults', return_value={'success': True}) as set_defaults, \
             patch.object(app_module.settings_store, 'get_job_defaults', return_value=defaults):
            response = self.client.post('/api/settings/job-defaults', json=defaults)
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertTrue(payload['defaults']['pause_on_rate_limit'])
        set_defaults.assert_called_once_with(5.0, DEFAULT_LIMIT, True)


class TestAutoAuthResume(unittest.TestCase):
    def test_success_callback_resumes_jobs(self):
        token_manager = MagicMock()
        token_manager.set_token.return_value = {'success': True, 'expires_at': '2026-01-01T00:00:00'}
        credentials_manager = MagicMock()
        auto_auth = AutoAuth(
            token_manager,
            credentials_manager=credentials_manager,
            on_login_success=lambda: 3,
        )
        auto_auth._solve_recaptcha = MagicMock(return_value='captcha')
        auto_auth._post_login = MagicMock(return_value={'data': {'access_token': 'x' * 60}})
        auto_auth._session_cookies = 'cookie=1'

        with patch.object(auto_auth_module, 'TWOCAPTCHA_API_KEY', 'test-key'):
            auto_auth._do_login('user@example.com', 'secret', save_credentials=True)

        self.assertEqual(auto_auth.get_status()['status'], 'success')
        self.assertEqual(auto_auth.get_status()['result']['resumed_jobs'], 3)
        credentials_manager.set_credentials.assert_called_once_with('user@example.com', 'secret')


class TestCookieOnlyAuth(unittest.TestCase):
    def test_extract_auth_from_curl_cookie_and_jwt(self):
        curl_cmd = (
            "curl 'https://exodus.api.stockbit.com/auth/v1/session' \\\n"
            "  -H 'accept: application/json' \\\n"
            "  -b 'sb_is_social_logged_in=y; sb_access=abc123; sb_refresh=def456'"
        )
        parsed = extract_auth_from_input(curl_cmd)
        self.assertIsNone(parsed['token'])
        self.assertIn('sb_access=abc123', parsed['cookies'])
        self.assertIn('sb_refresh=def456', parsed['cookies'])

        raw_cookie = "Cookie: sb_access=xyz; G_ENABLED_IDPS=google"
        parsed_cookie = extract_auth_from_input(raw_cookie)
        self.assertIsNone(parsed_cookie['token'])
        self.assertEqual(parsed_cookie['cookies'], 'sb_access=xyz; G_ENABLED_IDPS=google')

        jwt = _make_jwt()
        parsed_jwt = extract_auth_from_input(f"Bearer {jwt}")
        self.assertEqual(parsed_jwt['token'], jwt)
        self.assertIsNone(parsed_jwt['cookies'])

    def test_merge_cookie_strings_rotates_in_place(self):
        merged = merge_cookie_strings(
            'a=1; sb_refresh=old; c=3',
            {'sb_refresh': 'new', 'sb_access': 'fresh'},
        )
        self.assertIn('a=1', merged)
        self.assertIn('sb_refresh=new', merged)
        self.assertIn('sb_access=fresh', merged)
        self.assertNotIn('sb_refresh=old', merged)

    def test_set_session_from_cookies_bootstraps_jwt(self):
        fresh_jwt = _make_jwt(uid=4826457, exp_offset=7200)
        tm = TokenManager.__new__(TokenManager)
        tm.token = None
        tm.exp = None
        tm.refresh_exp = None
        tm.issued_at = None
        tm.cookies = None
        tm._refresh_lock = __import__('threading').Lock()
        tm._save_token = MagicMock()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.cookies = {'sb_access': 'rotated_val'}
        mock_resp.json.return_value = {'message': 'ok', 'data': {'access_token': fresh_jwt}}

        with patch.object(auth_module.requests, 'get', return_value=mock_resp) as mock_get:
            res = tm.set_session(cookies='sb_is_social_logged_in=y; sb_refresh=r1')

        self.assertTrue(res['success'])
        self.assertEqual(res['method'], 'session')
        self.assertEqual(tm.token, fresh_jwt)
        self.assertEqual(tm.get_user_id(), 4826457)
        self.assertIn('sb_access=rotated_val', tm.cookies)
        mock_get.assert_called_once()

    def test_refresh_from_cookies_falls_back_to_login_refresh_and_rotates(self):
        new_jwt = _make_jwt(uid=4826457, exp_offset=86400)
        refresh_jwt = _make_jwt(uid=4826457, exp_offset=7 * 86400)
        tm = TokenManager.__new__(TokenManager)
        tm.token = None
        tm.exp = None
        tm.refresh_exp = None
        tm.issued_at = None
        tm.cookies = 'sb_refresh=old_cookie'
        tm._refresh_lock = __import__('threading').Lock()
        tm._save_token = MagicMock()

        sess_resp = MagicMock(status_code=401, cookies={})
        ref_resp = MagicMock(status_code=200, cookies={'sb_refresh': 'new_cookie'})
        ref_resp.json.return_value = {
            'message': 'You have been successfully refresh token',
            'data': {
                'access': {'token': new_jwt},
                'refresh': {'token': refresh_jwt},
            },
        }

        with patch.object(auth_module.requests, 'get', return_value=sess_resp), \
             patch.object(auth_module.requests, 'post', return_value=ref_resp):
            res = tm.refresh_from_cookies(force_rotate=False)

        self.assertTrue(res['success'])
        self.assertEqual(res['method'], 'refresh')
        self.assertEqual(tm.token, new_jwt)
        self.assertIn('sb_refresh=new_cookie', tm.cookies)
        self.assertIsNotNone(tm.refresh_exp)

    def test_sanitize_cookie_string_drops_trackers_and_unsendable_values(self):
        jar = (
            '_ga=GA1.2.3; WZRK_G=abc; ttcsid=1::2; crisp-client%2Fsocket%2Fx=0; '
            'sb_is_social_logged_in=y; sb_refresh=tok; nick=Budi\u2122; bad=a\nb'
        )
        self.assertEqual(
            auth_module.sanitize_cookie_string(jar),
            'sb_is_social_logged_in=y; sb_refresh=tok',
        )

    def test_fetch_page_reports_unexpected_exception_instead_of_raising(self):
        tm = MagicMock()
        tm.get_valid_token.return_value = _make_jwt()
        tm.get_cookies.return_value = None
        client = StockbitClient(tm)
        with patch('stockbit_client.requests.get', side_effect=UnicodeEncodeError('latin-1', 'x', 0, 1, 'bad')):
            res = client._fetch_page('BBCA', '2026-11-27')
        self.assertFalse(res['success'])
        self.assertIn('UnicodeEncodeError', res['error'])

    def test_client_error_includes_server_message(self):
        tm = MagicMock()
        tm.get_valid_token.return_value = _make_jwt()
        tm.get_cookies.return_value = None
        resp = MagicMock(status_code=402, text='{"message":"Upgrade required"}')
        resp.json.return_value = {'message': 'Upgrade required', 'error_type': 'PAYMENT_REQUIRED'}
        with patch('stockbit_client.requests.get', return_value=resp):
            res = StockbitClient(tm)._fetch_page('PACK', '2026-11-24')
        self.assertFalse(res['success'])
        self.assertEqual(res['error'], 'Client error: 402 — Upgrade required')

    def test_refresh_reuses_token_another_worker_already_rotated(self):
        stale = _make_jwt(uid=1, exp_offset=3600)
        current = _make_jwt(uid=2, exp_offset=7200)
        tm = TokenManager.__new__(TokenManager)
        tm.token = current
        tm.exp = tm.decode_token(current)['exp']
        tm.refresh_exp = None
        tm.issued_at = None
        tm.cookies = 'sb_refresh=r1'
        tm._refresh_lock = __import__('threading').Lock()
        tm._reload_if_changed_on_disk = MagicMock(return_value=False)
        tm._save_token = MagicMock()

        with patch.object(auth_module.requests, 'post') as mock_post, \
             patch.object(auth_module.requests, 'get') as mock_get:
            res = tm.refresh_from_cookies(force_rotate=True, stale_token=stale)

        self.assertTrue(res['success'])
        self.assertEqual(res['method'], 'shared')
        self.assertEqual(tm.token, current)
        mock_post.assert_not_called()
        mock_get.assert_not_called()

    def test_client_recovers_from_401_using_cookie_refresh_and_uses_symbols_param(self):
        tm = MagicMock()
        tm.get_valid_token.return_value = _make_jwt()
        tm.get_cookies.return_value = 'sb_refresh=r1'
        tm.refresh_from_cookies.return_value = {'success': True, 'method': 'refresh'}

        resp_401 = MagicMock(status_code=401, text='unauthorized')
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {'data': {'running_trade': [{'id': '1'}], 'is_open_market': False}}

        client = StockbitClient(tm)
        with patch('stockbit_client.requests.get', side_effect=[resp_401, resp_200]) as mock_get:
            res = client._fetch_page('BBCA', '2026-11-27')

        self.assertTrue(res['success'])
        self.assertEqual(res['count'], 1)
        tm.refresh_from_cookies.assert_called_once_with(
            force_rotate=True,
            stale_token=tm.get_valid_token.return_value,
        )
        # Data requests authenticate with the Bearer JWT only; the browser cookie
        # jar must never be forwarded (unencodable/oversized cookies deferred every task).
        for call in mock_get.call_args_list:
            self.assertNotIn('Cookie', call.kwargs['headers'])
        # Verify new Stockbit query param name 'symbols' (not 'symbols[]')
        called_params = mock_get.call_args_list[0].kwargs['params']
        self.assertEqual(called_params['symbols'], 'BBCA')
        self.assertNotIn('symbols[]', called_params)

    def test_api_token_set_and_refresh_endpoints(self):
        app_module.app.config['TESTING'] = True
        client = app_module.app.test_client()

        with patch.object(app_module.token_manager, 'set_session', return_value={'success': True, 'message': 'ok'}) as set_sess, \
             patch.object(app_module.token_manager, 'get_status', return_value={'valid': True, 'has_cookies': True}), \
             patch.object(app_module.job_manager, 'auto_resume_paused_jobs', return_value=2):
            resp = client.post('/api/token/set', json={'cookies': 'sb_refresh=abc'})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body['success'])
        self.assertEqual(body['resumed_jobs'], 2)
        set_sess.assert_called_once_with(token=None, cookies='sb_refresh=abc', raw_input=None)

        with patch.object(app_module.token_manager, 'refresh_from_cookies', return_value={'success': True, 'method': 'refresh', 'message': 'refreshed'}), \
             patch.object(app_module.token_manager, 'get_status', return_value={'valid': True}), \
             patch.object(app_module.job_manager, 'auto_resume_paused_jobs', return_value=1):
            resp2 = client.post('/api/token/refresh', json={'force': True})
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.get_json()['success'])
        self.assertEqual(resp2.get_json()['resumed_jobs'], 1)

    def test_job_auto_refresh_prefers_cookie_refresh_before_2captcha(self):
        with patch.object(app_module.token_manager, 'get_cookies', return_value='sb_refresh=abc'), \
             patch.object(app_module.token_manager, 'refresh_from_cookies', return_value={'success': True, 'method': 'refresh'}) as ref_mock, \
             patch.object(app_module.job_manager, 'auto_resume_paused_jobs', return_value=1), \
             patch.object(app_module, '_get_auto_auth') as get_aa:
            res = app_module._trigger_job_auto_refresh('j1', 'BBCA', '2026-11-27')
        self.assertTrue(res['success'])
        ref_mock.assert_called_once_with(force_rotate=True)
        get_aa.assert_not_called()

    def test_browser_login_headless_returns_remote_command(self):
        app_module.app.config['TESTING'] = True
        client = app_module.app.test_client()

        with patch.object(app_module.browser_login_runner, '_has_display', return_value=False):
            resp = client.post('/api/token/browser-login', json={})
        self.assertEqual(resp.status_code, 400)
        body = resp.get_json()
        self.assertFalse(body['success'])
        self.assertTrue(body['headless'])
        self.assertIn('python browser_login.py --server', body['command'])

    def test_browser_login_switch_account_clears_profile_before_starting(self):
        import app as app_module
        runner = app_module.browser_login_runner
        client = app_module.app.test_client()
        with patch.object(runner, '_has_display', return_value=True), \
             patch.object(runner, '_clear_profile') as clear_mock, \
             patch.object(runner, '_run') as run_mock:
            resp = client.post('/api/token/browser-login', json={'switch_account': True})
            self.assertEqual(resp.status_code, 200)
            clear_mock.assert_called_once()
            for _ in range(50):
                if run_mock.called:
                    break
                __import__('time').sleep(0.02)
            runner._running = False

            clear_mock.reset_mock()
            client.post('/api/token/browser-login', json={})
            clear_mock.assert_not_called()
            runner._running = False

            clear_mock.side_effect = PermissionError('in use')
            resp = client.post('/api/token/browser-login', json={'switch_account': True})
            self.assertEqual(resp.status_code, 400)
            self.assertIn('Close any open login browser', resp.get_json()['error'])
            self.assertFalse(runner._running)

    def test_browser_login_runner_saves_session_and_resumes_jobs(self):
        tm = MagicMock()
        tm.set_session.return_value = {'success': True, 'expires_at': '2026-11-29T00:00:00'}
        runner = app_module.BrowserLoginRunner(tm, on_login_success=lambda: 2)

        fake_proc = MagicMock()
        fake_proc.stderr = iter(['[log] waiting for login\n'])
        fake_proc.stdout.read.return_value = json.dumps({
            'success': True,
            'bearer_token': _make_jwt(),
            'cookies': 'sb_is_social_logged_in=y; sb_refresh=tok',
        }) + '\n'
        fake_proc.returncode = 0
        fake_proc.wait.return_value = 0

        with patch('subprocess.Popen', return_value=fake_proc):
            runner._run(60)

        st = runner.get_status()
        self.assertEqual(st['status'], 'success')
        self.assertEqual(st['result']['resumed_jobs'], 2)
        tm.set_session.assert_called_once()
