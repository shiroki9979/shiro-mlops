"""集中共用測試資料，避免測試模組互相依賴私有 builder。"""

import dataclasses
import json
import math
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
import pytest
from dagster import (
    AssetsDefinition,
    Definitions,
    JobDefinition,
    RetryPolicy,
    RunRequest,
    ScheduleDefinition,
    build_schedule_context,
    define_asset_job,
)
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from shiro_mlops.contracts.declaration import DECLARATION_FILE, DeclaredReferencePoint
from shiro_mlops.contracts.output_contracts import Score
from shiro_mlops.contracts.task_type import TaskModel
from shiro_mlops.core.config import settings
from shiro_mlops.core.constants import NATIONWIDE_SUBJECT
from shiro_mlops.core.datetime_utils import TAIWAN_TZ, taiwan_now
from shiro_mlops.core.schema_migrations import MIGRATIONS
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.cwa_client import (
    CWAForecastRelease,
    CWAObservationBatch,
    CWATownshipForecast,
)
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
    Verdict,
)
from shiro_mlops.data.handoff_store import HandoffStore, RecordedHandoff
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.taipower_regional_supply_demand import (
    TaipowerRegionalSupplyDemandSnapshot,
    parse_regional_supply_demand_csv,
)
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.data.taipower_supply_demand import (
    TaipowerSupplyDemandSnapshot,
    parse_supply_demand_payload,
)
from shiro_mlops.data.taipower_unit_generation import (
    TaipowerUnitGenerationBatch,
    TaipowerUnitGenerationSnapshot,
    parse_unit_generation_payload,
)
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.ml_tasks.artifact import DeclaredModel, platform_artifact, read_artifact
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.ml_tasks.gate import Contender, ContenderScore, GateEvaluation, GateMatch
from shiro_mlops.ml_tasks.model_store import SavedModel, store_directory
from shiro_mlops.ml_tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.ml_tasks.runner import TaskRuntime, fit_task, load_training_data
from shiro_mlops.pipelines.execution_origin import REEXECUTION_TAGS, RUN_KEY_TAG
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames
from shiro_mlops.service.data_explorer.dataset_query import DatasetQuery
from shiro_mlops.service.data_explorer.datasets import Dataset
from shiro_mlops.service.data_explorer.schemas import ListEnvelope
from tests.observations import FIXTURE_FETCHED_AT as FIXTURE_FETCHED_AT
from tests.observations import canonical_observation_batch as canonical_observation_batch

REPO_ROOT = Path(__file__).parents[1]
FIXTURES_DIR = Path(__file__).parent / "fixtures"
TAIWAN = ZoneInfo(TAIWAN_TZ)
# 測試資料視為在每個測試的 as_of 之前就已寫入，如同 serving 在 as_of 當下執行；
# 要模擬晚到的列：負載以較晚的 known_at 寫入，天氣與快照以較晚的抓取時刻寫入。
FIXTURE_WRITTEN_AT = datetime(2000, 1, 1)


def fixture_clock() -> datetime:
    """The write time of test fixture rows: before every ``as_of`` a test reads at."""
    return FIXTURE_WRITTEN_AT


# 人事行政總處公告的 2026 年辦公日曆中落在平日的 16 個放假日（含補假）；週末一律放假，
# 2026 年起不再有週六補班。
OFFICIAL_2026_WEEKDAY_DAYS_OFF = {
    "2026-01-01",
    "2026-02-16",
    "2026-02-17",
    "2026-02-18",
    "2026-02-19",
    "2026-02-20",
    "2026-02-27",
    "2026-04-03",
    "2026-04-06",
    "2026-05-01",
    "2026-06-19",
    "2026-09-25",
    "2026-09-28",
    "2026-10-09",
    "2026-10-26",
    "2026-12-25",
}


def rfc3339(value: datetime) -> str:
    """測試時間統一套用臺灣時區，避免各測試產生不同 offset 語意。"""
    return value.replace(tzinfo=TAIWAN).isoformat(timespec="seconds")


def explorer_pages(reader, params: dict[str, Any], *, max_pages: int = 20) -> list:
    """Follow a Data Explorer reader's cursors from the first page to the last.

    A cursor handed out twice fails at once; paging that never reaches the last page fails
    at ``max_pages`` instead of hanging.
    """
    pages = [reader.list(params)]
    seen_cursors: set[str] = set()
    while pages[-1].has_more:
        assert len(pages) < max_pages, f"cursor paging did not end within {max_pages} pages"
        cursor = pages[-1].next_cursor
        assert cursor is not None
        assert cursor not in seen_cursors, f"repeated cursor {cursor!r} after {len(pages)} pages"
        seen_cursors.add(cursor)
        pages.append(reader.list({**params, "cursor": cursor}))
    assert pages[-1].next_cursor is None
    return pages


