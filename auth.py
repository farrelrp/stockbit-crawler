"""
Token and cookie-session management for Stockbit.

Supports both:
- Stockbit's new cookie-only web auth (HttpOnly session/refresh cookies on
  exodus.api.stockbit.com, bootstrapped into an in-memory 24h JWT via
  GET /auth/v1/session and slid forward via POST /login/refresh).
- Legacy manual Bearer JWT input.
"""
import base64
import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from config import (
    CONFIG_DIR,
    CREDENTIALS_FILE,
    HEADERS_TEMPLATE,
    STOCKBIT_REFRESH_URL,
    STOCKBIT_SESSION_URL,
    STOCKBIT_WEBSOCKET_KEY_URL,
    TOKEN_REFRESH_BUFFER_SECONDS,
)

logger = logging.getLogger(__name__)

TOKEN_FILE = CONFIG_DIR / 'token.json'
WEBSOCKET_KEY_URL = STOCKBIT_WEBSOCKET_KEY_URL


def parse_cookie_string(cookie_str: Optional[str]) -> Dict[str, str]:
    """Parse a standard HTTP Cookie header string into an ordered dict."""
    if not cookie_str:
        return {}
    raw = cookie_str.strip()
    if raw.lower().startswith('cookie:'):
        raw = raw[7:].strip()
    cookies: Dict[str, str] = {}
    for part in raw.split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        name, val = part.split('=', 1)
        name = name.strip()
        if name:
            cookies[name] = val.strip()
    return cookies


def format_cookie_dict(cookies: Dict[str, str]) -> str:
    """Serialize a cookie dict back into an HTTP Cookie header string."""
    return '; '.join(f'{k}={v}' for k, v in cookies.items() if k)


def merge_cookie_strings(existing: Optional[str], updates: Dict[str, str]) -> str:
    """Merge updated cookie values (e.g. rotated Set-Cookie) into an existing Cookie string."""
    merged = parse_cookie_string(existing)
    for k, v in (updates or {}).items():
        if k:
            merged[k] = v
    return format_cookie_dict(merged)


# Analytics / chat-widget cookies the browser carries for stockbit.com. Stockbit's
# auth endpoints never read them; forwarding them only bloats the Cookie header
# (the API rejects header lists above 16 KB) and risks unencodable values.
_TRACKER_COOKIE_PREFIXES = (
    '_ga', '_gid', '_gat', '_gcl', '_fbp', '_fbc', '_tt', 'ttcsid', '_ttp',
    'wzrk_', 'crisp-client', 'g_enabled_idps', 'g_state', '_hj', '_clck', '_clsk',
    'ajs_', 'amp_', 'mp_', '_uet', 'intercom-', '__cf_bm', 'undefined',
)
_MAX_COOKIE_HEADER_BYTES = 8000


def _is_header_safe(value: str) -> bool:
    """True when the text can be sent in an HTTP header (latin-1, no control chars)."""
    try:
        value.encode('latin-1')
    except UnicodeEncodeError:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def sanitize_cookie_string(cookie_str: Optional[str]) -> str:
    """
    Reduce a browser cookie jar to what Stockbit auth needs.

    Drops tracker cookies and any cookie that cannot be encoded into an HTTP
    header. Without this, one odd cookie made every API request raise
    UnicodeEncodeError (or a 16 KB header overflow), so every task was deferred.
    """
    kept: Dict[str, str] = {}
    for name, value in parse_cookie_string(cookie_str).items():
        lowered = name.lower()
        if any(lowered.startswith(prefix) for prefix in _TRACKER_COOKIE_PREFIXES):
            continue
        if not _is_header_safe(name) or not _is_header_safe(value):
            logger.warning("Dropping cookie %r: not sendable in an HTTP header", name[:40])
            continue
        kept[name] = value
    header = format_cookie_dict(kept)
    if len(header) > _MAX_COOKIE_HEADER_BYTES:
        logger.warning("Cookie header is %d bytes; Stockbit may reject it", len(header))
    return header


def _strip_wrapping_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _looks_like_jwt(value: str) -> bool:
    if not value:
        return False
    v = value.strip()
    if v.lower().startswith('bearer '):
        v = v[7:].strip()
    parts = v.split('.')
    return len(parts) == 3 and len(v) >= 50 and all(parts)


