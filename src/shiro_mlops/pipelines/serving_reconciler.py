"""The ``serving_reconciler`` sensor: every 30 seconds, reconcile each ML task's serving model.

Each tick reads ``serving/`` again (the desired state takes effect without a restart)
and runs ``Reconciler.reconcile`` for every deployed ML task. It never requests a run:
it writes activations itself and reports each task's outcome, rejection codes
included, in the tick's skip message and the log. The sensor is on by default.
"""

from __future__ import annotations

from collections.abc import Mapping

from dagster import DefaultSensorStatus, SensorEvaluationContext, SkipReason, sensor
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO, platform_model_versions
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import deployed_tasks
from shiro_mlops.tasks.reconciler import ReconcileOutcome, Reconciler, Reconciliation
from shiro_mlops.tasks.serving_state import load_serving_state

# SYNC(docs/reference/dagster-schedules.md): 名稱與間隔寫在 dagster-schedules.md 的 reconciler 一節
RECONCILER_SENSOR = "serving_reconciler"
RECONCILE_INTERVAL_SECONDS = 30


def platform_reconciler(engine: Engine) -> Reconciler:
    """The reconciler over the platform's model store, hand-off packages and records."""
    return Reconciler(
        platform_model_versions(engine).store, GateVerdictStore(engine), WorktreeUpdateStore(engine)
    )


def reconcile_tasks(
    reconciler: Reconciler, tasks: Mapping[str, TaskDefinition], *, write: bool
) -> list[Reconciliation]:
    """Reconcile (``write``) or only plan every task against its desired-state file, in task id order."""
    results = []
    for task_id in sorted(tasks):
        desired = load_serving_state(settings.serving_dir, task_id)
        decide = reconciler.reconcile if write else reconciler.plan
        results.append(decide(tasks[task_id], desired))
    return results


@sensor(
    name=RECONCILER_SENSOR,
    minimum_interval_seconds=RECONCILE_INTERVAL_SECONDS,
    default_status=DefaultSensorStatus.RUNNING,
    required_resource_keys={TIME_SERIES_REPO},
    description=(
        "Read serving/ and the platform records, and write an activation for each ML task "
        "whose desired model is verified and not yet serving"
    ),
)
def serving_reconciler(context: SensorEvaluationContext) -> SkipReason:
    engine = getattr(context.resources, TIME_SERIES_REPO).engine
    results = reconcile_tasks(platform_reconciler(engine), deployed_tasks(), write=True)
    for result in results:
        log = (
            context.log.warning if result.outcome is ReconcileOutcome.REJECTED else context.log.info
        )
        log(result.summary())
    return SkipReason("\n".join(result.summary() for result in results))
