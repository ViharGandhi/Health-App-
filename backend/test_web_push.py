"""web_push.py: RFC 8291 encryption (the RFC's worked example), the RFC 8292 VAPID token, the push-service
allow-list, key generation into a temporary .env, and sending (claim once a day, 404/410 drops, quiet without a
subscription). No network: a fake HTTP client records the requests."""
import json

import pytest

import web_push

# RFC 8291 section 5 (https://www.rfc-editor.org/rfc/rfc8291#section-5).
RFC_PLAINTEXT = b'When I grow up, I want to be a watermelon'
RFC_P256DH = 'BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4'
RFC_AUTH = 'BTBZMqHH6r4Tts7J_aSIgg'
RFC_SALT = 'DGv6ra1nlYgDCS1FRnbzlw'
RFC_SENDER_PRIVATE = 'yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'
RFC_BODY = ('DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6P'
            'Bru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN')

FCM = 'https://fcm.googleapis.com/fcm/send/abc123'


def test_encrypt_matches_the_rfc_8291_example():
    body = web_push.encrypt(RFC_PLAINTEXT, RFC_P256DH, RFC_AUTH, salt=web_push.unb64u(RFC_SALT),
                            sender_private=web_push.unb64u(RFC_SENDER_PRIVATE))
    assert web_push.b64u(body) == RFC_BODY


def test_encrypt_round_trips_with_fresh_keys():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    receiver = ec.generate_private_key(ec.SECP256R1())
    ua_public = web_push._public_bytes(receiver)
    auth = b'0123456789abcdef'
    body = web_push.encrypt(b'{"title":"x"}', web_push.b64u(ua_public), web_push.b64u(auth))
    salt, rs, idlen = body[:16], int.from_bytes(body[16:20], 'big'), body[20]
    sender = body[21:21 + idlen]
    assert rs == 4096 and idlen == 65
    shared = receiver.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender))
    ikm = web_push._hkdf(auth, shared, b'WebPush: info\x00' + ua_public + sender, 32)
    cek = web_push._hkdf(salt, ikm, b'Content-Encoding: aes128gcm\x00', 16)
    nonce = web_push._hkdf(salt, ikm, b'Content-Encoding: nonce\x00', 12)
    assert AESGCM(cek).decrypt(nonce, body[21 + idlen:], None) == b'{"title":"x"}\x02'


def test_keys_are_generated_once_into_the_env_file(tmp_path):
    import os
    web_push.ensure_vapid_keys()
    written = (tmp_path / '.env').read_text()
    assert written.count('VAPID_PUBLIC_KEY=') == 1 and written.count('VAPID_PRIVATE_KEY=') == 1
    public = os.environ['VAPID_PUBLIC_KEY']
    assert len(web_push.unb64u(public)) == 65 and web_push.public_key() == public
    web_push.ensure_vapid_keys()
    assert (tmp_path / '.env').read_text() == written


def test_vapid_token_is_a_valid_es256_jwt_for_the_push_service(monkeypatch):
    import os
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    monkeypatch.setenv('VAPID_SUBJECT', 'mailto:ops@example.org')
    header = web_push.vapid_authorization(FCM, now=1_000_000)
    token, key = header.removeprefix('vapid t=').split(', k=')
    assert key == os.environ['VAPID_PUBLIC_KEY']
    head, claims, signature = token.split('.')
    assert json.loads(web_push.unb64u(head)) == {'typ': 'JWT', 'alg': 'ES256'}
    assert json.loads(web_push.unb64u(claims)) == {'aud': 'https://fcm.googleapis.com', 'exp': 1_000_000 + 12 * 3600,
                                                   'sub': 'mailto:ops@example.org'}
    raw = web_push.unb64u(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big'))
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), web_push.unb64u(key))
    public.verify(der, f'{head}.{claims}'.encode(), ec.ECDSA(hashes.SHA256()))  # raises when invalid


