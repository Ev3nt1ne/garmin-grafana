"""Empty answers from Garmin (null, {} or [] where data was expected) are "no data", never a crash;
a metric that does fail costs only that metric, and transport errors still reach fetch_write_bulk's retries."""
import logging

import pytest
import requests
from garminconnect import GarminConnectNotFoundError, GarminConnectTooManyRequestsError

from conftest import FakeGarminBase, InfluxRecorder

ALL_SELECTION = ("daily_avg,sleep,steps,heartrate,stress,breathing,hrv,fitness_age,vo2,race_prediction,body_composition,"
                 "lactate_threshold,training_status,training_readiness,hill_score,endurance_score,blood_pressure,hydration,"
                 "activity,solar_intensity,lifestyle,gear")


class Garmin(FakeGarminBase):
    """FakeGarminBase plus the endpoints upstream calls that the base does not answer."""

    def get_device_last_used(self):
        return {"lastUsedDeviceName": "FakeWatch", "userDeviceId": 1, "userProfileNumber": 7, "imageUrl": None,
                "lastUsedDeviceUploadTime": 1_763_800_000_000}

    def get_lactate_threshold(self, **kwargs):
        return {}

    def get_activity_hr_in_timezones(self, activity_id):
        return []

    def get_activity_exercise_sets(self, activity_id):
        return {}

    def get_gear(self, profile_number):
        return []

    def get_gear_stats(self, uuid):
        return {}


def answering(**answers):
    """A Garmin fake whose named endpoints return the given values."""
    cls = type("Answering", (Garmin,), {name: (lambda value: lambda self, *a, **k: value)(value) for name, value in answers.items()})
    return cls()


def raising(name, err):
    def endpoint(self, *a, **k):
        raise err
    return type("Raising", (Garmin,), {name: endpoint})()


@pytest.fixture
def fetch(load_fetch):
    def _fetch(garmin, selection=ALL_SELECTION, influx=None):
        m = load_fetch(env={"FETCH_SELECTION": selection}, garmin=garmin, influx=influx)
        m.GARMIN_DEVICEID = 1  # solar intensity needs a device id
        return m
    return _fetch


DATE = "2026-11-20"

# (fetch function, endpoint, the empty answer). Every row crashed (TypeError, AttributeError, IndexError or KeyError)
# on upstream 38c834e, except where noted.
EMPTY_ANSWERS = [
    ("get_daily_stats", "get_stats", None),
    ("get_sleep_data", "get_sleep_data", None),
    ("get_sleep_data", "get_sleep_data", {"dailySleepDTO": None}),
    ("get_intraday_hr", "get_heart_rates", None),
    ("get_intraday_hr", "get_heart_rates", {"heartRateValues": [None]}),
    ("get_intraday_steps", "get_steps_data", None),
    ("get_intraday_steps", "get_steps_data", [{"startGMT": None, "steps": 10}]),
    ("get_intraday_stress", "get_stress_data", None),
    ("get_intraday_stress", "get_stress_data", {"stressValuesArray": [None], "bodyBatteryValuesArray": [[1_763_600_000_000, "MEASURED"]]}),
    ("get_intraday_br", "get_respiration_data", None),
    ("get_body_composition", "get_weigh_ins", None),
    ("get_body_composition", "get_weigh_ins", {"dailyWeightSummaries": None}),
    ("get_body_composition", "get_weigh_ins", {"dailyWeightSummaries": [{"allWeightMetrics": None}]}),
    ("get_body_composition", "get_weigh_ins", {"dailyWeightSummaries": [{"allWeightMetrics": [{"weight": 70000.0}]}]}),
    ("get_activity_summary", "get_activities_by_date", None),
    ("get_lactate_threshold", "get_lactate_threshold", {"speed": [None], "heart_rate": None}),
    ("get_training_status", "get_training_status", None),
    ("get_training_status", "get_training_status", {"mostRecentTrainingStatus": {"latestTrainingStatusData": None}}),
    ("get_training_status", "get_training_status", {"mostRecentTrainingStatus": {"latestTrainingStatusData": {"123": None}}}),
    ("get_training_readiness", "get_training_readiness", None),
    ("get_training_readiness", "get_training_readiness", [None]),
    ("get_race_predictions", "get_race_predictions", None),
    ("get_race_predictions", "get_race_predictions", [None]),
    ("get_vo2_max", "get_max_metrics", [None]),  # upstream: swallowed by its own AttributeError catch
    ("get_blood_pressure", "get_blood_pressure", None),
    ("get_blood_pressure", "get_blood_pressure", {"measurementSummaries": None}),
    ("get_blood_pressure", "get_blood_pressure", {"measurementSummaries": [{"measurements": [None]}]}),
    ("get_hydration", "get_hydration_data", None),
    ("get_solar_intensity", "get_device_solar_data", {"solarDailyDataDTOs": None}),
    ("get_solar_intensity", "get_device_solar_data", {"solarDailyDataDTOs": [{"solarInputReadings": None}]}),
    ("get_lifestyle_data", "get_lifestyle_logging_data", {"dailyLogsReport": [None, {"name": "Coffee", "details": None}]}),  # upstream: caught, logged as a failure
]


