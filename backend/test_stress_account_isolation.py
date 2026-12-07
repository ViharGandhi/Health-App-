import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sleep_stress_pipeline import compute_connected_sleep_stress, saved_night


def test_two_accounts_with_the_same_sleep_id_have_separate_records(pg):
    point = {'sleep': {
        'interval': {'startTime': '2026-10-06T23:00:00Z', 'endTime': '2026-10-07T05:00:00Z'},
        'type': 'STAGES', 'metadata': {'processed': True, 'stagesStatus': 'SUCCEEDED', 'mainSleep': True},
        'stages': [{'startTime': '2026-10-06T23:00:00Z', 'endTime': '2026-10-07T05:00:00Z', 'type': 'LIGHT'}],
    }}
    users = [pg.execute('INSERT INTO users (google_health_user_id) VALUES (%s) RETURNING user_id', (name,)).fetchone()[0]
             for name in ('synthetic-a', 'synthetic-b', 'synthetic-c')]

    async def run():
        for user in users[:2]:
            client = SimpleNamespace(user_id=user, get_sleep_stress_points=AsyncMock(return_value=([point], [], [])))
            await compute_connected_sleep_stress(client, date(2026, 10, 7), date(2026, 10, 7), 'start')
    asyncio.run(run())
    records = pg.execute('SELECT user_id, sleep_id FROM sleep_stress_results ORDER BY user_id').fetchall()
    assert [user for user, _ in records] == users[:2] and len({sleep_id for _, sleep_id in records}) == 1
    sleep_id = records[0][1]
    assert saved_night(pg, users[0], sleep_id) is not None and saved_night(pg, users[1], sleep_id) is not None
    assert saved_night(pg, users[2], sleep_id) is None