def supply_demand_snapshot(
    observed_at: datetime | None = None,
) -> TaipowerSupplyDemandSnapshot:
    """共用正式 fixture，避免測試間複製或相依私有 builder。"""
    with (FIXTURES_DIR / "taipower_supply_demand_sample.json").open(encoding="utf-8") as file:
        payload = json.load(file)
    return parse_supply_demand_payload(
        payload,
        observed_at=observed_at or datetime(2026, 9, 5, 17, 30),
    )


def regional_supply_demand_snapshots(
    observed_at: datetime | None = None,
) -> list[TaipowerRegionalSupplyDemandSnapshot]:
    """共用正式 fixture，避免測試間複製或相依私有 builder。"""
    csv_text = (FIXTURES_DIR / "taipower_regional_supply_demand_sample.csv").read_text(
        encoding="utf-8"
    )
    return parse_regional_supply_demand_csv(
        csv_text,
        observed_at=observed_at or datetime(2026, 9, 5, 17, 30),
    )


def unit_generation_batch(
    observed_at: datetime | None = None,
) -> TaipowerUnitGenerationBatch:
    """共用正式 fixture，避免測試間複製或相依私有 builder。"""
    with (FIXTURES_DIR / "taipower_unit_generation_sample.json").open(encoding="utf-8") as file:
        payload = json.load(file)
    return parse_unit_generation_payload(
        payload,
        observed_at=observed_at or datetime(2026, 9, 5, 17, 30),
    )


def unit_snapshots(
    repo: TimeSeriesRepository, observed_at: datetime
) -> list[TaipowerUnitGenerationSnapshot]:
    """The unit snapshots stored for ``observed_at``; empty when no batch was written."""
    batch = repo.unit_generation_store.fetch(observed_at)
    return [] if batch is None else list(batch.snapshots)


def township_forecast(
    valid_from: datetime,
    temperature_c: float,
    *,
    valid_to: datetime | None = None,
    relative_humidity_pct: float | None = None,
) -> CWATownshipForecast:
    """集中預報測試預設值，讓個別測試只呈現契約差異。"""
    return CWATownshipForecast(
        valid_from=pd.Timestamp(valid_from),
        valid_to=pd.Timestamp(valid_to or valid_from),
        geocode="63000050",
        location_name="臺北",
        temperature_c=temperature_c,
        dew_point_c=None,
        apparent_temperature_c=None,
        relative_humidity_pct=relative_humidity_pct,
        probability_of_precipitation_pct=None,
        wind_speed_m_s=None,
        wind_direction=None,
    )


def forecast_release(
    issued_at: datetime,
    forecasts: tuple[CWATownshipForecast, ...],
    *,
    raw_payload: dict[str, Any] | None = None,
    fetched_at: datetime | None = None,
) -> CWAForecastRelease:
    """集中 release 識別與完整度預設值，讓分頁測試聚焦版本行為；未指定時視為發布當下抓到。"""
    return CWAForecastRelease(
        dataset_id="F-D0047-089",
        issued_at=pd.Timestamp(issued_at),
        source_updated_at=pd.Timestamp(issued_at),
        fetched_at=fetched_at or issued_at,
        missing_geocodes=(),
        raw_payload=raw_payload or {},
        forecasts=forecasts,
    )


def store_regional_snapshots(
    engine: Engine, snapshots: list[TaipowerRegionalSupplyDemandSnapshot], *, known_at: datetime
) -> None:
    """Store regional snapshots of a response fetched at ``known_at``."""
    TaipowerRegionalSupplyDemandRepository(engine, auto_init=False).upsert(
        snapshots, fetched_at=known_at
    )


def derived_hourly_load(hours: int, last_hour: datetime) -> pd.DataFrame:
    """Contiguous derived hourly load ending at ``last_hour``, known before any test reads it."""
    times = pd.date_range(end=last_hour, periods=hours, freq="h")
    return pd.DataFrame(
        {
            "datetime": times,
            "load_mw": [30000.0 + i for i in range(hours)],
            "known_at": FIXTURE_WRITTEN_AT,
        }
    )


class _ModelFilesDouble:
    """A task model whose saved files stand in for a trained one; presence checks never load it."""

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True)
        (directory / "model.txt").write_text("trained", encoding="utf-8")


def train_declared(task: TaskDefinition, runtime: TaskRuntime, *, as_of: datetime) -> DeclaredModel:
    """Train ``task`` on data known at ``as_of`` and declare it as platform training would."""
    data = load_training_data(task, runtime, as_of=as_of)
    return platform_artifact(task, fit_task(task, data).model, data, as_of=as_of)