def extract_auth_from_input(raw_input: Optional[str]) -> Dict[str, Optional[str]]:
    """
    Extract Bearer token and/or Cookie header from user-pasted text.

    Accepts any of:
      - DevTools "Copy as cURL" (bash / cmd / PowerShell)
      - Raw Cookie header (with or without leading "Cookie:")
      - Raw Bearer JWT (with or without leading "Bearer ")
    """
    if not raw_input or not raw_input.strip():
        return {'token': None, 'cookies': None}

    text = raw_input.strip()
    # Unwrap line continuations from multi-line cURL snippets
    normalized = re.sub(r'\s*\\\r?\n\s*', ' ', text)
    normalized = re.sub(r'\s*\^\r?\n\s*', ' ', normalized)

    token: Optional[str] = None
    cookies: Optional[str] = None

    # 1. Check for cURL command or HTTP headers block
    is_curl_or_headers = (
        normalized.lstrip().lower().startswith('curl ')
        or bool(re.search(r'(?i)(?:^|\s)(?:-b|--cookie)\s+', normalized))
        or bool(re.search(r'(?i)(?:^|\s)(?:-H|--header)\s+', normalized))
        or bool(re.search(r'(?im)^\s*(?:cookie|authorization)\s*:', text))
    )

    if is_curl_or_headers:
        # Extract -b / --cookie (single or double quoted)
        m_cookie_flag = re.search(
            r"""(?:^|\s)(?:-b|--cookie)\s+(?:'([^']+)'|"([^"]+)")""",
            normalized,
        )
        if m_cookie_flag:
            cookies = (m_cookie_flag.group(1) or m_cookie_flag.group(2) or '').strip()

        # Extract -H 'cookie: ...' or -H "Cookie: ..."
        if not cookies:
            m_cookie_hdr = re.search(
                r"""(?i)(?:-H|--header)\s+(?:'cookie\s*:\s*([^']+)'|"cookie\s*:\s*([^"]+)")""",
                normalized,
            )
            if m_cookie_hdr:
                cookies = (m_cookie_hdr.group(1) or m_cookie_hdr.group(2) or '').strip()

        # Extract raw "Cookie: ..." line
        if not cookies:
            m_raw_cookie = re.search(r'(?im)^\s*cookie\s*:\s*(.+)$', text)
            if m_raw_cookie:
                cookies = _strip_wrapping_quotes(m_raw_cookie.group(1).strip())

        # Extract -H 'authorization: Bearer ...' or raw "Authorization: Bearer ..."
        m_auth_hdr = re.search(
            r"""(?i)(?:-H|--header)\s+(?:'authorization\s*:\s*bearer\s+([^'\s]+)'|"authorization\s*:\s*bearer\s+([^"\s]+)")""",
            normalized,
        )
        if m_auth_hdr:
            token = (m_auth_hdr.group(1) or m_auth_hdr.group(2) or '').strip()
        else:
            m_raw_auth = re.search(r'(?im)^\s*authorization\s*:\s*bearer\s+(\S+)', text)
            if m_raw_auth:
                token = _strip_wrapping_quotes(m_raw_auth.group(1).strip())

        if cookies:
            # Handle cmd.exe escaped ^% or ^& if copied as cURL (cmd)
            cookies = cookies.replace('^%', '%').replace('^&', '&')
            cookies = format_cookie_dict(parse_cookie_string(cookies)) or cookies

        return {'token': token, 'cookies': cookies or None}

    # 2. Direct JWT (with or without "Bearer ")
    if _looks_like_jwt(text):
        cleaned = text[7:].strip() if text.lower().startswith('bearer ') else text
        return {'token': cleaned, 'cookies': None}

    # 3. Direct cookie string (contains key=value pairs)
    parsed = parse_cookie_string(text)
    if parsed:
        return {'token': None, 'cookies': format_cookie_dict(parsed)}

    return {'token': None, 'cookies': None}


