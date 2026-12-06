"""Google OAuth: consent URL, single-use state, code exchange and access-token refresh.

Ported from pulse src/server/sources/google/oauth.ts (https://github.com/adityaongit/pulse,
PolyForm Noncommercial 1.0.0). Pulse's note: "Pattern from Hælan's api/oauth.ts and
api/tokens.ts (AGPL-3.0)."

Hygiene rule: errors and logs carry a status and a short code only, never a token or a response
body. json.loads's own error quotes the input, so bodies are parsed through parse_json.

Ojas changes (storage only): the grant lives in our 0001 `oauth_tokens` row with the tokens
Fernet-encrypted as the SQLite store already does (HEALTH_CREDENTIAL_KEY, key_id = first 16 hex
of its sha256); the Google account's email and name live on `users`. `save_login_grant` is the
entry point for our existing Google sign-in (auth.py), which does its own PKCE code exchange.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time as _time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import httpx

AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
REVOKE_URL = 'https://oauth2.googleapis.com/revoke'
IDENTITY_URL = 'https://health.googleapis.com/v4/users/me/identity'
PROFILE_URL = 'https://health.googleapis.com/v4/users/me/profile'
STATE_TTL_MS = 10 * 60_000
EXPIRY_MARGIN_S = 60
FETCH_TIMEOUT_MS = 30_000

# Every read scope the API has, so one consent covers all data. Nutrition has no read-only scope:
# `nutrition.writeonly` is the only one that lets dataPoints.list return food and hydration logs.
# Writes (create, batchDelete) happen only for what the owner logs in Pulse (pulse's actions/log.ts).
SCOPES = [f'https://www.googleapis.com/auth/googlehealth.{s}' for s in (
    # Read: every screen and score. settings.readonly is what users.pairedDevices.list needs (the "no Fitbit device" check).
    'activity_and_fitness.readonly',
    'health_metrics_and_measurements.readonly',
    'sleep.readonly',
    'ecg.readonly',
    'irn.readonly',
    'nutrition.readonly',
    'profile.readonly',
    'settings.readonly',
    # Ojas change: pulse's five write scopes (nutrition, health_metrics_and_measurements, mindfulness,
    # logged_symptoms, reproductive_health .writeonly) serve only its Journal › Log, which is not ported,
    # so they are not requested. Food and hydration logs therefore do not sync. Restore them with that feature.
)]

# The ID token's verified email names the connected Google account in Settings (and detects a switch).
# `profile` adds the photo (`picture`) to the ID token, for the avatar.
LOGIN_SCOPES = ['openid', 'email', 'profile']


class GoogleError(Exception):
    """`code` is ours (`auth_revoked`, `not_connected`, `http_503`, ...) or Google's own error code
    (`invalid_grant`, `INVALID_ARGUMENT`). Safe to store in `sync_state.last_error` and to log."""

    def __init__(self, code: str, status: Optional[int] = None, where: Optional[str] = None):
        self.code = code
        self.status = status
        prefix = f'{where}: ' if where else ''
        suffix = f' (HTTP {status})' if status else ''
        super().__init__(f'[google] {prefix}{code}{suffix}')

    @property
    def message(self) -> str:
        return str(self)


@dataclass(frozen=True)
class Google:
    client_id: str
    client_secret: str


Http = httpx.Client
Now = Callable[[], float]  # milliseconds, like Date.now


def _now_ms() -> float:
    return _time.time() * 1000


@contextmanager
def _http_for(http: Optional[Http]):
    """The caller's client, else a client of our own that is closed afterwards."""
    if http is not None:
        yield http
        return
    with httpx.Client() as own:
        yield own


def parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None


def error_code(body: Any) -> Optional[str]:
    """Google's error code from a token-endpoint (`{error: "invalid_grant"}`) or API (`{error: {status, details}}`) body."""
    e = body.get('error') if isinstance(body, dict) else None
    inner = e if isinstance(e, dict) else {}
    details, status = inner.get('details'), inner.get('status')
    reason = None
    if isinstance(details, list):
        found = next((d for d in details if isinstance(d, dict) and d.get('reason')), None)
        reason = found.get('reason') if found is not None else None
    code = e if isinstance(e, str) else (reason if reason is not None else status)
    # Only enum-shaped codes: a free-text field must never reach a log.
    return code if isinstance(code, str) and re.fullmatch(r'[A-Za-z_]{1,64}', code) else None


