import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from main import app
from mock_sleep_stage_ranges import mock_stage_points, mock_stage_ranges
from sleep_stage_ranges import (
    STAGES, StageRangeConfig, StageSegment, SleepNight, adapt_google_sleep, stage_stats,
    personal_ranges, score_stages,
)
from sleep_stage_pipeline import results, save_sessions, sync_stage_ranges
from reader_testing import serve_reader


DAY = date(2026, 9, 30)


def night(day, amounts=(30, 240, 90, 120), **overrides):
    start = datetime.combine(day - timedelta(days=1), datetime.min.time(), timezone.utc) + timedelta(hours=22)
    cursor, segments = start, []
    for stage, amount in zip(STAGES, amounts):
        if amount:
            end = cursor + timedelta(minutes=amount)
            segments.append(StageSegment(cursor, end, stage))
            cursor = end
    return replace(SleepNight(f"sleep-{day}", day, start, cursor, "STAGES", "SUCCEEDED", True,
                              tuple(segments), main_sleep=True), **overrides)


def stats(day, amounts=(30, 240, 90, 120), config=StageRangeConfig()):
    result, state = stage_stats(night(day, amounts), config)
    assert state == "ok"
    return result


def raw(n):
    return {"name": n.sleep_id, "dataSource": {"platform": "FITBIT"}, "sleep": {
        "interval": {"startTime": n.start_utc.isoformat(), "endTime": n.end_utc.isoformat(),
                     "startUtcOffset": "7200s", "endUtcOffset": "7200s"}, "type": n.type,
        "metadata": {"processed": n.processed, "stagesStatus": n.stages_status,
                     "mainSleep": n.main_sleep, "nap": n.nap},
        "stages": [{"startTime": s.start_utc.isoformat(), "endTime": s.end_utc.isoformat(), "type": s.stage.upper()}
                   for s in n.segments],
    }}