@pytest.mark.parametrize("function,endpoint,answer", EMPTY_ANSWERS, ids=lambda v: v if isinstance(v, str) else repr(v)[:40])
def test_empty_answer_is_no_data(fetch, caplog, function, endpoint, answer):
    m = fetch(answering(**{endpoint: answer}))
    caplog.set_level(logging.INFO)
    result = getattr(m, function)(DATE)
    points = result[0] if function == "get_activity_summary" else result
    if function == "get_body_composition" and answer and answer.get("dailyWeightSummaries"):
        # a weigh-in without timestampGMT is real data: stamped at 00:00 UTC of the date (issue #15)
        assert [p["fields"]["weight"] for p in points] in ([], [70000.0])
    elif function == "get_lifestyle_data":
        assert [p["tags"]["behavior"] for p in points] == ["Coffee"]
    else:
        assert points == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], "no data must not be logged as a failure"


def test_gear_without_profile_number_is_no_data(fetch, caplog):
    m = fetch(answering(get_device_last_used=None))  # get_gear_data only runs for today
    caplog.set_level(logging.INFO)
    assert m.get_gear_data(m.datetime.today().strftime("%Y-%m-%d")) == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_last_sync_without_device_is_no_data(fetch):
    m = fetch(answering(get_device_last_used=None))
    assert m.get_last_sync() == []


def test_real_answers_still_parsed(fetch):
    m = fetch(answering(
        get_training_status={"mostRecentTrainingStatus": {"latestTrainingStatusData": {"123": {
            "timestamp": 1_763_600_000_000, "trainingStatus": 4, "weeklyTrainingLoad": 300, "acuteTrainingLoadDTO": None}}}},
        get_training_readiness=[{"timestamp": "2026-11-20T06:00:00.0", "score": 71, "level": "HIGH"}],
        get_max_metrics=[{"generic": {"vo2MaxPreciseValue": 44.4}, "cycling": None}],
        get_stress_data={"stressValuesArray": [[1_763_600_000_000, 0], [1_763_600_180_000, 25]],
                         "bodyBatteryValuesArray": [[1_763_600_000_000, "MEASURED", 0, 1.0]]},
    ))
    assert [p["fields"]["trainingStatus"] for p in m.get_training_status(DATE)] == [4]
    assert [p["fields"]["score"] for p in m.get_training_readiness(DATE)] == [71]
    assert [p["fields"]["VO2_max_value"] for p in m.get_vo2_max(DATE)] == [44.4]
    stress = m.get_intraday_stress(DATE)
    assert [p["fields"] for p in stress] == [{"stressLevel": 0}, {"stressLevel": 25}, {"BodyBatteryLevel": 0}]  # zeros are readings