def redeclare_weather(model: DeclaredModel, task: TaskDefinition) -> DeclaredModel:
    """``model`` declared to read the weighted weather of ``task``'s reference points."""
    points = tuple(
        DeclaredReferencePoint(alias=point.location.alias, weight=point.weight)
        for point in require_training(task).weather.reference_points
    )
    inputs = model.declaration.inputs
    weather = inputs.weather.model_copy(update={"reference_points": points})
    declaration = model.declaration.model_copy(
        update={"inputs": inputs.model_copy(update={"weather": weather})}
    )
    return dataclasses.replace(model, declaration=declaration)


def declared_for(model: TaskModel, task_id: str) -> TaskModel:
    """``model``, a ``DeclaredModel``, declared for the copy of its task named ``task_id``."""
    assert isinstance(model, DeclaredModel)
    return dataclasses.replace(
        model, declaration=model.declaration.model_copy(update={"task_id": task_id})
    )


def store_named_model(root: Path, task_id: str, name: str) -> str:
    """Store a model directory whose only file says ``name``; return its SHA-256.

    It cannot be loaded: for tests that only ask which directories are stored.
    """
    with TemporaryDirectory() as directory:
        source = Path(directory) / "model"
        source.mkdir()
        (source / "model.txt").write_text(name, encoding="utf-8")
        return store_directory(root, task_id, source).sha256


def golden_model(**declared: Any) -> DeclaredModel:
    """The golden ``recursive_regression`` model, as training would hand it over unsaved.

    ``declared`` replaces top-level fields of its declaration, as in ``store_golden_artifact``,
    but takes the parsed values (a ``datetime``, not its text).
    """
    golden = read_artifact(FIXTURES_DIR / "artifacts" / "recursive_regression" / "format_v1")
    return dataclasses.replace(golden, declaration=golden.declaration.model_copy(update=declared))


def store_golden_artifact(root: Path, task_id: str, **declared: Any) -> str:
    """Store a copy of the golden ``recursive_regression`` artifact; return its SHA-256.

    ``declared`` replaces top-level fields of its declaration, which also makes copies
    distinct. Unless it breaks a rule, the copy is servable for ``dynamic_horizon_forecast``.
    """
    golden = FIXTURES_DIR / "artifacts" / "recursive_regression" / "format_v1"
    with TemporaryDirectory() as directory:
        source = Path(directory) / "artifact"
        shutil.copytree(golden, source)
        path = source / DECLARATION_FILE
        declaration = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**declaration, **declared}), encoding="utf-8")
        return store_directory(root, task_id, source).sha256


def handoff_provenance(**fields: str) -> dict[str, str]:
    """The provenance a hand-off package declares; ``fields`` overrides any the test is about."""
    return {
        "origin": "handoff",
        "freeze_sha256": "f" * 64,
        "frozen_at": "2026-09-21T00:00:00",
        "source_revision": "a" * 40,
        "study_directory": "lab/2026-09-21-recipe-study",
        **fields,
    }


def gate_verdict(
    task_id: str,
    candidate: str,
    opponent: str | None = None,
    verdict: Verdict = Verdict.PASSED,
    *,
    provenance: Provenance = Provenance.PLATFORM,
    at: datetime,
    **fields: Any,
) -> GateVerdict:
    """A gate verdict on ``candidate``; ``fields`` overrides any column the test is about."""
    values: dict[str, Any] = {
        "task_id": task_id,
        "candidate_sha256": candidate,
        "candidate_provenance": provenance,
        "opponent_sha256": opponent,
        "verdict": verdict,
        "scorer_version": 1,
        "core_metric": "mape",
        "tolerance": 0.05 if provenance is Provenance.PLATFORM else None,
        "candidate_core_metric": 5.0,
        "opponent_core_metric": None if opponent is None else 5.1,
        "naive_core_metric": 8.0,
        "window_start": at - timedelta(days=14),
        "window_end": at,
        "report": {"reason": "fixture"},
        "evaluated_at": at,
    }
    return GateVerdict(**{**values, **fields})


@dataclasses.dataclass
class ScoringStandIn:
    """Stands in for ``evaluate_gate``: reaches ``verdict`` and records each opponent it was asked about.

    A test that uses one asserts on ``opponents``: an injection that stopped working would
    otherwise leave the real scoring in place unnoticed.
    """

    verdict: Verdict
    opponents: list[str | None] = dataclasses.field(default_factory=list)

    def __call__(self, match: GateMatch, runtime: TaskRuntime) -> GateEvaluation:
        opponent = match.opponent
        self.opponents.append(None if opponent is None else opponent.sha256)

        def side(contender: Contender, metric: float) -> ContenderScore:
            return ContenderScore(
                contender.sha256, Score(metric), admitted_origins=336, rejected=()
            )

        return GateEvaluation(
            verdict=self.verdict,
            reason="stand-in",
            provenance=match.provenance,
            core_metric="mape",
            scorer_version=1,
            tolerance=match.task.gate.tolerance
            if match.provenance is Provenance.PLATFORM
            else None,
            window_start=match.as_of - timedelta(days=14),
            window_end=match.as_of,
            origins=336,
            candidate=side(match.candidate, 4.9),
            opponent=None if opponent is None else side(opponent, 5.1),
            naive=Score(8.0),
        )