class StageRangeTests(unittest.TestCase):
    def test_worked_example_and_centers(self):
        history = [stats(DAY - timedelta(days=4-i), (total-light-180, light, 90, 90))
                   for i, (light, total) in enumerate(zip((270, 258, 300, 282), (540, 600, 660, 600)))]
        bands, _ = personal_ranges(stats(DAY), history)
        self.assertAlmostEqual(bands["light"]["center"], 46.25)
        self.assertAlmostEqual(bands["light"]["spread"], 2.9652)
        self.assertAlmostEqual(bands["light"]["low"], 43.2848)
        self.assertAlmostEqual(bands["light"]["high"], 49.2152)
        self.assertAlmostEqual(sum(bands[s]["center"] for s in STAGES), 100)

    def test_floor_and_one_extreme_night(self):
        history = [stats(DAY - timedelta(days=i)) for i in range(1, 8)]
        current = stats(DAY)
        baseline, _ = personal_ranges(current, history)
        history[0] = stats(DAY - timedelta(days=1), (10, 400, 10, 60))
        outlier, _ = personal_ranges(current, history)
        self.assertEqual(outlier["light"]["spread"], baseline["light"]["spread"])
        self.assertEqual(baseline["light"]["spread"], 1)
        self.assertEqual(baseline["light"]["high"] - baseline["light"]["low"], 2)
        self.assertNotEqual(outlier["light"]["center"], baseline["light"]["center"])

    def test_excludes_current_and_uses_qualifying_nights_across_gaps(self):
        history = [stats(DAY - timedelta(days=i * 4)) for i in range(1, 11)] + [stats(DAY), stats(DAY + timedelta(days=1))]
        bands, used = personal_ranges(stats(DAY), history)
        self.assertEqual(len(used), 7)
        self.assertEqual(used[0].night_date, DAY - timedelta(days=28))
        self.assertTrue(all(n.night_date < DAY for n in used))

    def test_configurable_window_and_building_baseline(self):
        current = stats(DAY)
        history = [stats(DAY - timedelta(days=i)) for i in range(1, 4)]
        result = score_stages(current, history)
        self.assertEqual(result["status"], "building_baseline")
        self.assertEqual(result["nights_available"], 3)
        self.assertIsNone(result["stages"]["light"]["range"])
        self.assertIsNone(result["stages"]["light"]["source"])
        result = score_stages(current, history, StageRangeConfig(window_nights=3, min_nights=2))
        self.assertEqual(result["nights_used"], 3)

    def test_naps_classic_pending_short_and_bad_segments(self):
        for item, expected in (
            (night(DAY, nap=True), "nap_excluded"),
            (night(DAY, type="CLASSIC"), "stage_breakdown_unavailable"),
            (night(DAY, processed=False), "stages_pending"),
            (night(DAY, stages_status="REJECTED_COVERAGE"), "stages_unavailable"),
            (night(DAY, (5, 100, 10, 20)), "short_sleep_excluded"),
        ):
            self.assertEqual(stage_stats(item), (None, expected))
        n = night(DAY)
        overlapping = replace(n.segments[1], start_utc=n.start_utc)
        self.assertEqual(stage_stats(replace(n, segments=(n.segments[0], overlapping, *n.segments[2:])))[1], "invalid_stage_partition")
        self.assertEqual(stage_stats(replace(n, segments=n.segments[:-1]))[1], "invalid_stage_partition")
        self.assertEqual(stage_stats(replace(n, segments=()))[1], "invalid_stage_partition")

    def test_short_awakenings_ignored_and_zeros_valid(self):
        p = raw(night(DAY, (30, 300, 0, 150)))
        original = stage_stats(adapt_google_sleep(p))[0]
        p["sleep"]["shortAwakenings"] = [{"startTime": p["sleep"]["interval"]["startTime"],
                                             "endTime": p["sleep"]["interval"]["endTime"], "type": "AWAKE"}]
        self.assertEqual(stage_stats(adapt_google_sleep(p))[0], original)
        self.assertEqual(original.pct["deep"], 0)

    def test_denominator_and_restorative_own_spread(self):
        cfg = StageRangeConfig(denominator="time_asleep")
        history = [stats(DAY - timedelta(days=i), (30, 240, 40+10*i, 170-10*i), cfg) for i in range(1, 8)]
        current = stats(DAY, config=cfg)
        result = score_stages(current, history, cfg)
        self.assertIsNone(result["stages"]["awake"]["pct"])
        self.assertIsNone(result["stages"]["awake"]["range"])
        self.assertEqual(result["stages"]["awake"]["minutes"], 30)
        bands, _ = personal_ranges(current, history, cfg)
        self.assertEqual(bands["restorative"]["spread"], 1)
        self.assertGreater(bands["deep"]["spread"] + bands["rem"]["spread"], 1)
        self.assertNotEqual(current.pct["light"], stats(DAY).pct["light"])
        with self.assertRaises(ValueError):
            score_stages(current, [stats(DAY-timedelta(days=1))], cfg)

    def test_neutral_status_delta_and_range_minutes(self):
        history = [stats(DAY - timedelta(days=i)) for i in range(1, 8)]
        result = score_stages(stats(DAY, (30, 270, 70, 110)), history)
        light = result["stages"]["light"]
        self.assertEqual(light["status"], "above")
        self.assertAlmostEqual(light["delta_vs_center_pct"], 6.25)
        self.assertAlmostEqual(light["range_minutes"]["low"], 235.2)
        self.assertEqual(result["reliability"], "ok")
        self.assertTrue(result["range_is_provisional"])
        self.assertEqual(score_stages(stats(DAY), history[:5])["reliability"], "low")

    def test_historical_offset_and_dst_actual_duration(self):
        p = raw(night(DAY))
        p["sleep"]["interval"]["endUtcOffset"] = "-28800s"
        adapted = adapt_google_sleep(p)
        self.assertEqual(adapted.night_date, DAY - timedelta(days=1))
        self.assertEqual(stage_stats(adapted)[0].total_minutes, 480)
        p["sleep"]["interval"]["startTime"] = "2026-10-25T01:00:00+02:00"
        p["sleep"]["interval"]["endTime"] = "2026-10-25T04:00:00+01:00"
        p["sleep"]["interval"]["endUtcOffset"] = "3600s"
        p["sleep"]["stages"] = [{"startTime": p["sleep"]["interval"]["startTime"],
                                    "endTime": p["sleep"]["interval"]["endTime"], "type": "LIGHT"}]
        self.assertEqual(stage_stats(adapt_google_sleep(p))[0].total_minutes, 240)


def stage_user(pg, name='alice'):
    return pg.execute('INSERT INTO users (google_health_user_id) VALUES (%s) RETURNING user_id', (name,)).fetchone()[0]


def observations():
    return [(n, *stage_stats(n)) for n in [night(DAY-timedelta(days=i)) for i in range(8)]]