@pytest.mark.parametrize('endpoint, ok', [
    (FCM, True),
    ('https://updates.push.services.mozilla.com/wpush/v2/x', True),
    ('https://web.push.apple.com/QGx', True),
    ('https://db5p.notify.windows.com/w/?token=x', True),
    ('http://fcm.googleapis.com/fcm/send/x', False),
    ('https://evil.example.com/fcm.googleapis.com', False),
    ('https://fcm.googleapis.com.evil.example.com/x', False),
    ('https://localhost/x', False),
    ('https://169.254.169.254/latest', False),
    ('https://fcm.googleapis.com/' + 'x' * 2048, False),
])
def test_the_push_service_allow_list(endpoint, ok):
    assert web_push.valid_endpoint(endpoint) is ok


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class FakeHttp:
    def __init__(self, statuses=None):
        self.statuses, self.posts = statuses or {}, []

    def post(self, url, content, timeout, headers):
        self.posts.append({'url': url, 'content': content, 'headers': headers})
        return FakeResponse(self.statuses.get(url, 201))


def receiver_keys():
    from cryptography.hazmat.primitives.asymmetric import ec
    receiver = ec.generate_private_key(ec.SECP256R1())
    return web_push.b64u(web_push._public_bytes(receiver)), web_push.b64u(b'0123456789abcdef')


def new_user(pg, identity='push-1'):
    return pg.execute('INSERT INTO users (google_health_user_id, time_zone) VALUES (%s, %s) RETURNING user_id',
                      (identity, 'UTC')).fetchone()[0]


def test_notify_claims_once_per_day_and_drops_gone_subscriptions(pg):
    from datetime import date
    user = new_user(pg)
    gone = 'https://fcm.googleapis.com/fcm/send/gone'
    for endpoint in (FCM, gone):
        web_push.save_subscription(pg, user, endpoint, *receiver_keys())
    http = FakeHttp({gone: 410})
    payload = {'title': 'Recovery ready', 'body': 'x', 'url': '/recovery', 'tag': 'recovery'}
    assert web_push.notify(pg, user, 'recovery', date(2026, 12, 7), payload, http) is True
    assert sorted(p['url'] for p in http.posts) == [FCM, gone]
    headers = http.posts[0]['headers']
    assert headers['TTL'] == '21600' and headers['Content-Encoding'] == 'aes128gcm'
    assert headers['Authorization'].startswith('vapid t=')
    assert [s[0] for s in web_push.subscriptions(pg, user)] == [FCM]  # 410: dropped
    # Already claimed for the day: nothing sent again; another day sends.
    assert web_push.notify(pg, user, 'recovery', date(2026, 12, 7), payload, http) is False
    assert len(http.posts) == 2
    assert web_push.notify(pg, user, 'recovery', date(2026, 12, 8), payload, http) is True
    assert len(http.posts) == 3


def test_notify_is_quiet_without_a_subscription_and_claims_nothing(pg):
    from datetime import date
    user = new_user(pg)
    http = FakeHttp()
    assert web_push.notify(pg, user, 'bedtime', date(2026, 12, 7), {'title': 't'}, http) is False
    assert http.posts == []
    assert pg.execute('SELECT count(*) FROM push_log WHERE user_id = %s', (user,)).fetchone()[0] == 0


def test_send_survives_a_failing_push_service(pg):
    user = new_user(pg)
    web_push.save_subscription(pg, user, FCM, *receiver_keys())

    class Broken:
        def post(self, *a, **kw):
            raise OSError('down')
    assert web_push.send(pg, user, {'title': 't'}, Broken()) == 0
    assert web_push.send(pg, user, {'title': 't'}, FakeHttp({FCM: 500})) == 0
    assert len(web_push.subscriptions(pg, user)) == 1  # only 404 / 410 drop it


def test_an_endpoint_moves_to_whoever_subscribes_it_last(pg):
    a, b = new_user(pg, 'push-a'), new_user(pg, 'push-b')
    keys = receiver_keys()
    web_push.save_subscription(pg, a, FCM, *keys)
    web_push.save_subscription(pg, b, FCM, *keys)
    assert web_push.subscriptions(pg, a) == [] and [s[0] for s in web_push.subscriptions(pg, b)] == [FCM]
    web_push.remove_subscription(pg, a, FCM)  # someone else's endpoint: untouched
    assert len(web_push.subscriptions(pg, b)) == 1
