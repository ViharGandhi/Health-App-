"""Web Push (RFC 8030) with VAPID (RFC 8292) and aes128gcm message encryption (RFC 8291), for the alerts the sync
worker sends (push_subscriptions, push_log; 0007).

Ported from pulse src/server/push.ts and src/app/push/route.ts (https://github.com/adityaongit/pulse, PolyForm
Noncommercial 1.0.0): subscriptions (one endpoint per browser profile), the push-service allow-list, sending with a
6-hour TTL and a 10-second timeout, dropping subscriptions the service reports gone (404/410), and the once-a-day
claim before sending. pulse uses the web-push package; Ojas encrypts and signs with `cryptography` and posts with
httpx (both already dependencies), checked against RFC 8291's worked example (test_web_push.py).

VAPID keys are generated once and appended to backend/.env (VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY), like
HEALTH_CREDENTIAL_KEY; they are never logged. VAPID_SUBJECT (a mailto: or https: contact for push services) can be
set there; without it the frontend URL is used when it is https, else a placeholder mailto.
Sending never raises: a failed alert must not fail a sync run.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import struct
import time as _time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger('ojas.push')

ENV_FILE = Path(__file__).resolve().parent / '.env'
TTL_S = 6 * 3600
TIMEOUT_S = 10.0
RECORD_SIZE = 4096
JWT_LIFETIME_S = 12 * 3600
# pulse route.ts: only https on a browser push service, so a user can't aim the server at an internal host
# (Chrome/Edge/Opera/Samsung use FCM, Firefox Mozilla, Safari Apple, legacy Edge WNS).
PUSH_HOST = re.compile(r'(^|\.)(fcm\.googleapis\.com|push\.services\.mozilla\.com|push\.apple\.com|notify\.windows\.com)$')


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def valid_endpoint(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    return (len(endpoint) <= 2048 and parts.scheme == 'https' and parts.hostname is not None
            and PUSH_HOST.search(parts.hostname) is not None)


# --- Keys ---------------------------------------------------------------------------------------------

def _public_bytes(private) -> bytes:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def _private_from(raw: bytes):
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.derive_private_key(int.from_bytes(raw, 'big'), ec.SECP256R1())


def ensure_vapid_keys(env_file: Optional[Path] = None) -> None:
    """Generates the VAPID key pair once and appends it to backend/.env when missing."""
    if os.getenv('VAPID_PUBLIC_KEY') and os.getenv('VAPID_PRIVATE_KEY'):
        return
    from cryptography.hazmat.primitives.asymmetric import ec
    private = ec.generate_private_key(ec.SECP256R1())
    raw = private.private_numbers().private_value.to_bytes(32, 'big')
    public = b64u(_public_bytes(private))
    with (env_file or ENV_FILE).open('a', encoding='utf-8') as env:
        env.write(f'\nVAPID_PUBLIC_KEY={public}\nVAPID_PRIVATE_KEY={b64u(raw)}\n')
    os.environ['VAPID_PUBLIC_KEY'], os.environ['VAPID_PRIVATE_KEY'] = public, b64u(raw)


def public_key() -> str:
    ensure_vapid_keys()
    return os.environ['VAPID_PUBLIC_KEY']


def subject() -> str:
    explicit = os.getenv('VAPID_SUBJECT')
    if explicit:
        return explicit
    frontend = os.getenv('FRONTEND_URL', '')
    return frontend if frontend.startswith('https://') else 'mailto:admin@example.com'


# --- RFC 8291 / 8292 --------------------------------------------------------------------------------

def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: str, auth: str, *, salt: Optional[bytes] = None, sender_private: Optional[bytes] = None) -> bytes:
    """RFC 8291 aes128gcm body for one subscription. `salt` and `sender_private` (the ephemeral key) are for tests."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ua_public = unb64u(p256dh)
    auth_secret = unb64u(auth)
    as_private = _private_from(sender_private) if sender_private else ec.generate_private_key(ec.SECP256R1())
    as_public = _public_bytes(as_private)
    shared = as_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public))
    ikm = _hkdf(auth_secret, shared, b'WebPush: info\x00' + ua_public + as_public, 32)
    salt = salt if salt is not None else os.urandom(16)
    cek = _hkdf(salt, ikm, b'Content-Encoding: aes128gcm\x00', 16)
    nonce = _hkdf(salt, ikm, b'Content-Encoding: nonce\x00', 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b'\x02', None)
    return salt + struct.pack('!IB', RECORD_SIZE, len(as_public)) + as_public + ciphertext