class CredentialsManager:
    """Stores Stockbit credentials locally for automatic token refresh."""

    def __init__(self):
        self.path = Path(CREDENTIALS_FILE)

    def get_credentials(self) -> Optional[Dict[str, str]]:
        if not self.path.exists():
            return None
        try:
            with open(self.path, 'r') as f:
                data = json.load(f)
            email = (data.get('email') or '').strip()
            password = data.get('password') or ''
            if not email or not password:
                return None
            return {'email': email, 'password': password}
        except Exception as e:
            logger.error("Failed to load credentials: %s", e)
            return None

    def set_credentials(self, email: str, password: str) -> Dict[str, Any]:
        email = (email or '').strip()
        password = password or ''
        if not email or not password:
            return {'success': False, 'error': 'email and password are required'}
        try:
            with open(self.path, 'w') as f:
                json.dump({'email': email, 'password': password}, f)
            return {'success': True}
        except Exception as e:
            logger.error("Failed to save credentials: %s", e)
            return {'success': False, 'error': str(e)}

    def clear_credentials(self) -> Dict[str, Any]:
        try:
            if self.path.exists():
                self.path.unlink()
            return {'success': True}
        except Exception as e:
            logger.error("Failed to clear credentials: %s", e)
            return {'success': False, 'error': str(e)}

    def get_status(self) -> Dict[str, Any]:
        creds = self.get_credentials()
        if not creds:
            return {'has_credentials': False}
        email = creds['email']
        if '@' in email:
            local, domain = email.split('@', 1)
            masked = (local[:2] + '***@' + domain) if local else ('***@' + domain)
        else:
            masked = email[:2] + '***'
        return {
            'has_credentials': True,
            'email': masked,
        }


