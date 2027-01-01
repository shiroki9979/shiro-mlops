"""Who has a forecast track record is the task definition, not a task-id comparison."""

from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "shiro_mlops"
TRACK_RECORD_MODULES = (
    SRC / "ml_tasks" / "monitoring.py",
    SRC / "pipelines" / "task_pipelines.py",
    SRC / "pipelines" / "forecast_track_record.py",
    SRC / "data" / "forecast_track_record.py",
)


def test_track_record_and_monitoring_do_not_branch_on_the_dynamic_horizon_forecast_id() -> None:
    offenders = [
        str(path.relative_to(SRC.parents[1]))
        for path in TRACK_RECORD_MODULES
        if "DYNAMIC_HORIZON_FORECAST" in path.read_text(encoding="utf-8")
        or "dynamic_horizon_forecast" in path.read_text(encoding="utf-8")
    ]

    assert offenders == []