# --- State ----------------------------------------------------------------------------------------
# Our sign-in (auth.py) keeps its state in a signed cookie with PKCE; these are pulse's in-memory
# equivalents, kept for a future /oauth/start flow.

_states: dict[str, tuple[int, float]] = {}
_states_lock = threading.Lock()


def create_state(user_id: int, now: Optional[float] = None) -> str:
    """A random state for the user starting the consent, valid once for 10 minutes. Held in memory:
    a restart mid-consent just means consenting again."""
    t = _now_ms() if now is None else now
    with _states_lock:
        for s, (_, expires) in list(_states.items()):
            if expires <= t:
                del _states[s]
        state = secrets.token_urlsafe(32)
        _states[state] = (user_id, t + STATE_TTL_MS)
    return state


def consume_state(state: Optional[str], user_id: int, now: Optional[float] = None) -> bool:
    """True once for a state create_state issued under 10 minutes ago to this same user; false for missing,
    unknown, reused, expired, or another user's (which would link someone else's Google account: login CSRF)."""
    if not state:
        return False
    t = _now_ms() if now is None else now
    with _states_lock:
        entry = _states.pop(state, None)
    return entry is not None and entry[1] > t and entry[0] == user_id


def auth_url(client_id: str, redirect_uri: str, state: str, prompt: str) -> str:
    """`consent` the first time and whenever the stored grant is unusable: only a consent screen returns a
    refresh token. A returning owner with a working grant just picks the account."""
    return AUTH_URL + '?' + urlencode({
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': ' '.join([*LOGIN_SCOPES, *SCOPES]),
        # offline + consent is what returns a refresh token. Without prompt=consent, a second grant to
        # the same client (localhost, then production) returns an access token only.
        'access_type': 'offline',
        'prompt': prompt,
        'state': state,
    })


@dataclass(frozen=True)
class TokenResult:
    ok: bool
    status: int
    code: Optional[str] = None
    access_token: Optional[str] = None
    expires_in: Optional[float] = None
    refresh_token: Optional[str] = None
    scope: Optional[str] = None
    id_token: Optional[str] = None


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def token_result(status: int, body: Any, where: str) -> TokenResult:
    """A token endpoint's 200 body as a TokenResult; a body without a token is an error."""
    body = body if isinstance(body, dict) else {}
    if not isinstance(body.get('access_token'), str) or not _is_number(body.get('expires_in')):
        raise GoogleError('bad_token_response', status, where)
    refresh = body.get('refresh_token')
    return TokenResult(
        ok=True, status=status, access_token=body['access_token'], expires_in=body['expires_in'],
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        scope=body['scope'] if isinstance(body.get('scope'), str) else None,
        id_token=body['id_token'] if isinstance(body.get('id_token'), str) else None,
    )


def _token_request(http: Http, params: dict, where: str) -> TokenResult:
    res = http.post(TOKEN_URL, data=params, headers={'content-type': 'application/x-www-form-urlencoded'},
                    timeout=FETCH_TIMEOUT_MS / 1000)
    body = parse_json(res.text)
    if not res.is_success:
        return TokenResult(ok=False, status=res.status_code, code=error_code(body) or f'http_{res.status_code}')
    return token_result(res.status_code, body, where)


# --- Token storage (Ojas: encrypted 0001 columns) ---------------------------------------------------

ENV_FILE = Path(__file__).resolve().parent.parent / '.env'


def ensure_credential_key(env_file: Path = ENV_FILE) -> None:
    """HEALTH_CREDENTIAL_KEY for token encryption, generated once and appended to backend/.env when missing
    (as migrate_health_database.py does), so setup stays "paste the Google client id and secret and go"."""
    if os.getenv('HEALTH_CREDENTIAL_KEY'):
        return
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    with env_file.open('a', encoding='utf-8') as env:
        env.write('\nHEALTH_CREDENTIAL_KEY=' + key + '\n')
    os.environ['HEALTH_CREDENTIAL_KEY'] = key


def _cipher():
    """The Fernet cipher and key id health_database.py uses for provider credentials."""
    key = os.getenv('HEALTH_CREDENTIAL_KEY')
    if not key:
        raise GoogleError('token_key_missing')
    from cryptography.fernet import Fernet
    return Fernet(key.encode()), hashlib.sha256(key.encode()).hexdigest()[:16]


