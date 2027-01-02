"""Public-interface tests for the direct_classification task type (high-load alert)."""

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from shiro_mlops.contracts.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.contracts.output_contracts import HIGH_LOAD_ALERT, HealthStatus
from shiro_mlops.contracts.task_type import (
    HistoryCoverage,
    PredictionData,
    TrainingData,
    WeatherInput,
)
from shiro_mlops.ml_tasks.artifact import platform_artifact, read_artifact
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.task_types import get_task_type
from shiro_mlops.task_types.direct_classification import (
    DirectClassificationParams,
    training_rows,
)
from tests.helpers import hourly_load_with_weather

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
# 門檻窗是輸出契約的 28 日；42 日資料在驗證切分點前後都留有完整門檻窗的錨點。
WINDOW_DAYS = 28
TRAINING_HOURS = 24 * 42
HORIZON_HOURS = 6
MAX_LEAD_HOURS = 168
PARAMS = DirectClassificationParams.model_validate(
    {
        "lags": [1, 24, 168],
        "rolling_windows": [6, 24],
        "alert_probability": 0.5,
        "model": {"n_estimators": 30, "learning_rate": 0.1, "num_leaves": 15},
    }
)
task_type = get_task_type("direct_classification")
WEATHER_FIELDS = ("temperature", "relative_humidity")
HEALTH = {"min_precision": 0.6, "min_recall": 0.5, "min_f1": 0.55}
# 1..672 MW 的 P90（線性內插）為 1 + 0.9 × 671。
P90_OF_THE_WINDOW = 604.9


def _training_data(
    load: pd.DataFrame | None = None, validation_start: pd.Timestamp | None = None
) -> TrainingData:
    default_load, weather = hourly_load_with_weather(TRAINING_HOURS, LAST_HOUR)
    load = default_load if load is None else load
    split = validation_start or load["datetime"].iloc[int(len(load) * 0.8)]
    return TrainingData(load=load, weather=weather, validation_start=split)


def _prediction_data(load: pd.DataFrame, horizon_hours: int = HORIZON_HOURS) -> PredictionData:
    anchor = load["datetime"].max()
    future = pd.date_range(anchor + pd.Timedelta(hours=1), periods=horizon_hours, freq="h")
    _, weather = hourly_load_with_weather(horizon_hours, future[-1].to_pydatetime())
    lookback = task_type.requirements(PARAMS).lookback_hours
    history = load[load["datetime"] >= anchor - pd.Timedelta(hours=lookback)]
    return PredictionData(
        anchor=anchor, load_history=history, weather=weather, horizon_hours=horizon_hours
    )


def _window_load(values: list[float], anchor: pd.Timestamp) -> pd.DataFrame:
    times = pd.date_range(end=anchor, periods=len(values), freq="h")
    return pd.DataFrame({"datetime": times, "subject": "nationwide", "load_mw": values})


@pytest.fixture(scope="module")
def trained():
    return task_type.train(PARAMS, _training_data())


def test_produces_the_high_load_alert_contract_and_trains_on_its_label() -> None:
    assert task_type.output_contracts == {"high_load_alert"}
    assert HIGH_LOAD_ALERT.label.window_days == WINDOW_DAYS


def test_requirements_cover_the_threshold_window_plus_the_longest_lag() -> None:
    requirements = task_type.requirements(PARAMS)

    assert requirements.weather is WeatherInput.FORECAST
    assert requirements.lookback_hours == WINDOW_DAYS * 24 + 168


def test_requirements_need_every_hour_of_the_threshold_window() -> None:
    """A 28-day threshold needs all 672 hourly loads before serving."""
    coverage = task_type.requirements(PARAMS).history_coverage

    assert coverage == HistoryCoverage(window_hours=672, min_valid_hours=672)


def test_anchors_whose_threshold_window_misses_one_hour_get_no_training_rows() -> None:
    data = _training_data()
    gap = data.load["datetime"].min() + pd.Timedelta(hours=200)
    gapped = data.load[data.load["datetime"] != gap]

    anchors = training_rows(PARAMS, replace(data, load=gapped))["anchor"]

    window = pd.Timedelta(hours=WINDOW_DAYS * 24 - 1)
    assert not anchors.between(gap, gap + window).any()
    assert (anchors == gap + window + pd.Timedelta(hours=1)).any()