def vapid_authorization(endpoint: str, now: Optional[float] = None) -> str:
    """RFC 8292 `vapid t=<ES256 JWT>, k=<public key>` for the endpoint's push service."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    ensure_vapid_keys()
    parts = urlsplit(endpoint)
    claims = {'aud': f'{parts.scheme}://{parts.netloc}', 'exp': int((now or _time.time()) + JWT_LIFETIME_S),
              'sub': subject()}
    signing = (b64u(json.dumps({'typ': 'JWT', 'alg': 'ES256'}, separators=(',', ':')).encode()) + '.'
               + b64u(json.dumps(claims, separators=(',', ':')).encode()))
    der = _private_from(unb64u(os.environ['VAPID_PRIVATE_KEY'])).sign(signing.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    token = signing + '.' + b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))
    return f"vapid t={token}, k={os.environ['VAPID_PUBLIC_KEY']}"


# --- Subscriptions and sending ------------------------------------------------------------------------

def save_subscription(conn, user_id: int, endpoint: str, p256dh: str, auth: str) -> None:
    """One endpoint belongs to one browser profile: subscribing as someone else there moves it to them."""
    with conn.transaction():
        conn.execute('DELETE FROM push_subscriptions WHERE endpoint = %s', (endpoint,))
        conn.execute('INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (%s, %s, %s, %s)',
                     (user_id, endpoint, p256dh, auth))


def remove_subscription(conn, user_id: int, endpoint: str) -> None:
    conn.execute('DELETE FROM push_subscriptions WHERE user_id = %s AND endpoint = %s', (user_id, endpoint))


def subscriptions(conn, user_id: int) -> list[tuple[str, str, str]]:
    return conn.execute('SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = %s ORDER BY endpoint',
                        (user_id,)).fetchall()


def claim(conn, user_id: int, kind: str, day) -> bool:
    """Marks `kind` sent for the user's local `day`; False when it already was (the atomic once-a-day claim).
    pulse: claimed before sending, so a failed send is not retried that day."""
    return conn.execute('INSERT INTO push_log (user_id, kind, day) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING '
                        'RETURNING day', (user_id, kind, day)).fetchone() is not None


def send(conn, user_id: int, payload: dict, http=None) -> int:
    """Sends `payload` ({title, body, url, tag}) to every subscription of the user; returns how many were accepted.
    Drops the ones the push service says are gone (404, 410). Never raises."""
    import httpx
    try:
        subs = subscriptions(conn, user_id)
        if not subs:
            return 0
        body = json.dumps(payload).encode()
        sent = 0
        client = http or httpx.Client(timeout=TIMEOUT_S)
        try:
            for endpoint, p256dh, auth in subs:
                if not valid_endpoint(endpoint):
                    continue
                try:
                    res = client.post(endpoint, content=encrypt(body, p256dh, auth), timeout=TIMEOUT_S, headers={
                        'TTL': str(TTL_S), 'Content-Encoding': 'aes128gcm', 'Content-Type': 'application/octet-stream',
                        'Authorization': vapid_authorization(endpoint)})
                except Exception as err:  # noqa: BLE001 - one push service failing must not stop the others
                    log.error('[push] user %s send failed: %s', user_id, type(err).__name__)
                    continue
                if res.status_code in (404, 410):
                    remove_subscription(conn, user_id, endpoint)
                elif res.status_code >= 400:
                    log.error('[push] user %s send failed: %s', user_id, res.status_code)
                else:
                    sent += 1
        finally:
            if http is None:
                client.close()
        return sent
    except Exception as err:  # noqa: BLE001
        log.error('[push] user %s: %s', user_id, type(err).__name__)
        return 0


def notify(conn, user_id: int, kind: str, day, payload: dict, http=None) -> bool:
    """Claims `kind` for `day` and sends; nothing (and no claim) without a subscription. True when claimed."""
    try:
        if not subscriptions(conn, user_id) or not claim(conn, user_id, kind, day):
            return False
        send(conn, user_id, payload, http)
        return True
    except Exception as err:  # noqa: BLE001
        log.error('[push] user %s %s alert: %s', user_id, kind, type(err).__name__)
        return False