def activation(
    task_id: str,
    sha256: str,
    *,
    provenance: Provenance = Provenance.PLATFORM,
    basis: ActivationBasis | None = None,
    basis_record_id: int | None = None,
    at: datetime,
) -> Activation:
    """An activation of ``sha256``; its basis is ``gate`` with a record id, else ``grandfathered``."""
    if basis is None:
        basis = ActivationBasis.GRANDFATHERED if basis_record_id is None else ActivationBasis.GATE
    return Activation(
        task_id=task_id,
        model_sha256=sha256,
        provenance=provenance,
        basis=basis,
        basis_record_id=basis_record_id,
        platform_commit=None,
        activated_at=at,
    )


def record_verdict(engine: Engine, *args: Any, **kwargs: Any) -> RecordedGateVerdict:
    """Write a gate verdict; the arguments after ``engine`` are ``gate_verdict``'s."""
    return GateVerdictStore(engine).append(gate_verdict(*args, **kwargs))


def record_activation(engine: Engine, *args: Any, **kwargs: Any) -> RecordedActivation:
    """Write an activation; the arguments after ``engine`` are ``activation``'s."""
    return ActivationStore(engine).append(activation(*args, **kwargs))


def record_submission(
    engine: Engine, task_id: str, sha256: str, *, on_dev: bool = True, at: datetime
) -> RecordedHandoff:
    """Write the record ``submit`` leaves of a package that declares ``handoff_provenance()``."""
    provenance = handoff_provenance()
    return HandoffStore(engine, clock=lambda: at).record(
        task_id,
        sha256,
        source_revision=provenance["source_revision"],
        freeze_sha256=provenance["freeze_sha256"],
        source_revision_on_dev=on_dev,
    )


def record_worktree_update(engine: Engine, commit: str, *, at: datetime) -> None:
    """Record that a full update moved the host to ``commit``."""
    WorktreeUpdateStore(engine).append(
        WorktreeUpdate(
            from_commit="0" * 40,
            to_commit=commit,
            target_commit=commit,
            method=UpdateMethod.FULL,
            outcome=UpdateOutcome.SUCCEEDED,
            forced=False,
            detail="",
            updated_at=at,
        )
    )


def model_versions_in(
    engine: Engine, directory: Path, *, clock: Callable[[], datetime] = taiwan_now
) -> ModelVersions:
    """The model versions on ``directory``'s ``models``, ``handoffs`` and ``serving``, none of them created."""
    return open_model_versions(
        engine,
        models_root=directory / "models",
        handoffs_root=directory / "handoffs",
        serving_dir=directory / "serving",
        clock=clock,
    )