class TokenManager:
    """
    Manages Stockbit Bearer JWT and HttpOnly session cookies.

    When session cookies are stored, automatically refreshes the 24h access JWT
    via GET /auth/v1/session and slides the 7-day refresh window via
    POST /login/refresh without user interaction.
    """

    def __init__(self):
        self.token: Optional[str] = None
        self.exp: Optional[int] = None
        self.refresh_exp: Optional[int] = None
        self.issued_at: Optional[datetime] = None
        self.cookies: Optional[str] = None
        self._refresh_lock = threading.Lock()
        self._file_mtime: Optional[float] = None
        self._load_token()

    def _load_token(self):
        """Load saved token and cookies from file."""
        if TOKEN_FILE.exists():
            try:
                with open(TOKEN_FILE, 'r') as f:
                    data = json.load(f)
                    self.token = data.get('token')
                    self.exp = data.get('exp')
                    self.refresh_exp = data.get('refresh_exp')
                    self.cookies = sanitize_cookie_string(data.get('cookies')) or None
                    self.issued_at = (
                        datetime.fromisoformat(data['issued_at']) if data.get('issued_at') else None
                    )
                self._file_mtime = TOKEN_FILE.stat().st_mtime
            except Exception as e:
                logger.error("Failed to load token: %s", e)

    def _reload_if_changed_on_disk(self) -> bool:
        """
        Pick up a session another process saved (the orderbook daemon and the web
        app share token.json). /login/refresh invalidates the previous access JWT
        and refresh cookie, so a process holding the old pair must adopt the new
        one instead of refreshing with dead cookies.
        """
        try:
            if not TOKEN_FILE.exists():
                return False
            mtime = TOKEN_FILE.stat().st_mtime
            known_mtime = getattr(self, '_file_mtime', None)
            if known_mtime is not None and mtime <= known_mtime:
                return False
            before = self.token
            self._load_token()
            return self.token != before
        except Exception as e:
            logger.warning("Could not re-read token file: %s", e)
            return False

    def _save_token(self):
        """Save token and cookies to file."""
        try:
            data = {
                'token': self.token,
                'exp': self.exp,
                'refresh_exp': self.refresh_exp,
                'cookies': self.cookies,
                'issued_at': self.issued_at.isoformat() if self.issued_at else None,
            }
            with open(TOKEN_FILE, 'w') as f:
                json.dump(data, f)
            self._file_mtime = TOKEN_FILE.stat().st_mtime
        except Exception as e:
            logger.error("Failed to save token: %s", e)

    def decode_token(self, token: str) -> Dict[str, Any]:
        """Decode JWT token to get payload."""
        try:
            cleaned = token.strip()
            if cleaned.lower().startswith('bearer '):
                cleaned = cleaned[7:].strip()
            parts = cleaned.split('.')
            if len(parts) != 3:
                raise ValueError("Invalid JWT format")

            payload = parts[1]
            padding = 4 - len(payload) % 4
            if padding != 4:
                payload += '=' * padding

            decoded = base64.urlsafe_b64decode(payload)
            return json.loads(decoded)
        except Exception as e:
            raise Exception(f"Failed to decode token: {e}")

    def get_user_id(self, token: Optional[str] = None) -> Optional[int]:
        """Extract userId from JWT token payload."""
        target = token or self.token
        if not target:
            return None

        try:
            payload = self.decode_token(target)
            return payload.get('data', {}).get('uid')
        except Exception as e:
            logger.error("Failed to get userId from token: %s", e)
            return None

    def _build_api_headers(self, token: Optional[str] = None, cookies: Optional[str] = None) -> Dict[str, str]:
        headers = HEADERS_TEMPLATE.copy()
        if token:
            headers['Authorization'] = f'Bearer {token}'
        cookie_str = cookies if cookies is not None else self.cookies
        if cookie_str:
            headers['Cookie'] = cookie_str
        return headers

    def _extract_response_cookies(self, response: requests.Response) -> Dict[str, str]:
        """Collect any cookies set by the server on a response."""
        return {k: v for k, v in response.cookies.items()}

    def refresh_from_cookies(
        self,
        force_rotate: bool = False,
        cookies_override: Optional[str] = None,
        stale_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Bootstrap or rotate the access JWT using stored HttpOnly session cookies.

        1. Unless force_rotate=True, tries GET /auth/v1/session (read-only,
           does not invalidate any currently active JWT).
        2. If that fails (401) or returns a near-expiry token, or force_rotate=True,
           calls POST /login/refresh which rotates both the 24h access JWT and
           the 7-day HttpOnly refresh cookie.

        Rotating invalidates the previous access JWT immediately (verified live),
        so callers reacting to a 401 pass the token that failed as `stale_token`:
        if another worker or process already replaced it, that newer token is
        reused instead of rotating again and killing the one they just got.
        """
        with self._refresh_lock:
            if not cookies_override:
                self._reload_if_changed_on_disk()
                if (
                    stale_token
                    and self.token
                    and self.token != stale_token
                    and not self.is_expired()
                ):
                    return {
                        'success': True,
                        'method': 'shared',
                        'message': 'Session already refreshed',
                        'expires_at': datetime.fromtimestamp(self.exp).isoformat() if self.exp else None,
                    }

            cookie_str = sanitize_cookie_string(cookies_override or self.cookies)
            if not cookie_str:
                return {'success': False, 'error': 'No session cookies available for refresh'}

            current_cookies = cookie_str
            now_ts = int(datetime.now().timestamp())

            # Step 1: non-rotating session bootstrap
            if not force_rotate:
                try:
                    resp = requests.get(
                        STOCKBIT_SESSION_URL,
                        headers=self._build_api_headers(token=None, cookies=current_cookies),
                        timeout=15,
                    )
                    new_cookies = self._extract_response_cookies(resp)
                    if new_cookies:
                        current_cookies = merge_cookie_strings(current_cookies, new_cookies)

                    if resp.status_code == 200:
                        body = resp.json()
                        access_token = (
                            body.get('data', {}).get('access_token')
                            or body.get('access_token')
                        )
                        if access_token and _looks_like_jwt(access_token):
                            payload = self.decode_token(access_token)
                            exp = payload.get('exp')
                            # If token is still fresh (beyond buffer), use it without rotating
                            if not exp or (exp - now_ts) > TOKEN_REFRESH_BUFFER_SECONDS:
                                self.token = access_token
                                self.exp = exp
                                self.issued_at = datetime.now()
                                self.cookies = current_cookies
                                self._save_token()
                                logger.info("Bootstrapped access JWT from session cookies via /auth/v1/session")
                                return {
                                    'success': True,
                                    'method': 'session',
                                    'message': 'Session authenticated via cookies',
                                    'expires_at': datetime.fromtimestamp(self.exp).isoformat() if self.exp else None,
                                }
                except Exception as e:
                    logger.warning("Session bootstrap (/auth/v1/session) failed: %s", e)

            # Step 2: rotating refresh (extends both 24h access token and 7-day refresh cookie)
            try:
                resp = requests.post(
                    STOCKBIT_REFRESH_URL,
                    headers=self._build_api_headers(token=None, cookies=current_cookies),
                    timeout=15,
                )
                new_cookies = self._extract_response_cookies(resp)
                if new_cookies:
                    current_cookies = merge_cookie_strings(current_cookies, new_cookies)

                if resp.status_code == 200:
                    body = resp.json()
                    data = body.get('data') or {}
                    access_obj = data.get('access') if isinstance(data.get('access'), dict) else {}
                    refresh_obj = data.get('refresh') if isinstance(data.get('refresh'), dict) else {}
                    access_token = (
                        access_obj.get('token')
                        or data.get('access_token')
                        or data.get('token')
                    )
                    if access_token and _looks_like_jwt(access_token):
                        payload = self.decode_token(access_token)
                        self.token = access_token
                        self.exp = payload.get('exp')
                        refresh_token = refresh_obj.get('token')
                        if refresh_token and _looks_like_jwt(refresh_token):
                            try:
                                self.refresh_exp = self.decode_token(refresh_token).get('exp')
                            except Exception:
                                pass
                        self.issued_at = datetime.now()
                        self.cookies = current_cookies
                        self._save_token()
                        logger.info("Rotated access JWT and session cookies via /login/refresh")
                        return {
                            'success': True,
                            'method': 'refresh',
                            'message': 'Session refreshed and cookies rotated',
                            'expires_at': datetime.fromtimestamp(self.exp).isoformat() if self.exp else None,
                            'refresh_expires_at': (
                                datetime.fromtimestamp(self.refresh_exp).isoformat()
                                if self.refresh_exp else None
                            ),
                        }
                    return {
                        'success': False,
                        'error': f"Refresh succeeded (HTTP 200) but no JWT returned: {resp.text[:200]}",
                    }

                return {
                    'success': False,
                    'status_code': resp.status_code,
                    'error': f"Cookie refresh failed (HTTP {resp.status_code}): {resp.text[:200]}",
                }
            except Exception as e:
                logger.error("Cookie refresh (/login/refresh) error: %s", e)
                return {'success': False, 'error': f"Cookie refresh error: {e}"}

    def fetch_trading_key(self, token: str = None) -> Optional[str]:
        """Fetch trading key for WebSocket connection."""
        if not token:
            token = self.get_valid_token()

        if not token and not self.cookies:
            logger.error("No valid token or cookies available to fetch trading key")
            return None

        for attempt in range(2):
            try:
                headers = self._build_api_headers(token=token)
                response = requests.get(
                    WEBSOCKET_KEY_URL,
                    headers=headers,
                    timeout=10,
                )

                if response.status_code == 401:
                    if attempt == 0 and self.cookies:
                        logger.info("Trading key returned 401; attempting cookie refresh...")
                        refreshed = self.refresh_from_cookies(force_rotate=True, stale_token=token)
                        if refreshed.get('success'):
                            token = self.token
                            continue
                    logger.error("Token expired while fetching trading key")
                    self.mark_token_invalid()
                    return None

                response.raise_for_status()
                data = response.json()

                trading_key = data.get('data', {}).get('key')
                if trading_key:
                    logger.info("Successfully fetched trading key")
                    return trading_key
                logger.error("Trading key not found in response")
                return None

            except Exception as e:
                logger.error("Failed to fetch trading key: %s", e)
                return None

        return None

    def set_token(self, token: str, cookies: str = None) -> Dict[str, Any]:
        """Set a new Bearer token and optionally session cookies."""
        try:
            cleaned = token.strip()
            if cleaned.lower().startswith('bearer '):
                cleaned = cleaned[7:].strip()
            payload = self.decode_token(cleaned)

            self.token = cleaned
            self.exp = payload.get('exp')
            self.issued_at = datetime.now()

            if cookies:
                cleaned_cookies = sanitize_cookie_string(cookies)
                if cleaned_cookies:
                    self.cookies = cleaned_cookies
                    logger.info("Cookies saved for session refresh and WebSocket authentication")

            self._save_token()

            return {
                'success': True,
                'message': 'Token set successfully' + (' (with cookies)' if cookies else ''),
                'expires_at': datetime.fromtimestamp(self.exp).isoformat() if self.exp else None,
            }
        except Exception as e:
            return {
                'success': False,
                'error': f'Invalid token: {str(e)}',
            }

    def set_session(
        self,
        token: Optional[str] = None,
        cookies: Optional[str] = None,
        raw_input: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Unified entry point for setting auth from any input:
          - raw_input: DevTools "Copy as cURL", raw Cookie header, or raw JWT
          - cookies only: bootstraps JWT automatically via /auth/v1/session or /login/refresh
          - token (+ optional cookies): validates and saves directly
        """
        extracted_token = None
        extracted_cookies = None
        if raw_input:
            extracted = extract_auth_from_input(raw_input)
            extracted_token = extracted.get('token')
            extracted_cookies = extracted.get('cookies')

        final_token = (token or '').strip() or extracted_token
        final_cookies = (cookies or '').strip() or extracted_cookies

        # Also support pasting a cURL or Cookie string directly into the token field
        if final_token and not _looks_like_jwt(final_token):
            fallback = extract_auth_from_input(final_token)
            if fallback.get('token') or fallback.get('cookies'):
                final_token = fallback.get('token')
                final_cookies = final_cookies or fallback.get('cookies')

        # Also support pasting a cURL string into the cookies field
        if final_cookies and final_cookies.lstrip().lower().startswith('curl '):
            parsed_curl = extract_auth_from_input(final_cookies)
            final_cookies = parsed_curl.get('cookies')
            final_token = final_token or parsed_curl.get('token')

        if final_token:
            return self.set_token(final_token, final_cookies)

        if final_cookies:
            result = self.refresh_from_cookies(force_rotate=False, cookies_override=final_cookies)
            if result.get('success'):
                return result
            return {
                'success': False,
                'error': result.get('error', 'Failed to authenticate session with provided cookies'),
            }

        return {
            'success': False,
            'error': 'Please provide a Cookie header, Copy as cURL snippet, or Bearer token.',
        }

    def get_cookies(self) -> Optional[str]:
        """Get stored cookies for API / WebSocket authentication."""
        return self.cookies

    def get_valid_token(self, auto_refresh: bool = True) -> Optional[str]:
        """
        Get a valid Bearer JWT.
        If expired or within TOKEN_REFRESH_BUFFER_SECONDS of expiry and session
        cookies are stored, automatically refreshes via Stockbit's cookie endpoints.
        """
        needs_refresh = (
            not self.token
            or self.is_expired()
            or (
                self.exp is not None
                and self.get_time_until_expiry() is not None
                and self.get_time_until_expiry() <= TOKEN_REFRESH_BUFFER_SECONDS
            )
        )

        if needs_refresh and auto_refresh and self.cookies:
            refreshed = self.refresh_from_cookies(force_rotate=bool(self.token and not self.is_expired()))
            if refreshed.get('success') and self.token and not self.is_expired():
                return self.token

        if not self.token or self.is_expired():
            return None

        return self.token

    def is_expired(self) -> bool:
        """Check if token is expired."""
        if not self.exp:
            return False
        current_time = int(datetime.now().timestamp())
        return current_time >= self.exp

    def get_time_until_expiry(self) -> Optional[int]:
        """Get seconds until token expires."""
        if not self.exp:
            return None
        current_time = int(datetime.now().timestamp())
        return max(0, self.exp - current_time)

    def mark_token_invalid(self):
        """Mark token as invalid (preserves stored cookies for refresh attempts)."""
        self.token = None
        self.exp = None
        self.issued_at = None
        self._save_token()

    def get_status(self) -> Dict[str, Any]:
        """Get token and cookie-session status info."""
        has_cookies = bool(self.cookies and self.cookies.strip())
        base_meta = {
            'has_cookies': has_cookies,
            'can_auto_refresh': has_cookies,
            'auth_mode': 'cookie-only' if has_cookies else 'bearer-only',
            'cookies': self.cookies,
            'refresh_expires_at': (
                datetime.fromtimestamp(self.refresh_exp).isoformat()
                if self.refresh_exp else None
            ),
        }

        if not self.token:
            return {
                'has_token': False,
                'valid': False,
                'message': (
                    'No active token. Cookies are saved — click Refresh Session to renew.'
                    if has_cookies
                    else 'No session set. Paste your Stockbit Copy-as-cURL or Cookie header.'
                ),
                **base_meta,
            }

        if self.is_expired():
            return {
                'has_token': True,
                'valid': False,
                'expired': True,
                'message': (
                    'Access token expired. Click Refresh Session (or it will auto-refresh on next request).'
                    if has_cookies
                    else 'Token expired. Please paste a new Cookie / cURL or Bearer token.'
                ),
                **base_meta,
            }

        time_left = self.get_time_until_expiry()
        return {
            'has_token': True,
            'valid': True,
            'expired': False,
            'time_until_expiry': time_left,
            'expires_at': datetime.fromtimestamp(self.exp).isoformat() if self.exp else None,
            'message': f'Token valid for {time_left // 60} minutes' if time_left else 'Token is valid',
            'token': self.token,
            **base_meta,
        }
