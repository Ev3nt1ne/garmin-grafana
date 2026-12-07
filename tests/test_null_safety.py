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


# ---------------------------------------------------------------- errors shaped like garminconnect 0.3.21 raises them
from garminconnect import GarminConnectConnectionError


def lib_error(kind):
    """GarminConnectConnectionError as garminconnect's _handle_api_errors builds it (or as an endpoint raises it)."""
    if kind == "no data":
        return GarminConnectConnectionError("No data received from server")
    if kind == "solar no data":
        return GarminConnectConnectionError("No device solar input data received")
    if kind in ("500", "403"):
        err = GarminConnectConnectionError(f"API call HTTP error: API Error {kind}")
        err.response = type("Response", (), {"status_code": int(kind)})()
        return err
    cause = requests.exceptions.ConnectionError("reset") if kind == "network" else TypeError("unexpected keyword")
    err = GarminConnectConnectionError(f"Connection error: {cause}")
    err.__cause__ = cause
    return err


@pytest.mark.parametrize("kind,transport,no_data", [
    ("500", True, False), ("network", True, False), ("403", False, False),
    ("local", False, False), ("no data", False, True), ("solar no data", False, True)])
def test_library_errors_are_classified(fetch, kind, transport, no_data):
    m = fetch(Garmin())
    assert m.is_transport_error(lib_error(kind)) is transport
    assert m.is_no_data(lib_error(kind)) is no_data


@pytest.mark.parametrize("kind", ["500", "network"])
def test_library_transport_errors_reach_the_retry_logic(fetch, kind):
    m = fetch(raising("get_sleep_data", lib_error(kind)))
    with pytest.raises(GarminConnectConnectionError):
        m.daily_fetch_write(DATE)


def test_a_500_is_retried_by_fetch_write_bulk(fetch):
    influx = InfluxRecorder()

    class FlakyHR(Garmin):
        hr_calls = 0

        def get_heart_rates(self, date_str):
            FlakyHR.hr_calls += 1
            if FlakyHR.hr_calls == 1:
                raise lib_error("500")
            return {"heartRateValues": [[1_763_600_000_000, 60]]}
    m = fetch(FlakyHR(), selection="heartrate", influx=influx)
    m.fetch_write_bulk(DATE, DATE)
    assert FlakyHR.hr_calls == 2 and influx.measurement("HeartRateIntraday")


@pytest.mark.parametrize("endpoint,kind,later", [
    ("get_stats", "no data", "HeartRateIntraday"),
    ("get_device_solar_data", "solar no data", "LifestyleJournal")])
def test_library_empty_answers_are_no_data(fetch, caplog, endpoint, kind, later):
    influx = InfluxRecorder()
    garmin = raising(endpoint, lib_error(kind))
    garmin.get_heart_rates = lambda date_str: {"heartRateValues": [[1_763_600_000_000, 60]]}
    garmin.get_lifestyle_logging_data = lambda date_str: {"dailyLogsReport": [{"name": "Coffee", "logStatus": "YES"}]}
    m = fetch(garmin, influx=influx)
    m.daily_fetch_write(DATE)
    assert influx.measurement(later)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_strength_sets_are_written_right_after_their_purge(fetch):
    influx = InfluxRecorder()

    class Strength(Garmin):
        sets_fetched = False

        def get_activities_by_date(self, start, end):
            return [{"activityId": 5, "startTimeGMT": "2026-11-20 18:00:00", "activityType": {"typeKey": "strength_training"}}]

        def get_activity_exercise_sets(self, activity_id):
            self.sets_fetched = True
            return {"exerciseSets": [{"setType": "ACTIVE", "repetitionCount": 8, "weight": 40000,
                                      "exercises": [{"category": "SQUAT", "name": "BACK_SQUAT"}]}]}

        def get_activity_hr_in_timezones(self, activity_id):
            if self.sets_fetched:  # the HR zones call after the purge fails with a network error
                raise lib_error("network")
            return []
    m = fetch(Strength(), selection="activity", influx=influx)
    with pytest.raises(GarminConnectConnectionError):
        m.daily_fetch_write(DATE)
    assert [p["fields"]["Reps"] for p in influx.measurement("StrengthExerciseSet")] == [8]


@pytest.mark.parametrize("answer,written", [({"status": "COMPLETE"}, True), ({"status": "SUBMITTED"}, True),
                                            ({"status": "NO_FILES_FOUND"}, False), (lib_error("local"), True)],
                         ids=["complete", "submitted", "no-files", "request-failed"])
def test_intraday_refresh_goes_through_request_reload(load_fetch, monkeypatch, answer, written):
    influx = InfluxRecorder()
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    class Refresh(Garmin):
        reloads, posts = [], []

        def connectapi(self, path, **kwargs):
            if "method" in kwargs:  # garminconnect's connectapi is GET-only: _run_request() gets "method" twice
                Refresh.posts.append(path)
                raise lib_error("local")
            return {}

        def request_reload(self, date_str):
            Refresh.reloads.append(date_str)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def get_heart_rates(self, date_str):
            return {"heartRateValues": [[1_756_700_000_000, 60]]}
    m = load_fetch(env={"FETCH_SELECTION": "heartrate", "REQUEST_INTRADAY_DATA_REFRESH": "True"}, garmin=Refresh(), influx=influx)
    m.daily_fetch_write("2026-09-01")  # older than IGNORE_INTRADAY_DATA_REFRESH_DAYS (30) on the harness clock
    assert Refresh.reloads == ["2026-09-01"] and Refresh.posts == []
    assert bool(influx.measurement("HeartRateIntraday")) is written


@pytest.mark.parametrize("endpoint,selection", [
    ("get_lifestyle_logging_data", "lifestyle"), ("get_lactate_threshold", "lactate_threshold"),
    ("get_activity_exercise_sets", "activity"), ("get_activity_hr_in_timezones", "activity")])
def test_failures_caught_inside_a_fetcher_are_counted(fetch, endpoint, selection):
    garmin = raising(endpoint, lib_error("403"))
    garmin.get_activities_by_date = lambda start, end: [
        {"activityId": 5, "startTimeGMT": "2026-11-20 18:00:00", "activityType": {"typeKey": "strength_training"}}]
    m = fetch(garmin, selection=selection)
    before = m.metric_failures
    m.daily_fetch_write(DATE)
    assert m.metric_failures > before


@pytest.mark.parametrize("endpoint,selection", [("get_lifestyle_logging_data", "heartrate,lifestyle"), ("get_stats", "daily_avg,heartrate")],
                         ids=["caught-inside-lifestyle", "daily-summary"])
def test_a_date_with_a_failed_metric_is_not_counted_as_fetched(fetch, endpoint, selection):
    garmin = raising(endpoint, lib_error("403"))
    garmin.get_heart_rates = lambda date_str: {"heartRateValues": [[1_763_600_000_000, 60]]}
    influx = InfluxRecorder()
    m = fetch(garmin, selection=selection, influx=influx)
    assert DATE not in m.fetch_write_bulk(DATE, DATE)
    assert influx.measurement("HeartRateIntraday"), "the other metrics are still written"


def test_a_bulk_run_lists_the_dates_not_complete(load_fetch, capsys):
    garmin = raising("get_lifestyle_logging_data", lib_error("403"))
    with pytest.raises(SystemExit):
        load_fetch(env={"FETCH_SELECTION": "lifestyle", "MANUAL_START_DATE": "2026-11-19", "MANUAL_END_DATE": "2026-11-20"},
                   garmin=garmin, as_main=True)
    assert "Not complete (a metric failed or the date was skipped) : 2026-11-19, 2026-11-20" in capsys.readouterr().out
