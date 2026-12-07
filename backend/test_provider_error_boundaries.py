from datetime import date
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

from health_reader import HealthReader
from main import app
from reader_testing import serve_reader

# The fake clients here are not Postgres; pulse's stored features use their defaults.
pytestmark = pytest.mark.usefixtures('pulse_store_stub')


@pytest.mark.parametrize('route,payload', [
    ('/api/health', {'dailyRestingHeartRate': {'date': {'year': 2026, 'month': 10, 'day': 7}, 'beatsPerMinute': 'junk'}}),
    ('/api/sleep/stress', {}),
    ('/api/sleep/stages/typical-ranges', {}),
    ('/api/sleep', {'sleep': None}),
])
def test_malformed_provider_response_is_explicit_502(route, payload):
    client = HealthReader()
    client._points = AsyncMock(return_value=[payload])
    with patch('main._get_token', AsyncMock(return_value='synthetic')), \
         patch('main.get_session', return_value=None), serve_reader(client), \
         TestClient(app, raise_server_exceptions=False) as test_client:
        result = test_client.get(route, headers={'X-User-Date': date(2026, 10, 7).isoformat()})
    assert result.status_code == 502
    assert result.json()['reason'] == 'invalid_provider_payload'
    assert 'junk' not in result.text
