"""Task definition loading: tomllib + two-stage Pydantic validation, failing at load time."""

from pathlib import Path

import pytest

from shiro_mlops.core.config import settings
from shiro_mlops.data.cwa_client import DEFAULT_CWA_LOCATIONS
from shiro_mlops.ml_tasks.definition import (
    TaskDefinitionError,
    build_weather_spec,
    load_task_definition,
    load_task_definitions,
    require_training,
)

VALID_DEFINITION = """
task_id = "{task_id}"
subject = "nationwide"
target = "hourly_actual_load"
output_contract = "{output_contract}"
stale_anchor_max_lag_hours = {stale_lag}

[schedule]
monitoring = "0 * * * *"

[health]
max_mape = 10.0

[training]
task_type = "recursive_regression"
schedule = "{training_cron}"

[training.weather]
reference_points = {reference_points}
fields = ["temperature", "relative_humidity"]

[training.policies]
min_training_hours = 672

[training.params]
lags = [1, 2, 24]
rolling_windows = [6]

[training.params.model]
n_estimators = 100
learning_rate = 0.05
num_leaves = 31
"""


def _write(tmp_path: Path, text: str, name: str = "sample_task") -> Path:
    path = tmp_path / f"{name}.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _definition(**overrides: str) -> str:
    values = {
        "task_id": "sample_task",
        "reference_points": '["Taipei"]',
        "stale_lag": "3",
        "training_cron": "0 0 * * *",
        "output_contract": "load_curve",
    }
    return VALID_DEFINITION.format(**(values | overrides))


def test_every_task_config_at_the_repo_root_is_valid_and_named_after_its_task() -> None:
    """Task configs live outside src/, so adding one needs no platform change or image rebuild."""
    paths = sorted(settings.tasks_dir.glob("*.toml"))

    loaded = {path.stem: load_task_definition(path, DEFAULT_CWA_LOCATIONS) for path in paths}

    assert {"dynamic_horizon_forecast", "high_load_alert", "load_pattern_anomaly"} <= set(loaded)
    assert all(task.task_id == stem for stem, task in loaded.items())


def test_shipped_definition_describes_the_dynamic_horizon_forecast() -> None:
    tasks = load_task_definitions(settings.tasks_dir, DEFAULT_CWA_LOCATIONS)
    task = tasks["dynamic_horizon_forecast"]
    training = require_training(task)

    assert training.task_type == "recursive_regression"
    assert task.output_contract == "load_curve"
    assert task.downstream.issued_forecast is True
    assert task.downstream.forecast_view is True
    assert task.subject == "nationwide"
    assert task.target == "hourly_actual_load"
    assert [point.location for point in training.weather.reference_points] == [
        DEFAULT_CWA_LOCATIONS["Taipei"]
    ]
    assert training.weather.fields == ("temperature", "relative_humidity")
    assert training.policies.min_training_hours == 672
    assert task.stale_anchor_max_lag_hours == 3
    assert training.params.lags == [1, 2, 24, 48, 168]
    assert training.params.rolling_windows == [6, 24]
    assert training.schedule == "0 0 * * *"
    assert task.schedule.monitoring == "0 * * * *"
    assert task.health.max_mape == 10.0


def test_shipped_definition_describes_the_high_load_alert() -> None:
    """The P90 threshold needs a complete prior 28-day window for each label, so training needs twice that span."""
    task = load_task_definitions(settings.tasks_dir, DEFAULT_CWA_LOCATIONS)["high_load_alert"]
    training = require_training(task)

    assert training.task_type == "direct_classification"
    assert task.output_contract == "high_load_alert"
    assert task.subject == "nationwide"
    assert [point.location for point in training.weather.reference_points] == [
        DEFAULT_CWA_LOCATIONS["Taipei"]
    ]
    assert training.weather.fields == ("temperature", "relative_humidity")
    assert training.policies.min_training_hours == 1344
    # 365 日的標籤，加上第一個標籤之前的 28 日門檻窗。
    assert training.policies.max_training_hours == (365 + 28) * 24
    assert task.stale_anchor_max_lag_hours == 3
    assert training.params.lookback_hours >= 672 + max(training.params.lags)
    assert task.health.min_precision > 0.0
    assert task.health.min_recall > 0.0
    assert task.health.min_f1 > 0.0
    assert task.downstream.issued_forecast is False
    assert task.downstream.forecast_view is False