def test_threshold_is_the_configured_quantile_of_the_window_ending_at_the_anchor(
    trained,
) -> None:
    """P90 of 1..672 MW (linear interpolation) is 1 + 0.9 * 671 = 604.9 MW."""
    anchor = pd.Timestamp(LAST_HOUR)
    window_values = [float(value) for value in range(1, WINDOW_DAYS * 24 + 1)]
    older_spike = [1_000_000.0] * 24
    load = _window_load(older_spike + window_values, anchor)

    predictions = trained.model.predict(_prediction_data(load))

    # 容差小於 float32 在 605 附近的間距，回應的門檻不得是 float32 捨入後的值。
    assert predictions["threshold_mw"].tolist() == pytest.approx(
        [P90_OF_THE_WINDOW] * HORIZON_HOURS, abs=1e-9
    )


def test_training_threshold_uses_no_load_after_the_anchor() -> None:
    data = _training_data()
    anchor = data.validation_start - pd.Timedelta(hours=48)
    later = data.load["datetime"] > anchor
    spiked = data.load.assign(load_mw=data.load["load_mw"].where(~later, 1_000_000.0))

    original = training_rows(PARAMS, data)
    changed = training_rows(PARAMS, _training_data(load=spiked))

    at_anchor = original[original["anchor"] == anchor]
    assert not at_anchor.empty
    pd.testing.assert_series_equal(
        changed.loc[changed["anchor"] == anchor, "threshold_mw"],
        at_anchor["threshold_mw"],
    )
    assert changed.loc[changed["anchor"] == anchor, "is_high_load"].all()


def test_training_rows_start_at_the_first_anchor_with_enough_threshold_window_hours() -> None:
    """The first anchor follows a complete 672-hour threshold window."""
    data = _training_data()

    rows = training_rows(PARAMS, data)

    assert rows["anchor"].min() == data.load["datetime"].min() + pd.Timedelta(hours=671)


def test_training_rows_describe_the_target_hour_by_its_lead_from_the_anchor() -> None:
    data = _training_data()
    load_at = data.load.set_index("datetime")["load_mw"]
    temperature_at = data.weather.set_index("datetime")["temperature"]
    anchor = data.load["datetime"].min() + pd.Timedelta(hours=700)

    rows = training_rows(PARAMS, data)
    from_anchor = rows[rows["anchor"] == anchor].sort_values("lead_hours")

    assert from_anchor["lead_hours"].tolist() == list(range(1, MAX_LEAD_HOURS + 1))
    assert (
        from_anchor["datetime"] - anchor == pd.to_timedelta(from_anchor["lead_hours"], "h")
    ).all()
    assert (from_anchor["hour"] == from_anchor["datetime"].dt.hour).all()
    float32_precision = {"rel": 1e-6}
    assert from_anchor["temperature"].tolist() == pytest.approx(
        temperature_at[from_anchor["datetime"]].tolist(), **float32_precision
    )
    assert from_anchor["load_mw_lag_24"].tolist() == pytest.approx(
        [load_at[anchor - pd.Timedelta(hours=24)]] * MAX_LEAD_HOURS, **float32_precision
    )
    assert from_anchor["anchor_load_mw"].tolist() == pytest.approx(
        [load_at[anchor]] * MAX_LEAD_HOURS, **float32_precision
    )


def test_training_features_are_float32_so_a_year_of_rows_fits_in_memory() -> None:
    """Each anchor spans 168 rows, so a year of hourly load yields over a million rows."""
    rows = training_rows(PARAMS, _training_data())

    identity = {"anchor", "datetime", "load_mw", "is_high_load"}
    features = rows.drop(columns=list(identity))
    assert not features.empty
    assert features.dtypes.eq(np.float32).all(), features.dtypes[features.dtypes != np.float32]


def test_load_barely_above_the_threshold_is_labelled_high_despite_float32_features() -> None:
    """P90 of 1..672 MW is 604.9 MW; 604.900005 MW exceeds it but rounds to the same float32."""
    anchor = pd.Timestamp(LAST_HOUR) - pd.Timedelta(hours=1)
    window_values = [float(value) for value in range(1, WINDOW_DAYS * 24 + 1)]
    load = _window_load([*window_values, 604.900005], pd.Timestamp(LAST_HOUR))
    _, weather = hourly_load_with_weather(len(load), LAST_HOUR)

    rows = training_rows(PARAMS, TrainingData(load, weather, pd.Timestamp(LAST_HOUR)))

    next_hour = rows[(rows["anchor"] == anchor) & (rows["lead_hours"] == 1)]
    assert next_hour["is_high_load"].tolist() == [True]


