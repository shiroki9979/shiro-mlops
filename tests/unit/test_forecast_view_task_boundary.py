"""Which ML task issues forecasts, has a track record that monitoring reads, or feeds the Forecast
View is the task definition's choice, never a task-id comparison."""

from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "shiro_mlops"
# Feast export stays bound to the dynamic horizon forecast (#104). Schema migration
# backfills historical rows to that task; it is not a runtime branch.
ALLOWED = {
    SRC / "pipelines" / "assets.py",
    SRC / "core" / "schema_migrations.py",
    SRC / "ml_tasks" / "deployed.py",
}


def test_src_does_not_branch_on_the_dynamic_horizon_forecast_id() -> None:
    offenders = [
        str(path.relative_to(SRC.parents[1]))
        for path in SRC.rglob("*.py")
        if path not in ALLOWED
        and (
            "DYNAMIC_HORIZON_FORECAST" in path.read_text(encoding="utf-8")
            or "dynamic_horizon_forecast" in path.read_text(encoding="utf-8")
        )
    ]

    assert offenders == []