def write_desired_state(
    serving_dir: Path, task_id: str, *, pinned: str | None = None, auto_train: bool = True
) -> None:
    """Write ``<serving_dir>/<task_id>.toml``, creating the directory."""
    lines = [f'pinned_model = "{pinned}"'] if pinned else []
    lines.append(f"auto_train = {str(auto_train).lower()}")
    serving_dir.mkdir(parents=True, exist_ok=True)
    (serving_dir / f"{task_id}.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


SECOND_LOAD_CURVE_TASK = "evening_peak_forecast"
_LOAD_CURVE_TASKS = (DYNAMIC_HORIZON_FORECAST, SECOND_LOAD_CURVE_TASK)


@contextmanager
def two_deployed_load_curve_tasks(
    directory: Path,
    *,
    forecast_view_task: str | None,
    second_issues: bool = True,
    second_stale_lag_hours: int | None = None,
) -> Iterator[dict[str, TaskPipelineNames]]:
    """Deploy only the dynamic horizon forecast and ``SECOND_LOAD_CURVE_TASK``, a copy of it.

    ``forecast_view_task`` is the one task that names the Forecast View; ``None`` means neither.
    ``second_issues`` is whether the copy opts into issued forecasts; the original always does.
    The repo root and the data directory are ``directory``'s ``repo`` and ``data`` until exit.
    """
    root = directory / "repo"
    _write_two_load_curve_configs(
        root / "tasks", forecast_view_task, second_issues, second_stale_lag_hours
    )
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(settings, "REPO_ROOT", root)
            patch.setattr(settings, "DATA_DIR", directory / "data")
            deployed_tasks.cache_clear()
            for task_id in deployed_tasks():
                write_desired_state(settings.serving_dir, task_id)
            yield {task_id: TaskPipelineNames(task_id) for task_id in _LOAD_CURVE_TASKS}
    finally:
        deployed_tasks.cache_clear()


def _write_two_load_curve_configs(
    tasks_dir: Path,
    forecast_view_task: str | None,
    second_issues: bool,
    second_stale_lag_hours: int | None,
) -> None:
    shipped = (REPO_ROOT / "tasks" / f"{DYNAMIC_HORIZON_FORECAST}.toml").read_text(encoding="utf-8")
    second = _replace_once(
        shipped, f'task_id = "{DYNAMIC_HORIZON_FORECAST}"', f'task_id = "{SECOND_LOAD_CURVE_TASK}"'
    )
    second = _replace_once(
        second, "issued_forecast = true", f"issued_forecast = {str(second_issues).lower()}"
    )
    if second_stale_lag_hours is not None:
        second = _replace_once(
            second,
            "stale_anchor_max_lag_hours = 3",
            f"stale_anchor_max_lag_hours = {second_stale_lag_hours}",
        )
    tasks_dir.mkdir(parents=True)
    for task_id, config in zip(_LOAD_CURVE_TASKS, (shipped, second), strict=True):
        names_view = str(task_id == forecast_view_task).lower()
        config = _replace_once(config, "forecast_view = true", f"forecast_view = {names_view}")
        (tasks_dir / f"{task_id}.toml").write_text(config, encoding="utf-8")


def _replace_once(source: str, old: str, new: str) -> str:
    """Replace ``old``, which must occur exactly once: ``str.replace`` ignores a missing text."""
    occurrences = source.count(old)
    if occurrences != 1:
        raise ValueError(f"Expected {old!r} exactly once in the task config, found {occurrences}")
    return source.replace(old, new)


@dataclasses.dataclass(frozen=True)
class ModelHost:
    """The model versions on the settings' paths, and the engine their records are written to."""

    versions: ModelVersions
    engine: Engine


def model_host_on(engine: Engine) -> ModelHost:
    """Open the model versions a deployed entry point would, on the settings in force now."""
    versions = open_model_versions(
        engine,
        models_root=settings.models_dir,
        handoffs_root=settings.handoffs_dir,
        serving_dir=settings.serving_dir,
        clock=fixture_clock,
    )
    return ModelHost(versions, engine)


def activate(host: ModelHost, task_id: str, sha256: str) -> None:
    """Make ``sha256`` the task's serving model, as adopting a model of the earlier layout does."""
    record_activation(host.engine, task_id, sha256, at=fixture_clock())


def install_model_double(host: ModelHost, task_id: str = DYNAMIC_HORIZON_FORECAST) -> SavedModel:
    """Store and activate a model, as a gate win and a reconciliation would, without training."""
    saved = unactivated_model_double(host, task_id)
    activate(host, task_id, saved.sha256)
    return saved


def unactivated_model_double(
    host: ModelHost, task_id: str = DYNAMIC_HORIZON_FORECAST
) -> SavedModel:
    """Store a model directory that no activation names."""
    return host.versions.store_platform_model(task_id, _ModelFilesDouble())


def make_model_store_unreadable(models_root: Path, task_id: str = DYNAMIC_HORIZON_FORECAST) -> None:
    """Make every read of the task's stored models raise ``OSError``.

    The lock file becomes a symlink to itself, so opening it fails (ELOOP) even for root,
    whom permission bits do not stop.
    """
    models_root.mkdir(parents=True, exist_ok=True)
    lock = models_root / f".{task_id}.lock"
    lock.unlink(missing_ok=True)
    lock.symlink_to(lock)


def write_derived_load(
    engine: Engine,
    hourly_load: pd.DataFrame,
    *,
    known_at: datetime = FIXTURE_WRITTEN_AT,
    subject: str = NATIONWIDE_SUBJECT,
) -> None:
    """Seed derived hours from ``datetime`` and ``load_mw`` columns, all known from ``known_at``."""
    HourlyActualLoadStore(engine).write(hourly_load.assign(known_at=known_at), subject=subject)


def derived_load_series(engine: Engine, *, subject: str = NATIONWIDE_SUBJECT) -> pd.DataFrame:
    """Every derived hour stored for ``subject``, oldest first, in ``datetime`` and ``load_mw``."""
    return HourlyActualLoadStore(engine).series(end=datetime.max, known_by=None, subject=subject)


def stored_load_known_at(engine: Engine) -> dict[datetime, datetime]:
    """The stored knowledge time of every nationwide row, by hour, both Taiwan-local."""
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT time, created_at FROM raw_taipower_load WHERE subject = :subject"),
            {"subject": NATIONWIDE_SUBJECT},
        ).all()
    return {
        from_storage_time(row.time, column="time"): from_storage_time(
            row.created_at, column="created_at"
        )
        for row in rows
    }