def test_trains_one_classifier_and_reports_precision_recall_f1(trained) -> None:
    assert set(trained.metrics) == {"precision", "recall", "f1"}
    assert trained.metrics["f1"] > 0.5


def test_predicts_one_row_per_weather_hour_in_weather_order(trained) -> None:
    data = _prediction_data(_training_data().load)

    predictions = trained.model.predict(data)

    assert predictions["datetime"].tolist() == data.weather["datetime"].tolist()
    assert predictions["probability"].between(0.0, 1.0).all()
    assert predictions["is_high_load"].tolist() == (predictions["probability"] >= 0.5).tolist()
    assert predictions["is_high_load"].map(type).eq(bool).all()


def test_prediction_beyond_the_trained_lead_range_fails(trained) -> None:
    data = _prediction_data(_training_data().load)
    far = data.weather.assign(
        datetime=data.weather["datetime"] + pd.Timedelta(hours=MAX_LEAD_HOURS)
    )

    with pytest.raises(ValueError, match="lead"):
        trained.model.predict(PredictionData(data.anchor, data.load_history, far, HORIZON_HOURS))


def test_missing_weather_field_fails_instead_of_using_a_constant(trained) -> None:
    data = _prediction_data(_training_data().load)
    without_humidity = data.weather.drop(columns=["relative_humidity"])

    with pytest.raises(KeyError, match="relative_humidity"):
        trained.model.predict(
            PredictionData(data.anchor, data.load_history, without_humidity, HORIZON_HOURS)
        )


def _save_declared(model, directory: Path, task_id: str = "high_load_alert") -> Path:
    platform_artifact(deployed_task(task_id), model, _training_data(), as_of=LAST_HOUR).save(
        directory
    )
    return directory


def _edit_declaration(directory: Path, edit) -> Declaration:
    path = directory / DECLARATION_FILE
    raw = json.loads(path.read_text(encoding="utf-8"))
    edit(raw)
    path.write_text(json.dumps(raw), encoding="utf-8")
    return Declaration.from_json(path.read_text(encoding="utf-8"))


def _feature(raw: dict, kind: str) -> dict:
    return next(feature for feature in raw["features"] if feature["kind"] == kind)


def test_saved_model_reloads_with_identical_predictions(trained, tmp_path: Path) -> None:
    data = _prediction_data(_training_data().load)

    reloaded = read_artifact(_save_declared(trained.model, tmp_path / "model"))

    pd.testing.assert_frame_equal(reloaded.predict(data), trained.model.predict(data))
    assert sorted(path.name for path in (tmp_path / "model").iterdir()) == [
        "declaration.json",
        "model.txt",
    ]


def test_loading_another_task_types_model_fails(tmp_path: Path) -> None:
    recursive = get_task_type("recursive_regression")
    load, weather = hourly_load_with_weather(24 * 10, LAST_HOUR)
    params = recursive.params_model.model_validate(
        {"lags": [1], "rolling_windows": [6], "model": PARAMS.model.model_dump()}
    )
    split = pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=1)
    model = recursive.train(params, TrainingData(load, weather, split)).model
    directory = _save_declared(model, tmp_path / "m", DYNAMIC_HORIZON_FORECAST)
    declaration = Declaration.from_json((directory / DECLARATION_FILE).read_text("utf-8"))

    with pytest.raises(ValueError, match="cannot interpret feature kind 'load_lag'"):
        task_type.load(directory, declaration)


def test_validation_split_after_all_rows_reports_no_metrics_so_health_warns() -> None:
    """No validation rows means no measured metrics; reporting zero would hide an unvalidated model."""
    after_last_row = pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=1)
    thresholds = HIGH_LOAD_ALERT.health_model.model_validate(HEALTH)

    result = task_type.train(PARAMS, _training_data(validation_start=after_last_row))

    assert result.metrics == {}
    assert HIGH_LOAD_ALERT.assess_health(thresholds, result.metrics).status is HealthStatus.WARNING


def test_validation_split_before_all_rows_refuses_to_train() -> None:
    before_first_row = pd.Timestamp(LAST_HOUR) - pd.Timedelta(days=30)

    with pytest.raises(ValueError, match="No training rows"):
        task_type.train(PARAMS, _training_data(validation_start=before_first_row))


