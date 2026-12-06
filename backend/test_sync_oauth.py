"""backend/sync/oauth.py: consent URL, state, code exchange and revoke (ports of pulse's oauth.test.ts cases)."""
import base64
import json
from urllib.parse import parse_qs, urlparse

import pytest

from sync.oauth import (LOGIN_SCOPES, SCOPES, Google, GoogleError, auth_url, consume_state, create_state,
                        exchange_code, has_grant, revoke_grant, save_login_grant)
from sync_testing import NOW_MS, FakeGoogle, json_response

GOOGLE = Google('cid', 'csecret')


def id_token(**claims):
    payload = base64.urlsafe_b64encode(json.dumps({'aud': 'cid', 'email': 'Me@Example.test', 'email_verified': True,
                                                   **claims}).encode()).rstrip(b'=').decode()
    return f'e30.{payload}.sig'


@pytest.fixture
def key(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv('HEALTH_CREDENTIAL_KEY', Fernet.generate_key().decode())


@pytest.fixture
def user(pg):
    return pg.execute("INSERT INTO users (google_health_user_id) VALUES ('h-1') RETURNING user_id").fetchone()[0]


def test_auth_url_asks_for_offline_access_the_prompt_and_every_scope():
    query = parse_qs(urlparse(auth_url('cid', 'https://app.example/api/auth/callback', 's', 'consent')).query)
    assert query['access_type'] == ['offline'] and query['prompt'] == ['consent'] and query['response_type'] == ['code']
    assert query['scope'][0].split() == [*LOGIN_SCOPES, *SCOPES] and len(SCOPES) == 8 and not any("writeonly" in s for s in SCOPES)


def test_state_is_random_single_use_user_bound_and_expires():
    a, b = create_state(1, NOW_MS), create_state(1, NOW_MS)
    assert a != b
    assert consume_state(a, 1, NOW_MS) is True and consume_state(a, 1, NOW_MS) is False
    assert consume_state(b, 2, NOW_MS) is False and consume_state(b, 1, NOW_MS) is False
    c = create_state(1, NOW_MS)
    assert consume_state(c, 1, NOW_MS + 10 * 60_000) is False
    assert consume_state(None, 1) is False and consume_state('', 1) is False and consume_state('unknown', 1) is False


def test_exchange_code_stores_the_grant_and_returns_the_lowercased_account(pg, key, user):
    fake = FakeGoogle()
    fake.token = lambda r: json_response({'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600,
                                          'id_token': id_token(picture='https://p/x.png', name=' Me ')})
    fake.api = lambda r: json_response({'healthUserId': 'h-1'})
    account = exchange_code(pg, user, GOOGLE, 'https://app/cb', 'code', http=fake.client(), now=lambda: NOW_MS)
    assert account == {'email': 'me@example.test', 'picture': 'https://p/x.png', 'name': 'Me'}
    assert has_grant(pg, user)
    assert b'code=code' in fake.calls[0].content and b'grant_type=authorization_code' in fake.calls[0].content


@pytest.mark.parametrize('claims, code', [({'email_verified': False}, 'email_unverified'), ({'aud': 'other'}, 'no_id_token')])
def test_exchange_code_refuses_unverified_or_foreign_id_tokens_storing_nothing(pg, key, user, claims, code):
    fake = FakeGoogle()
    fake.token = lambda r: json_response({'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600,
                                          'id_token': id_token(**claims)})
    with pytest.raises(GoogleError, match=code):
        exchange_code(pg, user, GOOGLE, 'https://app/cb', 'code', http=fake.client())
    assert not has_grant(pg, user)


def test_an_account_without_google_health_is_refused_and_a_rejected_code_shows_only_its_code(pg, key, user):
    fake = FakeGoogle()
    fake.token = lambda r: json_response({'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600,
                                          'id_token': id_token()})
    fake.api = lambda r: json_response({'error': {'status': 'FAILED_PRECONDITION',
                                                  'details': [{'reason': 'ACCOUNT_NOT_LINKED'}]}}, 400)
    with pytest.raises(GoogleError, match='account_not_linked'):
        exchange_code(pg, user, GOOGLE, 'https://app/cb', 'code', http=fake.client())
    fake.token = lambda r: json_response({'error': 'invalid_grant', 'error_description': 'code was secret-123'}, 400)
    with pytest.raises(GoogleError) as err:
        exchange_code(pg, user, GOOGLE, 'https://app/cb', 'code', http=fake.client())
    assert str(err.value) == '[google] token exchange: invalid_grant (HTTP 400)'
    fake.token = lambda r: json_response('not json at all', 502)
    with pytest.raises(GoogleError, match='http_502'):
        exchange_code(pg, user, GOOGLE, 'https://app/cb', 'code', http=fake.client())
    assert not has_grant(pg, user)


def test_revoke_forgets_the_grant_unless_google_fails(pg, key):
    user = save_login_grant(pg, 'h-2', {'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600})
    fake = FakeGoogle()
    fake.token = lambda r: json_response({}, 503)
    with pytest.raises(GoogleError, match='http_503'):
        revoke_grant(pg, user, http=fake.client())
    assert has_grant(pg, user)
    fake.token = lambda r: json_response({'error': 'invalid_token'}, 400)  # already invalid: the goal anyway
    revoke_grant(pg, user, http=fake.client())
    assert not has_grant(pg, user) and b'token=rt' in fake.calls[-1].content
