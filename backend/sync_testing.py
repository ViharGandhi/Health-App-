"""Test doubles for backend/sync: a fake clock and a recorded fake Google Health API (no network).

The fake API answers dataPoints.list by applying the request's filter to the points it holds, so window
splitting, overlaps and pruning behave as against Google.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx

from sync.time import wall

TZ = 'Asia/Kolkata'  # UTC+5:30, so a UTC date and the local date differ before 05:30
NOW_MS = datetime(2026, 10, 2, 6, 0, tzinfo=timezone.utc).timestamp() * 1000
T = int(NOW_MS // 1000)


class Clock:
    """Milliseconds that only sleep (or the test) advances."""

    def __init__(self, t_ms: float = NOW_MS):
        self.t = t_ms
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, ms: float) -> None:
        self.sleeps.append(ms)
        self.t += ms


def iso(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def json_response(body, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body).encode(), headers=headers)


_MEMBER_PATH = {
    'sample_time.physical_time': 'sampleTime.physicalTime',
    'interval.start_time': 'interval.startTime',
    'interval.end_time': 'interval.endTime',
    'interval.civil_start_time': 'interval.startTime',
    'date': 'date',
}


def _get(v, path):
    for k in path.split('.'):
        if not isinstance(v, dict) or k not in v:
            return None
        v = v[k]
    return v


def _secs(text: str) -> float:
    return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()


def _camel(type_id: str) -> str:
    return re.sub(r'-(\w)', lambda m: m.group(1).upper(), type_id)


def matches(point: dict, type_id: str, flt: str, tz: str) -> bool:
    m = re.fullmatch(r'(\w+)\.([\w.]+) >= "([^"]+)"(?: AND \w+\.[\w.]+ < "([^"]+)")?', flt)
    assert m, flt
    _, member, lo, hi = m.groups()
    value = _get(point.get(_camel(type_id)), _MEMBER_PATH[member])
    if value is None:
        return False
    if member == 'date':
        key, lo_k, hi_k = f"{value['year']:04d}-{value['month']:02d}-{value['day']:02d}", lo, hi
    elif member == 'interval.civil_start_time':
        w = wall(_secs(value), tz)
        key, lo_k, hi_k = f'{w.day}T{w.time}', lo, hi
    else:
        key, lo_k, hi_k = _secs(value), _secs(lo), (_secs(hi) if hi else None)
    return lo_k <= key and (hi_k is None or key < hi_k)


class FakeGoogle:
    """Recorded fake of the Google endpoints. `points[type]` are listed through the filter; `rollups[type]` are
    roll-up points by civil day. `fail[type]` = status makes that type answer an error."""

    def __init__(self, tz: str = TZ):
        self.tz = tz
        self.points: dict[str, list] = {}
        self.rollups: dict[str, list] = {}
        self.fail: dict[str, int] = {}
        self.calls: list[httpx.Request] = []
        self.devices = {'pairedDevices': [{'displayName': 'band'}]}
        self.token = lambda request: json_response({'access_token': 'at-2', 'expires_in': 3600})
        self.api = None  # optional override: request -> response
        self.intercept = None  # optional: request -> response, or None to answer normally

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host == 'oauth2.googleapis.com':
            return self.token(request)
        if self.api is not None:
            return self.api(request)
        if self.intercept is not None:
            answer = self.intercept(request)
            if answer is not None:
                return answer
        path = request.url.path
        if path.endswith('/pairedDevices'):
            return json_response(self.devices)
        m = re.fullmatch(r'/v4/users/me/dataTypes/([\w-]+)/dataPoints(:dailyRollUp)?', path)
        assert m, path
        type_id, rollup = m.groups()
        if type_id in self.fail:
            return json_response({'error': {'status': 'UNAVAILABLE', 'message': 'secret body text'}}, self.fail[type_id])
        if rollup:
            body = json.loads(request.content)
            start = '{year:04d}-{month:02d}-{day:02d}'.format(**body['range']['start']['date'])
            end = '{year:04d}-{month:02d}-{day:02d}'.format(**body['range']['end']['date'])
            out = [p for p in self.rollups.get(type_id, [])
                   if start <= '{year:04d}-{month:02d}-{day:02d}'.format(**p['civilStartTime']['date']) < end]
            return json_response({'rollupDataPoints': out} if out else {})
        flt = parse_qs(request.url.query.decode())['filter'][0]
        out = [p for p in self.points.get(type_id, []) if matches(p, type_id, flt, self.tz)]
        return json_response({'dataPoints': out} if out else {})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def api_calls(self, type_id: str | None = None) -> list[httpx.Request]:
        calls = [c for c in self.calls if c.url.host == 'health.googleapis.com']
        if type_id is not None:
            calls = [c for c in calls if f'/dataTypes/{type_id}/' in c.url.path]
        return calls

    def filters(self, type_id: str) -> list[str]:
        return [parse_qs(c.url.query.decode())['filter'][0] for c in self.api_calls(type_id) if c.method == 'GET']


# --- Point builders (Google Health API v4 shapes) ---------------------------------------------------

def hr_point(ts: int, bpm, offset_s: int = 19800, platform: str = 'FITBIT') -> dict:
    return {'dataSource': {'platform': platform},
            'heartRate': {'sampleTime': {'physicalTime': iso(ts), 'utcOffset': f'{offset_s}s'}, 'beatsPerMinute': bpm}}


def sleep_point(name: str, start: int, end: int, *, main=None, processed=True, stages=None, nap=False,
                asleep=None, offset_s: int = 19800) -> dict:
    metadata = {'processed': processed, 'stagesStatus': 'SUCCEEDED' if stages else 'STAGES_STATE_UNSPECIFIED'}
    if main is not None:
        metadata['mainSleep'] = main
    if nap:
        metadata['nap'] = True
    stage_list = [{'type': kind, 'startTime': iso(a), 'endTime': iso(b)} for kind, a, b in (stages or [])]
    minutes = {}
    for kind, a, b in stages or []:
        minutes[kind] = minutes.get(kind, 0) + (b - a) // 60
    asleep = asleep if asleep is not None else sum(v for k, v in minutes.items() if k != 'AWAKE') or (end - start) // 60
    return {'name': name, 'dataSource': {'platform': 'FITBIT'}, 'sleep': {
        'type': 'STAGES',
        'interval': {'startTime': iso(start), 'endTime': iso(end), 'startUtcOffset': f'{offset_s}s',
                     'endUtcOffset': f'{offset_s}s'},
        'metadata': metadata,
        'stages': stage_list,
        'summary': {'minutesAsleep': str(asleep), 'minutesAwake': str(minutes.get('AWAKE', 0)),
                    'minutesInSleepPeriod': str((end - start) // 60), 'minutesToFallAsleep': '0',
                    'minutesAfterWakeUp': '0',
                    'stagesSummary': [{'type': k, 'minutes': str(v), 'count': '1'} for k, v in minutes.items()]},
    }}


def exercise_point(name: str, start: int, end: int, kind: str = 'RUNNING', offset_s: int = 19800) -> dict:
    return {'name': name, 'dataSource': {'platform': 'FITBIT'}, 'exercise': {
        'interval': {'startTime': iso(start), 'endTime': iso(end), 'startUtcOffset': f'{offset_s}s',
                     'endUtcOffset': f'{offset_s}s'},
        'exerciseType': kind, 'displayName': 'Run', 'activeDuration': f'{end - start - 60}s',
        'metricsSummary': {'caloriesKcal': 300.5, 'distanceMillimeters': '5000000'}}}


def hrv_point(ts: int, rmssd, offset_s: int = 19800) -> dict:
    return {'heartRateVariability': {'sampleTime': {'physicalTime': iso(ts), 'utcOffset': f'{offset_s}s'},
                                     'rootMeanSquareOfSuccessiveDifferencesMilliseconds': rmssd}}


def level_point(start: int, end: int, level: str = 'SEDENTARY', offset_s: int = 19800) -> dict:
    return {'activityLevel': {'activityLevelType': level, 'interval': {
        'startTime': iso(start), 'endTime': iso(end), 'startUtcOffset': f'{offset_s}s', 'endUtcOffset': f'{offset_s}s'}}}


def daily_point(type_key: str, day: str, **values) -> dict:
    y, m, d = (int(x) for x in day.split('-'))
    return {type_key: {'date': {'year': y, 'month': m, 'day': d}, **values}}


def rollup_point(type_key: str, day: str, **values) -> dict:
    y, m, d = (int(x) for x in day.split('-'))
    return {'civilStartTime': {'date': {'year': y, 'month': m, 'day': d}}, type_key: values}