def test_labels_of_a_single_class_refuse_to_train() -> None:
    flat, _ = hourly_load_with_weather(TRAINING_HOURS, LAST_HOUR)

    with pytest.raises(ValueError, match="single class"):
        task_type.train(PARAMS, _training_data(load=flat.assign(load_mw=30000.0)))


def test_predictions_do_not_depend_on_rows_order_of_load_history(trained) -> None:
    data = _prediction_data(_training_data().load)
    shuffled = data.load_history.sample(frac=1.0, random_state=0)

    result = trained.model.predict(
        PredictionData(data.anchor, shuffled, data.weather, HORIZON_HOURS)
    )

    np.testing.assert_allclose(result["probability"], trained.model.predict(data)["probability"])


def test_day_off_recipe_describes_each_target_hour_by_its_own_date() -> None:
    """From a workday anchor, targets on the 10-09 substitute holiday are days off, 10-08 is not."""
    params = DirectClassificationParams.model_validate({**PARAMS.model_dump(), "day_off": True})
    load, weather = hourly_load_with_weather(TRAINING_HOURS, datetime(2026, 10, 10, 23, 0))

    rows = training_rows(params, TrainingData(load, weather, load["datetime"].iloc[-1]))

    from_anchor = rows[rows["anchor"] == pd.Timestamp("2026-10-07 23:00")]
    by_target = dict(
        zip(from_anchor["datetime"].dt.strftime("%m-%d %H"), from_anchor["is_day_off"])
    )
    assert by_target["10-08 12"] == 0
    assert by_target["10-09 00"] == 1
    assert by_target["10-09 23"] == 1
    assert "is_day_off" not in training_rows(PARAMS, _training_data()).columns


@pytest.mark.parametrize(
    "edit",
    [
        lambda raw: _feature(raw, "anchor_load_lag")["params"].update(hours=[1]),
        lambda raw: _feature(raw, "anchor_load_rolling")["params"].update(windows=[6, 24, 48]),
        lambda raw: raw["features"].append({"kind": "day_off", "params": {}}),
        lambda raw: _feature(raw, "weather")["params"].update(fields=["relative_humidity"]),
    ],
)
def test_a_declaration_whose_recipe_disagrees_with_the_model_file_is_refused(
    trained, tmp_path: Path, edit
) -> None:
    """Lookback follows the declared recipe: a recipe without lag 168 would read less history."""
    directory = _save_declared(trained.model, tmp_path / "artifact")
    declaration = _edit_declaration(directory, edit)

    with pytest.raises(ValueError, match="recipe yields"):
        task_type.load(directory, declaration)


def test_the_declared_alert_probability_decides_the_verdict_without_retraining(
    trained, tmp_path: Path
) -> None:
    data = _prediction_data(_training_data().load)
    directory = _save_declared(trained.model, tmp_path / "artifact")
    declaration = _edit_declaration(
        directory, lambda raw: raw["task_type_params"].update(alert_probability=1e-9)
    )

    predictions = task_type.load(directory, declaration).predict(data)

    assert trained.model.predict(data)["is_high_load"].tolist() != [True] * HORIZON_HOURS
    assert predictions["is_high_load"].tolist() == [True] * HORIZON_HOURS


def test_a_declaration_without_an_alert_probability_is_refused(trained, tmp_path: Path) -> None:
    directory = _save_declared(trained.model, tmp_path / "artifact")
    declaration = _edit_declaration(directory, lambda raw: raw["task_type_params"].clear())

    with pytest.raises(ValueError, match="alert_probability"):
        task_type.load(directory, declaration)


def test_list_order_in_the_declaration_does_not_stop_a_model_serving(
    trained, tmp_path: Path
) -> None:
    data = _prediction_data(_training_data().load)
    directory = _save_declared(trained.model, tmp_path / "artifact")

    def reorder(raw: dict) -> None:
        _feature(raw, "anchor_load_lag")["params"]["hours"].reverse()
        _feature(raw, "weather")["params"]["fields"].reverse()
        raw["inputs"]["weather"]["fields"].reverse()

    declaration = _edit_declaration(directory, reorder)

    reloaded = task_type.load(directory, declaration)

    pd.testing.assert_frame_equal(reloaded.predict(data), trained.model.predict(data))
    assert task_type.serving_requirements(declaration) == task_type.requirements(PARAMS)