def test_shipped_anomaly_detection_flags_anomalies() -> None:
    task = load_task_definitions(settings.tasks_dir, DEFAULT_CWA_LOCATIONS)["load_pattern_anomaly"]

    assert require_training(task).task_type == "unsupervised_reconstruction"
    assert task.output_contract == "anomaly_flag"
    assert task.downstream.issued_forecast is False
    assert task.downstream.forecast_view is False


def test_unknown_output_contract_is_rejected_with_the_defined_names(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition(output_contract="load_shape"))

    with pytest.raises(TaskDefinitionError, match=r"output_contract: .*'load_curve'"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_output_contract_the_task_type_cannot_produce_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition(output_contract="anomaly_flag"))

    with pytest.raises(
        TaskDefinitionError, match="recursive_regression cannot produce output contract"
    ):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_missing_output_contract_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition().replace('output_contract = "load_curve"\n', ""))

    with pytest.raises(TaskDefinitionError, match="output_contract"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_shipped_tasks_train_at_distinct_times() -> None:
    """Stagger task training because each run reads full history and competes for database and CPU capacity."""
    tasks = load_task_definitions(settings.tasks_dir, DEFAULT_CWA_LOCATIONS)

    crons = {task_id: require_training(task).schedule for task_id, task in tasks.items()}

    assert len(set(crons.values())) == len(crons), crons
    assert crons["load_pattern_anomaly"] == "0 1 * * *"


def test_stale_anchor_lag_is_a_serving_rule_outside_training(tmp_path: Path) -> None:
    """Pinned-only tasks need it too, so it cannot move into [training] with the other policies."""
    text = _definition().replace(
        "min_training_hours = 672\n", "min_training_hours = 672\nstale_anchor_max_lag_hours = 3\n"
    )
    path = _write(tmp_path, text)

    with pytest.raises(
        TaskDefinitionError, match=r"training\.policies\.stale_anchor_max_lag_hours"
    ):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_gate_tolerance_defaults_to_five_percent(tmp_path: Path) -> None:
    task = load_task_definition(_write(tmp_path, _definition()), DEFAULT_CWA_LOCATIONS)

    assert task.gate.tolerance == 0.05


def test_gate_tolerance_is_read_from_the_gate_table(tmp_path: Path) -> None:
    text = _definition().replace("[health]\n", "[gate]\ntolerance = 0.1\n\n[health]\n")

    task = load_task_definition(_write(tmp_path, text), DEFAULT_CWA_LOCATIONS)

    assert task.gate.tolerance == 0.1


@pytest.mark.parametrize("tolerance", ["-0.01", "1.0"])
def test_gate_tolerance_outside_zero_to_one_is_rejected(tmp_path: Path, tolerance: str) -> None:
    text = _definition().replace("[health]\n", f"[gate]\ntolerance = {tolerance}\n\n[health]\n")

    with pytest.raises(TaskDefinitionError, match=r"gate\.tolerance"):
        load_task_definition(_write(tmp_path, text), DEFAULT_CWA_LOCATIONS)


def test_a_validation_fraction_is_rejected_since_the_validation_window_is_fixed(
    tmp_path: Path,
) -> None:
    text = _definition().replace(
        "min_training_hours = 672\n", "min_training_hours = 672\nvalidation_fraction = 0.2\n"
    )

    with pytest.raises(TaskDefinitionError, match="validation_fraction"):
        load_task_definition(_write(tmp_path, text), DEFAULT_CWA_LOCATIONS)


def test_platform_training_fields_outside_training_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, 'task_type = "recursive_regression"\n' + _definition())

    with pytest.raises(TaskDefinitionError, match="task_type"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_missing_required_field_names_file_and_field(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition().replace('subject = "nationwide"\n', ""))

    with pytest.raises(TaskDefinitionError, match="subject") as error:
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert error.value.path == path


def test_missing_task_type_param_names_the_params_field(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition().replace("rolling_windows = [6]\n", ""))

    with pytest.raises(TaskDefinitionError, match=r"training\.params\.rolling_windows"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_a_task_may_declare_a_subset_of_the_weather_fields(tmp_path: Path) -> None:
    """Prediction weather fields follow weather.fields without a fixed task-type field set."""
    only_temperature = _definition().replace(
        'fields = ["temperature", "relative_humidity"]', 'fields = ["temperature"]'
    )
    path = _write(tmp_path, only_temperature)

    task = load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert require_training(task).weather.fields == ("temperature",)


def test_a_weather_field_listed_twice_is_rejected_at_load(tmp_path: Path) -> None:
    """A repeated field would otherwise surface as a shape error in the middle of training."""
    repeated = _definition().replace(
        'fields = ["temperature", "relative_humidity"]', 'fields = ["temperature", "temperature"]'
    )
    path = _write(tmp_path, repeated)

    with pytest.raises(TaskDefinitionError, match=r"training\.weather.*field.*more than once"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_issued_forecast_defaults_to_off_when_downstream_is_omitted(tmp_path: Path) -> None:
    task = load_task_definition(_write(tmp_path, _definition()), DEFAULT_CWA_LOCATIONS)

    assert task.downstream.issued_forecast is False
    assert task.downstream.forecast_view is False


def test_a_load_curve_task_may_opt_into_issued_forecasts(tmp_path: Path) -> None:
    text = _definition() + "\n[downstream]\nissued_forecast = true\n"
    task = load_task_definition(_write(tmp_path, text), DEFAULT_CWA_LOCATIONS)

    assert task.downstream.issued_forecast is True


@pytest.mark.parametrize("task_id", ["high_load_alert", "load_pattern_anomaly"])
def test_a_task_that_does_not_promise_a_load_curve_cannot_issue_forecasts(
    tmp_path: Path, task_id: str
) -> None:
    shipped = (settings.tasks_dir / f"{task_id}.toml").read_text(encoding="utf-8")
    path = tmp_path / f"{task_id}.toml"
    path.write_text(shipped + "\n[downstream]\nissued_forecast = true\n", encoding="utf-8")

    with pytest.raises(TaskDefinitionError, match=r"downstream\.issued_forecast:.*load_curve"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


@pytest.mark.parametrize("field", ["issued_forecast", "forecast_view"])
@pytest.mark.parametrize("not_a_boolean", ['"yes"', "1"])
def test_a_downstream_field_accepts_only_a_toml_boolean(
    tmp_path: Path, field: str, not_a_boolean: str
) -> None:
    settings_by_field = {"issued_forecast": "true", "forecast_view": "true"} | {
        field: not_a_boolean
    }
    lines = "\n".join(f"{name} = {value}" for name, value in settings_by_field.items())
    path = _write(tmp_path, f"{_definition()}\n[downstream]\n{lines}\n")

    with pytest.raises(TaskDefinitionError, match=rf"downstream\.{field}: .*valid boolean"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_forecast_view_requires_issued_forecast(tmp_path: Path) -> None:
    text = _definition() + "\n[downstream]\nforecast_view = true\n"
    path = _write(tmp_path, text)

    with pytest.raises(TaskDefinitionError, match=r"downstream\.forecast_view:.*issued_forecast"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_a_load_curve_task_may_name_the_forecast_view(tmp_path: Path) -> None:
    text = _definition() + "\n[downstream]\nissued_forecast = true\nforecast_view = true\n"
    task = load_task_definition(_write(tmp_path, text), DEFAULT_CWA_LOCATIONS)

    assert task.downstream.forecast_view is True


def test_two_tasks_naming_the_forecast_view_fail_to_load_and_list_both(tmp_path: Path) -> None:
    downstream = "\n[downstream]\nissued_forecast = true\nforecast_view = true\n"
    _write(tmp_path, _definition() + downstream, name="sample_task")
    _write(tmp_path, _definition(task_id="other_task") + downstream, name="other_task")

    with pytest.raises(TaskDefinitionError, match=r"forecast_view.*other_task.*sample_task"):
        load_task_definitions(tmp_path, DEFAULT_CWA_LOCATIONS)


def test_at_most_one_shipped_task_names_the_forecast_view() -> None:
    tasks = load_task_definitions(settings.tasks_dir, DEFAULT_CWA_LOCATIONS)
    named = [task_id for task_id, task in tasks.items() if task.downstream.forecast_view]

    assert named == ["dynamic_horizon_forecast"]


def test_unknown_task_type_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition().replace("recursive_regression", "time_travel"))

    with pytest.raises(TaskDefinitionError, match=r"training\.task_type.*time_travel"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_unknown_weather_reference_point_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition(reference_points='["Atlantis"]'))

    with pytest.raises(TaskDefinitionError, match=r"training\.weather\.reference_points.*Atlantis"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_weighted_reference_points_resolve_with_their_weights(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _definition(
            reference_points='["Taipei", "Taichung", "Kaohsiung"]\nweights = [0.5, 0.3, 0.2]'
        ),
    )

    task = load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert [
        (point.location.alias, point.weight)
        for point in require_training(task).weather.reference_points
    ] == [
        ("Taipei", 0.5),
        ("Taichung", 0.3),
        ("Kaohsiung", 0.2),
    ]


@pytest.mark.parametrize("weather", ['["Taipei"]', '["Taipei"]\nweights = [1.0]'])
def test_single_reference_point_has_weight_one(tmp_path: Path, weather: str) -> None:
    path = _write(tmp_path, _definition(reference_points=weather))

    task = load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert [
        (point.location, point.weight) for point in require_training(task).weather.reference_points
    ] == [(DEFAULT_CWA_LOCATIONS["Taipei"], 1.0)]


@pytest.mark.parametrize(
    ("weather", "message"),
    [
        ('["Taipei", "Kaohsiung"]', "weights"),
        ('["Taipei", "Kaohsiung"]\nweights = [0.6, 0.6]', "sum to 1"),
        ('["Taipei", "Kaohsiung"]\nweights = [1.2, -0.2]', "greater than 0"),
        ('["Taipei", "Kaohsiung"]\nweights = [0.0, 1.0]', "greater than 0"),
        ('["Taipei", "Kaohsiung"]\nweights = [1.0]', "one weight per reference point"),
        ('["Taipei", "Taipei"]\nweights = [0.5, 0.5]', "more than once"),
    ],
)
def test_invalid_reference_point_weights_fail_at_load(
    tmp_path: Path, weather: str, message: str
) -> None:
    path = _write(tmp_path, _definition(reference_points=weather))

    with pytest.raises(TaskDefinitionError, match=f"training\\.weather.*{message}"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_weather_spec_built_outside_a_task_file_resolves_weights() -> None:
    weather = build_weather_spec(
        ["Taipei", "Taichung", "Kaohsiung"],
        [0.5, 0.3, 0.2],
        ["temperature"],
        DEFAULT_CWA_LOCATIONS,
    )

    assert [(point.location.alias, point.weight) for point in weather.reference_points] == [
        ("Taipei", 0.5),
        ("Taichung", 0.3),
        ("Kaohsiung", 0.2),
    ]
    assert weather.fields == ("temperature",)


@pytest.mark.parametrize(
    ("points", "weights", "message"),
    [
        (["Taipei", "Kaohsiung"], [0.6, 0.6], "sum to 1"),
        (["Taipei", "Kaohsiung"], None, "need weights"),
        (["Taipei", "Atlantis"], [0.5, 0.5], "Atlantis"),
    ],
)
def test_weather_spec_built_outside_a_task_file_uses_the_task_file_rules(
    points: list[str], weights: list[float] | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        build_weather_spec(points, weights, ["temperature"], DEFAULT_CWA_LOCATIONS)


def test_task_id_must_match_the_file_name(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition(task_id="other_task"))

    with pytest.raises(TaskDefinitionError, match="task_id.*sample_task"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_non_positive_stale_anchor_lag_is_rejected(tmp_path: Path) -> None:
    """A nonpositive stale-anchor lag would silently reject every forecast."""
    path = _write(tmp_path, _definition(stale_lag="0"))

    with pytest.raises(TaskDefinitionError, match="^Invalid .*: stale_anchor_max_lag_hours"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_training_window_shorter_than_the_minimum_accumulation_is_rejected(
    tmp_path: Path,
) -> None:
    """A window below the minimum accumulation could never hold the history training waits for."""
    text = _definition().replace(
        "min_training_hours = 672", "min_training_hours = 672\nmax_training_hours = 671"
    )
    path = _write(tmp_path, text)

    with pytest.raises(
        TaskDefinitionError, match=r"training\.policies.*max_training_hours.*min_training_hours"
    ):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_training_window_is_unbounded_unless_declared(tmp_path: Path) -> None:
    task = load_task_definition(_write(tmp_path, _definition()), DEFAULT_CWA_LOCATIONS)

    assert require_training(task).policies.max_training_hours is None


def test_malformed_toml_names_the_file(tmp_path: Path) -> None:
    path = _write(tmp_path, "task_id = ")

    with pytest.raises(TaskDefinitionError) as error:
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert error.value.path == path


def test_missing_monitoring_schedule_is_rejected(tmp_path: Path) -> None:
    text = _definition().replace('[schedule]\nmonitoring = "0 * * * *"\n', "")
    path = _write(tmp_path, text)

    with pytest.raises(TaskDefinitionError, match="schedule"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


@pytest.mark.parametrize("cron", ["0 24 * * *", "every day", "0 0 * *", "*/0 * * * *"])
def test_invalid_training_cron_names_the_schedule_field(tmp_path: Path, cron: str) -> None:
    path = _write(tmp_path, _definition(training_cron=cron))

    with pytest.raises(TaskDefinitionError, match=r"training\.schedule"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


@pytest.mark.parametrize("cron", ["*/15 8-18 * * 1-5", "0,30 0 1 1,6 *"])
def test_cron_lists_ranges_and_steps_are_accepted(tmp_path: Path, cron: str) -> None:
    task = load_task_definition(
        _write(tmp_path, _definition(training_cron=cron)), DEFAULT_CWA_LOCATIONS
    )

    assert require_training(task).schedule == cron


def test_missing_health_threshold_names_the_health_field(tmp_path: Path) -> None:
    path = _write(tmp_path, _definition().replace("max_mape = 10.0\n", ""))

    with pytest.raises(TaskDefinitionError, match=r"health\.max_mape"):
        load_task_definition(path, DEFAULT_CWA_LOCATIONS)


def test_a_task_without_training_loads_as_one_only_a_pin_can_serve(tmp_path: Path) -> None:
    """Its output contract still validates [health]; the platform never trains it (ADR-0020 §2.5)."""
    text = _definition()
    path = _write(tmp_path, text[: text.index("[training]")])

    task = load_task_definition(path, DEFAULT_CWA_LOCATIONS)

    assert task.training is None
    assert task.health.model_dump()["max_mape"] == 10.0
