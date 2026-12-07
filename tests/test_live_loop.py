"""The live loop (__main__) must not drop a date before its last hours are fetched (upstream issue #185).

Each scenario runs the module's real __main__ block against a fake Garmin account whose watch uploads
at given instants; time.sleep(UPDATE_INTERVAL_SECONDS) moves to the next upload.
"""
import datetime as dt
import time
from zoneinfo import ZoneInfo

import pytest

from conftest import FakeGarminBase, InfluxRecorder, SimClock, stats_json

UTC = dt.timezone.utc
INTERVAL = 4242
HOME = ZoneInfo("Europe/Paris")


class ScenarioDone(BaseException):
    pass


def home_offset(instant):
    return instant.astimezone(HOME).utcoffset()


def utc(*args):
    return dt.datetime(*args, tzinfo=UTC)


class LoopGarmin(FakeGarminBase):
    """A watch in a zone given by offset_at(instant), uploading at the given instants, with an HR sample every 15 min."""

    def __init__(self, offset_at, uploads, clock):
        super().__init__()
        self.offset_at, self.uploads, self.clock, self.index = offset_at, uploads, clock, 0
        self.clock.now = uploads[0] + dt.timedelta(minutes=2)

    @property
    def upload(self):
        return self.uploads[self.index]

    def advance(self):
        self.index += 1
        if self.index == len(self.uploads):
            raise ScenarioDone()
        self.clock.now = self.upload + dt.timedelta(minutes=2)

    def day_bounds(self, date_str):
        def local_midnight_utc(day):
            guess = (day - self.offset_at(day.replace(tzinfo=UTC))).replace(tzinfo=UTC)
            return (day - self.offset_at(guess)).replace(tzinfo=UTC)
        day = dt.datetime.strptime(date_str, "%Y-%m-%d")
        return local_midnight_utc(day), local_midnight_utc(day + dt.timedelta(days=1))

    def get_device_last_used(self):
        return {"lastUsedDeviceName": "FakeWatch", "userDeviceId": None, "imageUrl": None,
                "lastUsedDeviceUploadTime": int(self.upload.timestamp() * 1000)}

    def get_last_activity(self):
        start = self.uploads[0] - dt.timedelta(hours=3)
        local = start + self.offset_at(start)
        return {"startTimeGMT": start.strftime("%Y-%m-%d %H:%M:%S"), "startTimeLocal": local.strftime("%Y-%m-%d %H:%M:%S")}

    def get_stats(self, date_str):
        self._log("get_stats", date_str, self.index)
        start, end = self.day_bounds(date_str)
        if start > self.upload:
            return super().get_stats(date_str)
        start_off = round(self.offset_at(start).total_seconds() / 60)
        if self.upload >= end:
            return stats_json(date_str, start_off, round(self.offset_at(end - dt.timedelta(seconds=1)).total_seconds() / 60))
        return stats_json(date_str, start_off, round(self.offset_at(self.upload).total_seconds() / 60), complete=False, last_sync_utc=self.upload)

    def get_heart_rates(self, date_str):
        self._log("get_heart_rates", date_str, self.index)
        start, end = self.day_bounds(date_str)
        values, t = [], start
        while t < min(end, self.upload):
            values.append([int(t.timestamp() * 1000), 60])
            t += dt.timedelta(minutes=15)
        return {"heartRateValues": values}


def run_loop(load_fetch, monkeypatch, garmin, influx, env):
    def fake_sleep(seconds):
        if seconds == INTERVAL:
            garmin.advance()
    monkeypatch.setattr(time, "sleep", fake_sleep)
    with pytest.raises(ScenarioDone):
        load_fetch(env={"UPDATE_INTERVAL_SECONDS": str(INTERVAL), "FETCH_SELECTION": "daily_avg,heartrate", **env},
                   garmin=garmin, clock=garmin.clock, influx=influx, as_main=True)


def hr_dates_per_upload(garmin):
    per = [[] for _ in garmin.uploads]
    for name, date_str, index in (c for c in garmin.calls if c[0] == "get_heart_rates"):
        per[index].append(date_str)
    return per


def assert_last_hour_of_day_written(garmin, influx, date_str):
    start, end = garmin.day_bounds(date_str)
    last_sample = (end - dt.timedelta(minutes=15)).isoformat()
    written = {p["time"] for p in influx.measurement("HeartRateIntraday")}
    complete_fetches = [i for name, d, i in (c for c in garmin.calls if c[0] == "get_heart_rates") if d == date_str and garmin.uploads[i] >= end]
    assert complete_fetches, f"{date_str} was never fetched after its end ({end.isoformat()}); fetches per upload: {hr_dates_per_upload(garmin)}"
    assert last_sample in written, f"last HR sample of {date_str} ({last_sample}) never written"


def test_dst_end_after_start_up_keeps_the_day_until_complete(load_fetch, monkeypatch):
    # Started in summer time (UTC+2); DST ends on 2026-10-25; on 26 Oct the watch uploads at 23:30 local (UTC+1), then at 07:00.
    uploads = [utc(2026, 10, 24, 9), utc(2026, 10, 25, 10), utc(2026, 10, 26, 10), utc(2026, 10, 26, 22, 30), utc(2026, 10, 27, 6), utc(2026, 10, 27, 12)]
    garmin, influx = LoopGarmin(home_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-10-24T08:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {"USER_TIMEZONE": "Europe/Paris"})
    assert_last_hour_of_day_written(garmin, influx, "2026-10-26")