# 0001 至 0004 早於紀錄表，各自檢視 schema 決定是否已套用，可在已遷移的資料庫上重跑（ADR-0017 §2.1）。
PROBING_MIGRATIONS = MIGRATIONS[:4]
# 0006 之前的 schema：機組列仍各自帶完整回應 raw_payload。
MIGRATIONS_BEFORE_UNIT_BATCH = tuple(
    migration
    for migration in MIGRATIONS
    if migration.id < "0006_move_unit_generation_payload_to_batch"
)


def forget_schema_migrations(engine: Engine) -> None:
    """Forget the migrations that predate the record, as in a database older than it (ADR-0017).

    A test that rebuilds a legacy table shape in an already migrated database calls this;
    otherwise the recorded migrations are skipped and the shape stays legacy. Only
    0001 to 0004 are forgotten: they probe the schema and redo nothing already applied,
    while a later migration assumes the shape it was written for and cannot run twice.
    """
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM schema_migration WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": [migration.id for migration in PROBING_MIGRATIONS]},
        )


def create_legacy_load_table(engine: Engine) -> None:
    """Model a d015046-era database without a source column; migration leaves legacy rows with NULL source."""
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE raw_taipower_load (
                    time TIMESTAMP NOT NULL,
                    location VARCHAR(64) NOT NULL,
                    load_mw DOUBLE PRECISION NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (time, location)
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO raw_taipower_load (time, location, load_mw) "
                "VALUES ('2026-08-20 00:00:00', 'Taipei', 26500.0)"
            )
        )


def create_location_keyed_load_table(engine: Engine) -> None:
    """Model a pre-ADR-0009 database that stores nationwide load under location='Taipei'."""
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE raw_taipower_load (
                    time TIMESTAMP NOT NULL,
                    location VARCHAR(64) NOT NULL,
                    load_mw DOUBLE PRECISION NOT NULL,
                    source VARCHAR(32) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (time, location)
                )
                """
            )
        )
        connection.execute(
            text(
                "INSERT INTO raw_taipower_load (time, location, load_mw, source) VALUES "
                "('2026-08-20 00:00:00', 'Taipei', 26500.0, 'regional_snapshot_sum'), "
                "('2026-08-20 01:00:00', 'Taipei', 26600.0, 'regional_snapshot_sum')"
            )
        )


def insert_legacy_load_row(
    engine: Engine, taiwan_time: datetime, load_mw: float, *, subject: str = NATIONWIDE_SUBJECT
) -> None:
    """Insert a d015046-era row without source after migrating the schema to allow NULL source."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_taipower_load (time, subject, load_mw) "
                "VALUES (:time, :subject, :load_mw)"
            ),
            {"time": to_storage_time(taiwan_time), "subject": subject, "load_mw": load_mw},
        )


