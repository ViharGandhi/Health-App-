import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given, settings

from health_reader import HealthReader
from sleep_stage_pipeline import sync_stage_ranges
from sleep_analytics import sleep_observations
from mock_sleep_stage_ranges import mock_stage_points
from test_adapter_fuzz import payload, finite_tree


@pytest.mark.parametrize('adapter', ['stage_pipeline', 'sleep_summary'])
@settings(max_examples=200, derandomize=True, deadline=None, database=None)
@given(payload)
def test_provider_response_and_pipeline_types_are_validated(adapter, value):
    async def run():
        client = HealthReader()
        if adapter == 'stage_pipeline':
            client.user_id = 1
            client.get_sleep_stage_points = AsyncMock(return_value=[value])
            with patch('pg_source.run', AsyncMock(return_value=[])):
                return await sync_stage_ranges(client, date(2026, 10, 7), date(2026, 10, 7))
        point = mock_stage_points(date(2026, 10, 7), 1)[0]
        point['sleep']['summary'] = value
        return sleep_observations([point], date(2026, 10, 7))
    try:
        result = asyncio.run(run())
    except ValueError:
        return
    finite_tree(result)