def _encrypt(value: Optional[str]) -> Optional[bytes]:
    cipher, _ = _cipher()
    return cipher.encrypt(value.encode()) if value else None


def _decrypt(value: Optional[bytes], key_id: str) -> Optional[str]:
    cipher, current = _cipher()
    if key_id != current:
        raise GoogleError('token_key_mismatch')
    from cryptography.fernet import InvalidToken
    try:
        return cipher.decrypt(bytes(value)).decode() if value else None
    except InvalidToken:
        raise GoogleError('token_key_mismatch') from None


def _store_tokens(db, where: str, write: Callable[[], Any]) -> None:
    """Runs a write that binds tokens. A failed query's error message can carry its params, so it never escapes."""
    try:
        with db.transaction():
            write()
    except GoogleError:
        raise
    except Exception:
        raise GoogleError('token_store_failed', None, where) from None


def _row(db, user_id: int):
    return db.execute(
        'SELECT access_token_enc, refresh_token_enc, key_id, extract(epoch FROM access_expires_at)::bigint, '
        'scopes, revoked_at FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone()


def has_grant(db, user_id: int) -> bool:
    """True when a grant is stored and not revoked: sign-in can skip the consent screen."""
    row = db.execute('SELECT revoked_at FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone()
    return row is not None and row[0] is None


def missing_scopes(db, user_id: int) -> list[str]:
    """The scopes in SCOPES the stored grant lacks (empty with no grant: that is "not connected", not "missing").
    A grant made before a scope was added keeps working for the rest; only a new consent adds it."""
    row = db.execute('SELECT scopes FROM oauth_tokens WHERE user_id = %s', (user_id,)).fetchone()
    if row is None:
        return []
    granted = set(row[0] or [])
    return [s for s in SCOPES if s not in granted]


def _verified_account(id_token: Optional[str], client_id: str) -> dict:
    """The verified email in an ID token. The token came straight from Google's token endpoint over TLS,
    so per OpenID Connect Core 3.1.3.7 its signature needn't be checked; audience still is."""
    try:
        payload = (id_token or '').split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            raise ValueError
    except (IndexError, ValueError, TypeError):
        raise GoogleError('no_id_token') from None
    aud = claims.get('aud') if isinstance(claims.get('aud'), list) else [claims.get('aud')]
    if client_id not in aud or not isinstance(claims.get('email'), str):
        raise GoogleError('no_id_token')
    if claims.get('email_verified') is not True:
        raise GoogleError('email_unverified')
    picture = claims.get('picture')
    name = claims.get('name')
    return {
        'email': claims['email'].lower(),
        'picture': picture if isinstance(picture, str) and picture.startswith('https://') else None,
        'name': name.strip()[:100] if isinstance(name, str) and name.strip() else None,
    }


def save_grant(db, user_id: int, r: TokenResult, account: Optional[dict] = None, now: Now = _now_ms) -> None:
    """Stores a token exchange's grant in the user's `oauth_tokens` row, clearing any revocation.
    - Without a refresh token (no consent screen), only the access token of a still-working grant is
      updated. With no such grant it stores nothing and raises `auth_revoked`: accepting it would give
      a connection that syncs for an hour and then stops."""
    t = int(now() // 1000)
    if account is not None:
        # Ojas: pulse keeps the account's email and name on its token row; ours are on users.
        db.execute('UPDATE users SET email = %s, display_name = COALESCE(%s, display_name) WHERE user_id = %s',
                   (account.get('email'), account.get('name'), user_id))
    _, key_id = _cipher()
    if not r.refresh_token:
        if not has_grant(db, user_id):
            raise GoogleError('auth_revoked', r.status,
                              "token exchange returned no refresh_token; revoke the app's access in your Google account and connect again")
        _store_tokens(db, 'token exchange', lambda: db.execute(
            'UPDATE oauth_tokens SET access_token_enc = %s, key_id = %s, access_expires_at = to_timestamp(%s), '
            'updated_at = to_timestamp(%s) WHERE user_id = %s',
            (_encrypt(r.access_token), key_id, t + r.expires_in, t, user_id)))
        return
    scopes = r.scope.split() if r.scope else list(SCOPES)
    _store_tokens(db, 'token exchange', lambda: db.execute(
        'INSERT INTO oauth_tokens (user_id, access_token_enc, refresh_token_enc, key_id, access_expires_at, scopes, '
        'revoked_at, updated_at) VALUES (%s, %s, %s, %s, to_timestamp(%s), %s, NULL, to_timestamp(%s)) '
        'ON CONFLICT (user_id) DO UPDATE SET access_token_enc = excluded.access_token_enc, '
        'refresh_token_enc = excluded.refresh_token_enc, key_id = excluded.key_id, '
        'access_expires_at = excluded.access_expires_at, scopes = excluded.scopes, revoked_at = NULL, '
        'updated_at = excluded.updated_at',
        (user_id, _encrypt(r.access_token), _encrypt(r.refresh_token), key_id, t + r.expires_in, scopes, t)))


def exchange_code(db, user_id: int, google: Google, redirect_uri: str, code: str,
                  http: Optional[Http] = None, now: Now = _now_ms) -> dict:
    """Exchanges an authorization code and stores the grant in the user's `oauth_tokens` row, clearing any
    revocation. Returns the Google account's email, photo and name."""
    with _http_for(http) as http:
        return _exchange_code(db, user_id, google, redirect_uri, code, http, now)


def _exchange_code(db, user_id: int, google: Google, redirect_uri: str, code: str, http: Http, now: Now) -> dict:
    r = _token_request(http, {
        'code': code,
        'client_id': google.client_id,
        'client_secret': google.client_secret,
        'redirect_uri': redirect_uri,
        'grant_type': 'authorization_code',
    }, 'token exchange')
    if not r.ok:
        raise GoogleError(r.code, r.status, 'token exchange')
    account = _verified_account(r.id_token, google.client_id)
    # Before storing anything: an account without Google Health would connect and then sync nothing.
    require_health_profile(http, r.access_token)
    save_grant(db, user_id, r, account, now)
    return account


def require_health_profile(http: Http, access_token: str) -> None:
    """Raises `account_not_linked` when the Google account has no Google Health profile (never set up, or a
    Fitbit account not yet moved to Google). Any other answer passes: a 5xx must not block sign-in, and the
    sync reports it."""
    res = http.get(IDENTITY_URL, headers={'authorization': f'Bearer {access_token}'}, timeout=FETCH_TIMEOUT_MS / 1000)
    if res.is_success:
        return
    if error_code(parse_json(res.text)) == 'ACCOUNT_NOT_LINKED':
        raise GoogleError('account_not_linked', res.status_code, 'identity')


def google_age(db, user_id: int, google: Google, http: Optional[Http] = None, now: Now = _now_ms) -> Optional[int]:
    """The age Google Health holds for the account, in whole years, or None. Best effort: any failure is None."""
    try:
        with _http_for(http) as http:
            token = get_access_token(db, user_id, google, http=http, now=now)
            res = http.get(PROFILE_URL, headers={'authorization': f'Bearer {token}'}, timeout=5)
        if not res.is_success:
            return None
        body = parse_json(res.text)
        age = body.get('age') if isinstance(body, dict) else None
        return age if _is_number(age) and 13 <= age <= 100 else None
    except Exception:  # noqa: BLE001 - best effort
        return None


def revoke_grant(db, user_id: int, http: Optional[Http] = None) -> None:
    """Disconnect: revokes the grant at Google, then forgets it. The stored data stays. Google answering 400
    means the token was already invalid, which is the goal anyway; a network failure raises and keeps the
    row, so it can be retried."""
    row = _row(db, user_id)
    if row is None:
        return
    with _http_for(http) as http:
        res = http.post(REVOKE_URL, data={'token': _decrypt(row[1], row[2]) or ''},
                        headers={'content-type': 'application/x-www-form-urlencoded'}, timeout=FETCH_TIMEOUT_MS / 1000)
    if not res.is_success and res.status_code != 400:
        raise GoogleError(f'http_{res.status_code}', res.status_code, 'revoke')
    db.execute('DELETE FROM oauth_tokens WHERE user_id = %s', (user_id,))


def mark_revoked(db, user_id: int, now: Optional[float] = None) -> None:
    t = int((_now_ms() if now is None else now) // 1000)
    db.execute('UPDATE oauth_tokens SET revoked_at = to_timestamp(%s), updated_at = to_timestamp(%s) WHERE user_id = %s',
               (t, t, user_id))


def get_access_token(db, user_id: int, google: Google, http: Optional[Http] = None, now: Now = _now_ms,
                     force: bool = False) -> str:
    """The stored access token, refreshed when it expires within a minute or when `force` is set (after a 401).
    Raises `not_connected` with no grant, and `auth_revoked` once revoked; `invalid_grant` on refresh marks it revoked."""
    row = _row(db, user_id)
    if row is None:
        raise GoogleError('not_connected')
    access_enc, refresh_enc, key_id, expires_at, scopes, revoked_at = row
    if revoked_at is not None:
        raise GoogleError('auth_revoked')
    t = int(now() // 1000)
    if not force and expires_at > t + EXPIRY_MARGIN_S:
        return _decrypt(access_enc, key_id)

    refresh = _decrypt(refresh_enc, key_id)
    if not refresh:
        # Ojas: 0001 allows a grant without a refresh token (pulse's column is NOT NULL).
        raise GoogleError('no_refresh_token', None, 'token refresh')
    with _http_for(http) as client:
        r = _token_request(client, {
            'client_id': google.client_id,
            'client_secret': google.client_secret,
            'refresh_token': refresh,
            'grant_type': 'refresh_token',
        }, 'token refresh')
    if not r.ok:
        # Only invalid_grant means reconnect. A 5xx is Google having a bad day, not a revocation.
        if r.code == 'invalid_grant':
            mark_revoked(db, user_id, now())
            raise GoogleError('auth_revoked', r.status, 'token refresh')
        raise GoogleError(r.code, r.status, 'token refresh')
    _store_tokens(db, 'token refresh', lambda: db.execute(
        'UPDATE oauth_tokens SET access_token_enc = %s, access_expires_at = to_timestamp(%s), refresh_token_enc = %s, '
        'scopes = %s, updated_at = to_timestamp(%s) WHERE user_id = %s',
        (_encrypt(r.access_token), t + r.expires_in, _encrypt(r.refresh_token or refresh),
         r.scope.split() if r.scope else scopes, t, user_id)))
    return r.access_token


# --- Our sign-in (Ojas addition) --------------------------------------------------------------------

def default_time_zone() -> str:
    """The zone a new user's days start in until a profile says otherwise: USER_TIMEZONE, else
    AWAKE_HR_TIMEZONE (the zone the app already collects awake heart rate in), else UTC."""
    from zoneinfo import ZoneInfo
    for name in (os.getenv('USER_TIMEZONE'), os.getenv('AWAKE_HR_TIMEZONE')):
        if name:
            try:
                ZoneInfo(name)
                return name
            except (ValueError, KeyError, OSError):
                continue
    return 'UTC'


def ensure_user(db, health_user_id: str, email: Optional[str] = None, name: Optional[str] = None) -> int:
    """The users row for a Google Health identity (created with the default zone on first sign-in)."""
    return db.execute(
        'INSERT INTO users (google_health_user_id, email, display_name, time_zone) VALUES (%s, %s, %s, %s) '
        'ON CONFLICT (google_health_user_id) DO UPDATE SET email = COALESCE(excluded.email, users.email), '
        'display_name = COALESCE(excluded.display_name, users.display_name) RETURNING user_id',
        (health_user_id, email or None, name or None, default_time_zone())).fetchone()[0]


def save_login_grant(db, health_user_id: str, tokens: dict, email: Optional[str] = None,
                     name: Optional[str] = None, now: Now = _now_ms) -> int:
    """Stores the grant our Google sign-in (auth.py) just received, for the sync worker. Returns the user id."""
    r = token_result(200, tokens, 'token exchange')
    with db.transaction():
        user_id = ensure_user(db, health_user_id, email, name)
        save_grant(db, user_id, r, None, now)
    return user_id


def user_id_for(db, health_user_id: str) -> Optional[int]:
    row = db.execute('SELECT user_id FROM users WHERE google_health_user_id = %s', (health_user_id,)).fetchone()
    return row[0] if row else None


def forget_grant(db, user_id: int) -> None:
    """Our disconnect: forget the stored grant so the worker stops (auth.py does not revoke at Google)."""
    db.execute('DELETE FROM oauth_tokens WHERE user_id = %s', (user_id,))