def test_idempotence_user_isolation_and_correction_cascades(pg):
    alice, bob = stage_user(pg), stage_user(pg, 'bob')
    obs = observations()
    save_sessions(pg, alice, obs, None, DAY)
    before = results(pg, alice, DAY, DAY)
    save_sessions(pg, alice, obs, None, DAY)
    assert before == results(pg, alice, DAY, DAY)  # unchanged results keep their computed_at
    assert results(pg, bob, DAY, DAY) == []
    changed = night(DAY-timedelta(days=1), (30, 300, 30, 120))
    save_sessions(pg, alice, [(changed, *stage_stats(changed))], changed.night_date, changed.night_date)
    after = results(pg, alice, DAY, DAY)
    assert before[0]["stages"]["light"]["range"]["center"] != after[0]["stages"]["light"]["range"]["center"]
    # A deletion also replaces a baseline night rather than counting it as zero.
    save_sessions(pg, alice, [], changed.night_date, changed.night_date)
    assert results(pg, alice, DAY, DAY)[0]["nights_used"] == 6


def test_longest_main_per_date_and_classic_excluded(pg):
    alice = stage_user(pg)
    obs = observations()
    extra = night(DAY, (30, 300, 90, 120), sleep_id="longest", main_sleep=None)
    obs[0] = (replace(obs[0][0], main_sleep=None), obs[0][1], obs[0][2])
    obs.append((extra, *stage_stats(extra)))
    classic = night(DAY-timedelta(days=1), type="CLASSIC")
    obs[1] = (classic, *stage_stats(classic))
    nap = night(DAY, (0, 30, 0, 0), sleep_id="nap", nap=True)
    obs.append((nap, *stage_stats(nap)))
    save_sessions(pg, alice, obs, None, DAY)
    result = results(pg, alice, DAY, DAY)[0]
    assert result["sleep_id"] == "longest"
    assert result["nights_used"] == 6
    assert results(pg, alice, classic.night_date, classic.night_date)[0]["status"] == "stage_breakdown_unavailable"


def test_denominator_change_from_stored_minutes(pg):
    alice = stage_user(pg)
    save_sessions(pg, alice, observations(), None, DAY)
    save_sessions(pg, alice, [], DAY+timedelta(days=1), DAY+timedelta(days=1), StageRangeConfig(denominator="time_asleep"))
    result = results(pg, alice, DAY, DAY)[0]
    assert result["stages"]["awake"]["pct"] is None
    assert abs(result["stages"]["light"]["range"]["center"] - 100*240/450) < 1e-9


def test_pipeline_rereads_all_history_and_marks_pending_nights(pg):
    points = [raw(n) for n, _, _ in observations()]
    client = type("Client", (), {"get_sleep_stage_points": AsyncMock(return_value=points), "user_id": stage_user(pg)})()
    result = asyncio.run(sync_stage_ranges(client, DAY, DAY))
    assert result[0]["nights_used"] == 7
    assert client.get_sleep_stage_points.call_args.args[0] is None
    points[0]["sleep"]["metadata"]["processed"] = False
    assert asyncio.run(sync_stage_ranges(client, DAY, DAY))[0]["status"] == "stages_pending"
    assert client.get_sleep_stage_points.call_args.args[0] is None


class StageApiTests(unittest.TestCase):
    def test_mixed_mock_endpoint_and_expired_token(self):
        data = TestClient(app).get("/api/sleep/stages/typical-ranges?days=30", headers={"X-User-Date": DAY.isoformat()}).json()
        self.assertTrue(data["is_mock"])
        self.assertLess(len(data["nights"]), 30)
        scored = [n for n in data["nights"] if n["status"] == "ok"]
        self.assertGreater(len({n["stages"]["light"]["pct"] for n in scored}), 10)
        self.assertIn("stage_breakdown_unavailable", {n["status"] for n in data["nights"]})
        self.assertEqual(mock_stage_ranges(DAY, 30), mock_stage_ranges(DAY, 30))
        with patch("main.get_session", return_value={"expired": True}), patch("main._get_token", new=AsyncMock(return_value=None)):
            self.assertEqual(TestClient(app).get("/api/sleep/stages/typical-ranges").status_code, 401)


def test_connected_endpoint_saves_per_user_with_the_real_adapter(pg):
    alice, bob = stage_user(pg), stage_user(pg, 'bob')
    points = [raw(night(DAY-timedelta(days=i))) for i in range(8)]
    source = type("Client", (), {"get_sleep_stage_points": AsyncMock(return_value=points), "user_id": alice})()
    with patch("main._get_token", new=AsyncMock(return_value="connected")), serve_reader(source):
        response = TestClient(app).get("/api/sleep/stages/typical-ranges?days=1", headers={"X-User-Date": DAY.isoformat()})
    assert response.status_code == 200
    data = response.json()
    assert data["is_mock"] is False and data["nights"][0]["nights_used"] == 7
    assert results(pg, bob, DAY, DAY) == []


if __name__ == "__main__":
    unittest.main()
