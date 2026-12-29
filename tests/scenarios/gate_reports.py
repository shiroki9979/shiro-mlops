"""Evaluation gate reports of 54 synthetic scenarios, from whichever ``shiro_mlops`` is imported.

``python -m tests.scenarios.gate_reports --out <file.json>`` evaluates every load regime, task type
and opponent with the package and the task configs (``settings.tasks_dir``) of its environment.
``scripts/compare_gate_reports.py`` runs it once on the base commit's source and once on the working
tree's, and compares the two files. The scenarios are this tree's on both sides, so they use only
the gate's public API, and fail on a base that lacks a name they import.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pandas as pd

import shiro_mlops
from shiro_mlops.core.config import settings
from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.tasks import gate
from shiro_mlops.tasks.artifact import DeclaredModel, read_artifact
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.types.base import PredictionData, TaskModel
from tests.scenarios.gate_builders import (
    ARTIFACTS,
    AS_OF,
    FULL_WINDOW_CUTOFF,
    HIGH_LOAD_ALERT,
    HOURS_COVERING_THE_ALERT_LOOKBACK,
    LOAD_PATTERN_ANOMALY,
    SCHEDULED_WRITE_DELAY,
    DayOverDayJump,
    NeverHighLoad,
    ScaledActual,
    always_known,
    declaration_for,
    seed_load,
    seed_weather,
    trending_load,
)

SAMPLED_ORIGIN_STEP_HOURS = 5
"""Coprime with 24, so the sampled origins still fall on every hour of the day."""
FIRST_LATE_HOUR = pd.Timestamp(AS_OF - timedelta(days=16))
"""Load is late only after this hour, a day before the gate window starts."""

KnownAt = Callable[[pd.Timestamp], datetime]


def _late(known_at: KnownAt) -> KnownAt:
    return lambda hour: known_at(hour) if hour > FIRST_LATE_HOUR else always_known(hour)


def _on_schedule(hour: pd.Timestamp) -> datetime:
    return hour + SCHEDULED_WRITE_DELAY


def _zero_to_five_hours_late(hour: pd.Timestamp) -> datetime:
    """Alternates between lags serving accepts and lags it refuses as stale."""
    return hour + timedelta(hours=(hour.day * 5 + hour.hour // 6) % 6)


def _outage(start: datetime, end: datetime) -> KnownAt:
    """Load from ``start`` is known only once the outage is over at ``end``, all at once."""
    return lambda hour: end if start <= hour < end else always_known(hour)


def _backfilled(at: datetime) -> KnownAt:
    return lambda hour: max(at, _on_schedule(hour))


REGIMES: Mapping[str, KnownAt | None] = {
    "即時": always_known,
    "落後 1 小時": _late(_on_schedule),
    "落後 0–5 小時交錯（部分過舊）": _late(_zero_to_five_hours_late),
    "中斷 30 小時（部分過舊）": _outage(datetime(2026, 11, 19, 10), datetime(2026, 11, 20, 16)),
    "中斷至 11/25（只剩 6 日未過舊）": _outage(datetime(2026, 11, 16, 20), datetime(2026, 11, 25)),
    "全部過舊（落後 4 小時）": _late(lambda hour: hour + timedelta(hours=4)),
    "前 1 日沒有負載（之後補入）": _backfilled(AS_OF - timedelta(days=13)),
    "起點當下都沒有負載": lambda _hour: AS_OF,
    "資料庫沒有負載": None,
}
"""When each load hour becomes known; ``None`` stores no load at all."""


@dataclass(frozen=True)
class _RefusedTwiceADay:
    """``model`` refused at anchors 06:00 and 18:00, so the two sides are admitted at other origins."""

    model: TaskModel

    def predict(self, data: PredictionData) -> pd.DataFrame:
        if pd.Timestamp(data.anchor).hour % 12 == 6:
            raise TaskUnavailableError(f"refused at {data.anchor}")
        return self.model.predict(data)

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


def _golden(task_type: str) -> TaskModel:
    return read_artifact(ARTIFACTS / task_type / "format_v1").model


@dataclass(frozen=True)
class GatedTask:
    """A deployed task with the two models its scenarios pit, each built from the actual load.

    ``reference`` meets the naive baseline as the candidate, and ``challenger`` as its opponent.
    """

    task_id: str
    task_type: str
    reference: Callable[[pd.Series], TaskModel]
    challenger: Callable[[pd.Series], TaskModel]

    def contender(self, sha256: str, model: TaskModel) -> gate.Contender:
        declaration = declaration_for(self.task_type, self.task_id, FULL_WINDOW_CUTOFF)
        return gate.Contender(sha256, DeclaredModel(model, declaration))


TASKS: Mapping[str, GatedTask] = {
    "負載曲線": GatedTask(
        DYNAMIC_HORIZON_FORECAST,
        "recursive_regression",
        reference=lambda actual: ScaledActual(actual, 1.05),
        challenger=lambda actual: _RefusedTwiceADay(ScaledActual(actual, 1.02)),
    ),
    "高負載預警": GatedTask(
        HIGH_LOAD_ALERT,
        "direct_classification",
        reference=lambda _actual: _golden("direct_classification"),
        challenger=lambda _actual: _RefusedTwiceADay(NeverHighLoad()),
    ),
    "異常旗標": GatedTask(
        LOAD_PATTERN_ANOMALY,
        "unsupervised_reconstruction",
        reference=lambda _actual: DayOverDayJump(),
        challenger=lambda _actual: _golden("unsupervised_reconstruction"),
    ),
}


@dataclass(frozen=True)
class Scenario:
    """A load regime and a task, whose candidate meets a model (a hand-off) or the naive baseline."""

    regime: str
    task: str
    against_model: bool

    @property
    def name(self) -> str:
        opponent = "模型 / handoff" if self.against_model else "naive / platform"
        return f"{self.regime} / {self.task} / {opponent}"

    def match(self, actual: pd.Series) -> gate.GateMatch:
        gated = TASKS[self.task]
        task = deployed_task(gated.task_id)
        reference = gated.reference(actual)
        if not self.against_model:
            candidate = gated.contender("a" * 64, reference)
            return gate.GateMatch(task, candidate, None, Provenance.PLATFORM, AS_OF)
        return gate.GateMatch(
            task,
            candidate=gated.contender("a" * 64, gated.challenger(actual)),
            opponent=gated.contender("b" * 64, reference),
            provenance=Provenance.HANDOFF,
            as_of=AS_OF,
        )


SCENARIOS = tuple(
    Scenario(regime, task, against_model)
    for regime in REGIMES
    for task in TASKS
    for against_model in (False, True)
)


class SamplingNotAppliedError(RuntimeError):
    """The gate took its origins from elsewhere than ``gate.evaluation_window``."""


def scenario_report(scenario: Scenario, *, origin_step_hours: int) -> dict[str, Any]:
    """Every field of the ``gate_verdict`` row ``scenario`` gets on every ``origin_step_hours``-th origin."""
    load, weather = trending_load(HOURS_COVERING_THE_ALERT_LOOKBACK)
    known_at = REGIMES[scenario.regime]
    match = scenario.match(load.set_index("datetime")["load_mw"])
    with TemporaryDirectory() as directory:
        engine = get_timescale_engine(f"sqlite:///{directory}/gate.db")
        ensure_timescale_hypertables(engine)
        repository = TimeSeriesRepository(engine=engine, clock=lambda: always_known(AS_OF))
        seed_weather(repository, weather)
        if known_at is not None:
            seed_load(repository, load, known_at)
        runtime = TaskRuntime.from_composition_root(repository)
        evaluation = _evaluate_sampled(match, runtime, origin_step_hours)
        engine.dispose()
    row = evaluation.to_verdict(match.task.task_id, evaluated_at=AS_OF)
    return {field.name: getattr(row, field.name) for field in dataclasses.fields(row)}


def _evaluate_sampled(
    match: gate.GateMatch, runtime: TaskRuntime, step: int
) -> gate.GateEvaluation:
    if step == 1:
        return gate.evaluate_gate(match, runtime)
    whole_window = gate.evaluation_window
    sampled: list[int] = []

    def every_nth_origin(*args: Any, **kwargs: Any) -> tuple[pd.Timestamp, ...]:
        origins = whole_window(*args, **kwargs)[::step]
        sampled.append(len(origins))
        return origins

    with patch.object(gate, "evaluation_window", every_nth_origin):
        evaluation = gate.evaluate_gate(match, runtime)
    if sampled != [evaluation.origins]:
        raise SamplingNotAppliedError(
            f"Sampling every {step} hours did not take effect: the replaced "
            f"gate.evaluation_window returned {sampled or 'nothing (never called)'}, but the gate "
            f"evaluated {evaluation.origins} origins. Update tests/scenarios/gate_reports.py to "
            "where the gate gets its origins, or run with --every-hour."
        )
    return evaluation


def _report_or_name_the_failure(job: tuple[Scenario, int]) -> dict[str, Any]:
    scenario, step = job
    try:
        return scenario_report(scenario, origin_step_hours=step)
    except Exception as error:
        raise RuntimeError(f"Scenario {scenario.name!r} failed: {error}") from error


def _datetime_as_text(value: object) -> str:
    if isinstance(value, datetime):
        return str(value)
    raise TypeError(f"{value!r} in a gate report is neither JSON nor a datetime")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tests.scenarios.gate_reports",
        description="Evaluate the gate on synthetic scenarios and write every report as JSON.",
    )
    parser.add_argument("--out", type=Path, required=True, help="JSON file to write")
    parser.add_argument(
        "--every-hour",
        action="store_true",
        help=f"evaluate every origin instead of one every {SAMPLED_ORIGIN_STEP_HOURS} hours",
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=[scenario.name for scenario in SCENARIOS],
        metavar="SCENARIO",
        help="evaluate only this scenario; repeatable",
    )
    parser.add_argument("--jobs", type=int, default=1, help="scenarios evaluated at once")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Write the requested reports, or raise and leave no file at ``--out``."""
    args = _parse_args(argv)
    step = 1 if args.every_hour else SAMPLED_ORIGIN_STEP_HOURS
    scenarios = [s for s in SCENARIOS if args.only is None or s.name in args.only]
    args.out.unlink(missing_ok=True)
    with ProcessPoolExecutor(args.jobs) as pool:
        reports = list(pool.map(_report_or_name_the_failure, [(s, step) for s in scenarios]))
    result = {
        "source": str(shiro_mlops.__file__),
        "tasks_dir": str(settings.tasks_dir.resolve()),
        "origin_step_hours": step,
        "reports": {s.name: report for s, report in zip(scenarios, reports, strict=True)},
    }
    text = json.dumps(result, default=_datetime_as_text, ensure_ascii=False, indent=1)
    args.out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
