"""Phase 4 (pulse features) must leave Recovery and Strain exactly as they were.

The golden file was captured from the code before Phase 4 (commit 686cf44) on the fixed history of
history_testing.py; this test recomputes the same endpoints and requires identical JSON. Only the Sleep
fields that Phase 4 changes on purpose (sleep performance, need, consistency) are left out.
Regenerate only for an intended Recovery/Strain change: OJAS_WRITE_GOLDEN=1 pytest test_recovery_strain_regression.py
"""
import json
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import history_testing as history
import main
import strain_days

GOLDEN = Path(__file__).with_name('recovery_strain_golden.json')
HEADERS = {'x-user-date': history.END.isoformat(), 'x-user-timezone': history.TZ, 'x-user-age': '30', 'x-user-sex': 'm'}
# Recovery analytics also lists sleep performance per night (the Home Sleep ring), which Phase 4 changes.
SLEEP_KEYS = {'sleep', 'sleep_performance'}


def _without_sleep(value):
    if isinstance(value, dict):
        return {k: _without_sleep(v) for k, v in value.items() if k not in SLEEP_KEYS}
    if isinstance(value, list):
        return [_without_sleep(v) for v in value]
    return value


def capture(client) -> dict:
    get = lambda path, **params: client.get(path, params=params, headers=HEADERS).json()
    dashboard = get('/api/dashboard')
    out = {'recovery': get('/api/recovery'),
           'dashboard': {'recovery': dashboard['recovery'], 'strain': dashboard['strain']},
           'recovery_analytics_W': _without_sleep(get('/api/recovery/analytics', timeframe='W')),
           'recovery_analytics_M': _without_sleep(get('/api/recovery/analytics', timeframe='M')),
           'strain_analytics_W': get('/api/strain/analytics', timeframe='W'),
           'training_load': get('/api/training-load')}
    for k in range(9):
        day = (history.END - timedelta(days=k)).isoformat()
        out[f'strain_{day}'] = get('/api/strain', date=day)
    return json.loads(json.dumps(out, sort_keys=True))


@pytest.fixture
def history_client(pg, monkeypatch):
    monkeypatch.setattr(main.pg_source, 'database_configured', lambda: True)
    strain_days._recent.clear()
    user = pg.execute("INSERT INTO users (google_health_user_id, time_zone) VALUES ('health-1', %s) RETURNING user_id",
                      (history.TZ,)).fetchone()[0]
    pg.execute("INSERT INTO oauth_tokens (user_id, access_token_enc, key_id, access_expires_at) "
               "VALUES (%s, '\\x00', 'k', now())", (user,))
    history.build(pg, user)
    with patch('main.get_session', return_value={'health_user_id': 'health-1'}), \
            patch('main._get_token', AsyncMock(return_value='token')), TestClient(main.app) as client:
        yield client, user


@pytest.mark.timeout(120)
def test_recovery_and_strain_are_unchanged_by_phase_4(pg, history_client):
    client, _ = history_client
    current = capture(client)
    if os.environ.get('OJAS_WRITE_GOLDEN') == '1':
        GOLDEN.write_text(json.dumps(current, indent=1, sort_keys=True), encoding='utf-8')
    golden = json.loads(GOLDEN.read_text(encoding='utf-8'))
    # The fixture must exercise scored Recovery and Strain, not only their calibrating states.
    assert golden['recovery']['score'] is not None
    assert golden[f'strain_{history.END.isoformat()}']['strain'] is not None
    assert current.keys() == golden.keys()
    for key in golden:
        assert current[key] == golden[key], key