def insert_other_source_load_row(
    engine: Engine, taiwan_time: datetime, load_mw: float, *, subject: str = NATIONWIDE_SUBJECT
) -> None:
    """Insert a row of another derivation source, which no production path writes."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_taipower_load (time, subject, load_mw, source) "
                "VALUES (:time, :subject, :load_mw, 'other_source')"
            ),
            {"time": to_storage_time(taiwan_time), "subject": subject, "load_mw": load_mw},
        )


def selected_asset_names(job) -> set[str]:
    """Resolve job selection from the deployed asset graph so tests inspect the same graph."""
    from shiro_mlops.pipelines.definitions import all_assets

    return {key.to_user_string() for key in job.selection.resolve(all_assets)}


def scheduler_launch_tags(request: RunRequest) -> dict:
    """The tags the scheduler daemon puts on the run it launches for ``request``.

    Evaluating a tick already merges the schedule name into the request's tags; only
    the daemon adds the run key, so a run launched from a tick preview never has it.
    """
    tags = dict(request.tags)
    if request.run_key:
        tags[RUN_KEY_TAG] = request.run_key
    return tags


def _evaluated_request(
    schedule: ScheduleDefinition,
    tick: datetime,
    instance=None,
    resources: dict[str, Any] | None = None,
) -> RunRequest:
    # WHY-NOT(context): 以 with 關閉。沒關閉的 context 可能活過 instance，把已失效的 instance 留在
    # Dagster 的全域狀態裡，讓同一個行程的其他測試失敗。
    with build_schedule_context(
        instance=instance, scheduled_execution_time=tick, resources=resources
    ) as context:
        [request] = schedule.evaluate_tick(context).run_requests
    return request


def scheduled_run_tags(
    schedule: ScheduleDefinition,
    tick: datetime,
    instance=None,
    resources: dict[str, Any] | None = None,
) -> dict:
    """The tags of the run the scheduler launches for ``schedule`` at ``tick``."""
    return scheduler_launch_tags(_evaluated_request(schedule, tick, instance, resources))


def tick_preview_launch_tags(
    schedule: ScheduleDefinition,
    tick: datetime,
    instance=None,
    resources: dict[str, Any] | None = None,
) -> dict:
    """The tags of a run a person launches from the Dagster UI's tick preview of ``schedule``.

    The preview evaluates the schedule at a past or future tick and its launch button copies
    the evaluated request's tags, schedule name and tick included, onto a hand-started run.
    """
    return dict(_evaluated_request(schedule, tick, instance, resources).tags)


# Dagster 重新執行 run 時加上的標籤；與原 run 複製過來的標籤合併即為重新執行的 run。
REEXECUTION = dict.fromkeys(REEXECUTION_TAGS, "tick-run")


def job_retrying_once_at_once(asset: AssetsDefinition, resources: dict[str, Any]) -> JobDefinition:
    """A job materializing ``asset`` that retries a failed op once, without waiting."""
    return Definitions(
        assets=[asset],
        jobs=[
            define_asset_job(
                "retrying_once_at_once",
                selection=[asset.key],
                op_retry_policy=RetryPolicy(max_retries=1),
            )
        ],
        resources=resources,
    ).resolve_job_def("retrying_once_at_once")


def run_creation_time(instance, run_id: str) -> datetime:
    """The naive Taiwan-local time at which Dagster created the run; callers floor it themselves."""
    created = instance.get_run_record_by_id(run_id).create_timestamp
    return created.astimezone(TAIWAN).replace(tzinfo=None)


def runs_start_at(monkeypatch: pytest.MonkeyPatch, instance, started_at: datetime | None) -> None:
    """Make every run record ``instance`` returns say the run started at ``started_at``.

    An in-process run starts at the wall clock, long after a test's fixed tick; this sets
    the start a test means instead, or none at all for a record without a start time.
    """
    read = instance.get_run_record_by_id
    timestamp = None if started_at is None else started_at.timestamp()

    def recorded_as_started(run_id: str):
        record = read(run_id)
        return None if record is None else record._replace(start_time=timestamp)

    monkeypatch.setattr(instance, "get_run_record_by_id", recorded_as_started)


def task_jobs() -> list:
    """Build training and monitoring jobs for every deployed task through the asset factory."""
    from shiro_mlops.pipelines.definitions import task_pipelines

    return [
        job
        for pipeline in task_pipelines
        for job in pipeline.jobs
        if job.name.endswith(("__training_job", "__monitoring_job"))
    ]


def issued_forecast_definitions(task_id: str = DYNAMIC_HORIZON_FORECAST):
    """The issuing asset, job and schedule the factory generates for ``task_id``."""
    from shiro_mlops.ml_tasks.deployed import deployed_task
    from shiro_mlops.pipelines.issued_forecast import build_issued_forecast_pipeline

    return build_issued_forecast_pipeline(deployed_task(task_id))


def forecast_track_record_definitions(task_id: str = DYNAMIC_HORIZON_FORECAST):
    """The track-record asset, job and schedule the factory generates for ``task_id``."""
    from shiro_mlops.ml_tasks.deployed import deployed_task
    from shiro_mlops.pipelines.forecast_track_record import build_forecast_track_record_pipeline

    return build_forecast_track_record_pipeline(deployed_task(task_id))


def hourly_load_with_weather(hours: int, last_hour: datetime) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build daily patterned nationwide load and correlated observed weather for model tests."""
    times = pd.date_range(end=last_hour, periods=hours, freq="h")
    daily = np.sin(2 * np.pi * times.hour / 24.0)
    temperature = 28.0 + 4.0 * daily
    load = pd.DataFrame(
        {
            "datetime": times,
            "subject": "nationwide",
            "load_mw": 30000.0 + 3000.0 * daily + 150.0 * (temperature - 28.0),
        }
    )
    weather = pd.DataFrame(
        {"datetime": times, "temperature": temperature, "relative_humidity": 75.0 - 5.0 * daily}
    )
    return load, weather


def with_dynamic_horizon_lookback(load: pd.DataFrame) -> pd.DataFrame:
    """Extend contiguous hourly load back over the dynamic-horizon lookback ending at its last hour.

    Earlier hours cycle through the given rows so the sequence still ends on the given last row;
    the given rows keep their values and serving finds every lookback hour present.
    """
    hours = require_training(deployed_tasks()[DYNAMIC_HORIZON_FORECAST]).params.lookback_hours
    given = load.sort_values("datetime").reset_index(drop=True)
    times = pd.date_range(end=given["datetime"].max(), periods=max(hours, len(given)), freq="h")
    offsets_from_last_row = np.arange(-len(times), 0)
    positions = offsets_from_last_row % len(given)
    return given.iloc[positions].assign(datetime=times).reset_index(drop=True)