def test_westward_travel_keeps_the_day_until_complete(load_fetch, monkeypatch):
    # Away at UTC+3 (offset learnt from the last activity at start-up); back at UTC+1 on 17 Feb;
    # upload at 23:30 local (22:30 UTC) on 17 Feb, then at 07:00 on 18 Feb.
    def away_offset(instant):
        return dt.timedelta(hours=3) if instant < utc(2026, 2, 17, 15) else dt.timedelta(hours=1)
    uploads = [utc(2026, 2, 16, 7), utc(2026, 2, 17, 9), utc(2026, 2, 17, 22, 30), utc(2026, 2, 18, 6), utc(2026, 2, 18, 12)]
    garmin, influx = LoopGarmin(away_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-02-16T06:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {})
    assert_last_hour_of_day_written(garmin, influx, "2026-02-17")


def test_steady_zone_fetches_the_same_dates_as_before(load_fetch, monkeypatch):
    # No travel, no DST change: the window (and so the number of Garmin calls) is the original one.
    uploads = [utc(2026, 1, 10, 8), utc(2026, 1, 10, 22, 30), utc(2026, 1, 10, 23, 30), utc(2026, 1, 11, 7), utc(2026, 1, 11, 7)]
    garmin, influx = LoopGarmin(home_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-01-10T07:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {})
    assert hr_dates_per_upload(garmin) == [["2026-01-10"], ["2026-01-10"], ["2026-01-11", "2026-01-10"], ["2026-01-11"], []]
    assert_last_hour_of_day_written(garmin, influx, "2026-01-10")


def network_error():
    """A network failure as garminconnect raises it after its own retries."""
    import requests
    from garminconnect import GarminConnectConnectionError
    err = GarminConnectConnectionError("Connection error: reset")
    err.__cause__ = requests.exceptions.ConnectionError("reset")
    return err


@pytest.mark.parametrize("failure", [network_error, lambda: ValueError("unexpected shape")], ids=["network", "metric-only"])
def test_a_date_that_fails_to_fetch_stays_pending(load_fetch, monkeypatch, failure):
    # The first fetch after 10 Jan ended fails for 10 Jan (the whole date on a network error, only the
    # heart rate on a metric-only error): 10 Jan must be fetched again on the next upload, not counted as complete.

    class FailingOnce(LoopGarmin):
        def get_heart_rates(self, date_str):
            if date_str == "2026-01-10" and self.index == 2:
                self._log("get_heart_rates", date_str, self.index)
                raise failure()
            return super().get_heart_rates(date_str)

    # The failing upload is after 11 Jan 12:00 UTC, the latest end any zone's 10 Jan can have.
    uploads = [utc(2026, 1, 10, 8), utc(2026, 1, 10, 22, 30), utc(2026, 1, 11, 13), utc(2026, 1, 11, 15), utc(2026, 1, 11, 18)]
    garmin, influx = FailingOnce(home_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-01-10T07:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {})
    assert "2026-01-10" in hr_dates_per_upload(garmin)[3], hr_dates_per_upload(garmin)
    assert "2026-01-10T22:45:00+00:00" in {p["time"] for p in influx.measurement("HeartRateIntraday")}


def _connection_error():
    import requests
    from garminconnect import GarminConnectConnectionError
    err = GarminConnectConnectionError("Connection error: reset")
    err.__cause__ = requests.exceptions.ConnectionError("reset")
    return err


def test_a_date_that_always_fails_is_given_up_after_the_limit(load_fetch, monkeypatch, capsys):
    # 10 Jan fails on every fetch. Once it is over everywhere (11 Jan 12:00 UTC) it is tried on exactly
    # MAX_FAILED_FETCHES_PER_DATE uploads, given up with one warning, and not fetched again.
    class AlwaysFailing(LoopGarmin):
        def get_heart_rates(self, date_str):
            if date_str == "2026-01-10":
                self._log("get_heart_rates", date_str, self.index)
                raise _connection_error()
            return super().get_heart_rates(date_str)

    uploads = [utc(2026, 1, 10, 8), utc(2026, 1, 10, 22, 30)] + [utc(2026, 1, 11, 13 + k) for k in range(11)] + [utc(2026, 1, 12, 9)]
    garmin, influx = AlwaysFailing(home_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-01-10T07:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {})
    after_its_end = [i for i, dates in enumerate(hr_dates_per_upload(garmin)) if "2026-01-10" in dates and uploads[i] >= utc(2026, 1, 11, 12)]
    assert len(after_its_end) == 10, hr_dates_per_upload(garmin)
    assert capsys.readouterr().out.count("Giving up on date 2026-01-10") == 1  # the loop logs through the module's own stdout handler


def test_failures_while_the_day_runs_do_not_give_it_up(load_fetch, monkeypatch):
    # 10 Jan fails on every upload during the day, 10 of them (the last one before midnight would reach the
    # give-up limit), then works: its last hours must still be fetched after midnight.
    class FailingAllDay(LoopGarmin):
        def get_heart_rates(self, date_str):
            if date_str == "2026-01-10" and self.upload < utc(2026, 1, 10, 23):
                self._log("get_heart_rates", date_str, self.index)
                raise _connection_error()
            return super().get_heart_rates(date_str)

    uploads = [utc(2026, 1, 10, 8)] + [utc(2026, 1, 10, 9 + k) for k in range(9)] + [utc(2026, 1, 11, 7), utc(2026, 1, 11, 9)]
    garmin, influx = FailingAllDay(home_offset, uploads, SimClock(None)), InfluxRecorder(last_hr_time="2026-01-10T07:00:00Z")
    run_loop(load_fetch, monkeypatch, garmin, influx, {})
    assert_last_hour_of_day_written(garmin, influx, "2026-01-10")
