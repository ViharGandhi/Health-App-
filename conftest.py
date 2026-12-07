"""No outbound HTTP in tests; loopback sockets only support Windows asyncio IPC."""
import os

import httpx
import pytest

# The Postgres sync (its worker and the sign-in's grant copy) must never touch the real database from
# tests. Set before backend/main.py loads backend/.env (load_dotenv does not override it).
os.environ['SYNC_WORKER'] = '0'
# Likewise the Postgres read path (DATA_BACKEND defaults to postgres): tests opt in with the ojas_test fixtures.
os.environ['DATA_BACKEND'] = 'legacy'


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('Outbound HTTP blocked by the test session')
    async def async_blocked(*args, **kwargs):
        blocked()
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', async_blocked)