def override_task_policies(
    monkeypatch, task_id: str = DYNAMIC_HORIZON_FORECAST, **updates: object
) -> TaskDefinition:
    """Override deployed task policies with test values and let monkeypatch restore them.

    ``stale_anchor_max_lag_hours`` is the top-level serving rule; the rest are ``[training]`` policies.
    """
    tasks = deployed_tasks()
    task = tasks[task_id]
    serving = {key: updates.pop(key) for key in ("stale_anchor_max_lag_hours",) if key in updates}
    policies = require_training(task).policies.model_copy(update=updates)
    updated = replace(replace_training(task, policies=policies), **serving)
    monkeypatch.setitem(tasks, task_id, updated)
    return updated


def task_runtime(repository: TimeSeriesRepository) -> TaskRuntime:
    """The runtime the deployed entry points build from the composition root."""
    return TaskRuntime.from_composition_root(repository)


def train_and_install_forecast_model(
    repository: TimeSeriesRepository,
    host: ModelHost,
    *,
    as_of: datetime,
    min_training_hours: int,
    n_estimators: int,
    task_id: str = DYNAMIC_HORIZON_FORECAST,
) -> SavedModel:
    """Train a load-curve task on the persisted load and install it as training would.

    ``n_estimators`` keeps training fast; a different value also yields a different model hash.
    """
    shipped = deployed_task(task_id)
    training = require_training(shipped)
    task = replace_training(
        shipped,
        params=training.params.model_copy(
            update={
                "model": training.params.model.model_copy(update={"n_estimators": n_estimators})
            }
        ),
        policies=training.policies.model_copy(update={"min_training_hours": min_training_hours}),
    )
    runtime = task_runtime(repository)
    data = load_training_data(task, runtime, as_of=as_of)
    model = fit_task(task, data).model
    saved = host.versions.store_platform_model(
        task_id, platform_artifact(task, model, data, as_of=as_of)
    )
    activate(host, task_id, saved.sha256)
    return saved


def upstream_http_500(url: str = "https://example.invalid/source") -> httpx.HTTPStatusError:
    """The error an HTTP adapter raises when the upstream source answers HTTP 500."""
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        "upstream returned HTTP 500", request=request, response=httpx.Response(500, request=request)
    )


class FixtureSource:
    """Fixture adapter for a Taipower source port: serves one payload, optionally failing first.

    ``fail_first`` counts the fetches that raise ``error`` before the payload is served;
    ``math.inf`` makes every fetch fail.
    """

    def __init__(
        self,
        payload: Any = None,
        *,
        fail_first: float = 0,
        error: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.fail_first = fail_first
        self.error = error or upstream_http_500()
        self.calls = 0

    def fetch_payload(self) -> Any:
        self.calls += 1
        if self.calls <= self.fail_first:
            raise self.error
        return self.payload


class FixtureCWASource:
    """Fixture adapter for the CWA source port; an exception value is raised instead of served."""

    def __init__(
        self,
        observation_batch: CWAObservationBatch | Exception | None = None,
        forecast_releases: dict[str, CWAForecastRelease | Exception] | None = None,
    ) -> None:
        self.observation_batch = observation_batch
        self.forecast_releases = forecast_releases or {}
        self.calls: list[str] = []

    def fetch_observation_batch(self, locations: object = None) -> CWAObservationBatch:
        self.calls.append("observation")
        return _served(self.observation_batch)

    def fetch_forecast_release(
        self, dataset_id: str, locations: object = None
    ) -> CWAForecastRelease:
        self.calls.append(dataset_id)
        return _served(self.forecast_releases[dataset_id])


def _served(value: Any) -> Any:
    if isinstance(value, Exception):
        raise value
    if value is None:
        raise AssertionError("FixtureCWASource was asked for a payload it was not given")
    return value


def unfetched_source_resources() -> dict[str, Any]:
    """Every ingestion source port bound to an adapter that fails if a run ever fetches it.

    Definitions that load the ingestion assets without running them still have to bind
    their source resources.
    """
    from shiro_mlops.pipelines.assets import (
        CWA_SOURCE,
        TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE,
        TAIPOWER_SUPPLY_DEMAND_SOURCE,
        TAIPOWER_UNIT_GENERATION_SOURCE,
    )

    def unfetched(key: str) -> FixtureSource:
        return FixtureSource(fail_first=math.inf, error=AssertionError(f"{key} was fetched"))

    return {
        CWA_SOURCE: FixtureCWASource(),
        **{
            key: unfetched(key)
            for key in (
                TAIPOWER_SUPPLY_DEMAND_SOURCE,
                TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE,
                TAIPOWER_UNIT_GENERATION_SOURCE,
            )
        },
    }


class DatasetLister:
    """Bind `DatasetQuery.list` to one dataset so a test pages it like the HTTP list."""

    def __init__(self, engine: Engine, dataset: Dataset) -> None:
        self.query = DatasetQuery(engine)
        self.dataset = dataset

    def list(self, params: dict[str, Any]) -> ListEnvelope:
        return self.query.list(self.dataset, params)