def test_stress_and_body_battery_need_one_call(fetch):
    calls = []

    class Counting(Garmin):
        def get_stress_data(self, date_str):
            calls.append(date_str)
            return {}
    fetch(Counting()).get_intraday_stress(DATE)
    assert calls == [DATE]


# ---------------------------------------------------------------- one failing metric costs only that metric
def test_failing_metric_is_logged_and_the_others_still_run(fetch, caplog):
    influx = InfluxRecorder()
    garmin = raising("get_sleep_data", ValueError("unexpected shape"))
    garmin.get_heart_rates = lambda date_str: {"heartRateValues": [[1_763_600_000_000, 60]]}
    garmin.get_lifestyle_logging_data = lambda date_str: {"dailyLogsReport": [{"name": "Coffee", "logStatus": "YES"}]}
    m = fetch(garmin, influx=influx)
    m.daily_fetch_write(DATE)
    assert influx.measurement("HeartRateIntraday"), "heart rate comes after sleep and must still be written"
    assert influx.measurement("LifestyleJournal"), "the last metric must still be written"
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "sleep" in errors[0].getMessage() and DATE in errors[0].getMessage()


@pytest.mark.parametrize("err", [GarminConnectTooManyRequestsError("429"), requests.exceptions.ConnectionError("reset")], ids=["429", "connection"])
def test_transport_errors_reach_the_retry_logic(fetch, err):
    m = fetch(raising("get_sleep_data", err))
    with pytest.raises(type(err)):
        m.daily_fetch_write(DATE)


@pytest.mark.parametrize("endpoint", ["get_lifestyle_logging_data", "get_lactate_threshold", "get_gear"])
def test_inner_handlers_pass_rate_limits_on(fetch, endpoint):
    m = fetch(raising(endpoint, GarminConnectTooManyRequestsError("429")))
    function = {"get_lifestyle_logging_data": m.get_lifestyle_data, "get_lactate_threshold": m.get_lactate_threshold,
                "get_gear": m.get_gear_data}[endpoint]
    date = m.datetime.today().strftime("%Y-%m-%d") if endpoint == "get_gear" else DATE
    with pytest.raises(GarminConnectTooManyRequestsError):
        function(date)


def test_not_found_belongs_to_the_metric(fetch, caplog):
    influx = InfluxRecorder()
    garmin = raising("get_training_status", GarminConnectNotFoundError("404"))
    garmin.get_heart_rates = lambda date_str: {"heartRateValues": [[1_763_600_000_000, 60]]}
    m = fetch(garmin, influx=influx)
    m.daily_fetch_write(DATE)
    assert influx.measurement("HeartRateIntraday")
    assert any("training_status" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


def test_one_broken_activity_does_not_cost_the_others(fetch, caplog, monkeypatch):
    influx = InfluxRecorder()
    garmin = answering(get_activities_by_date=[
        {"activityId": 1, "startTimeGMT": "2026-11-20 08:00:00", "hasPolyline": True, "activityType": {"typeKey": "running"}},
        {"activityId": 2, "startTimeGMT": "2026-11-20 17:00:00", "hasPolyline": True, "activityType": {"typeKey": "running"}},
    ])
    m = fetch(garmin, selection="activity", influx=influx)

    def gps(ids):
        if 1 in ids:
            raise KeyError("timestamp")
        return [{"measurement": "ActivityGPS", "time": "2026-11-20T17:00:00+00:00", "tags": {}, "fields": {"Activity_ID": 2}}]
    monkeypatch.setattr(m, "fetch_activity_GPS", gps)
    m.daily_fetch_write(DATE)
    assert [p["fields"]["Activity_ID"] for p in influx.measurement("ActivityGPS")] == [2]
    assert len(influx.measurement("ActivitySummary")) == 4  # start and END point for each
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "activity 1" in errors[0]
