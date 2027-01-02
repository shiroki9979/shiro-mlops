"""The ``serving_reconciler`` sensor: every 30 seconds, reconcile each ML task's serving model.

Each tick reads ``serving/`` again (the desired state takes effect without a restart)
and runs ``ModelVersions.reconcile`` for every deployed ML task. It never requests a run:
it writes activations itself and reports each task's outcome, rejection codes
included, in the tick's skip message and the log. The sensor is on by default.
"""

from __future__ import annotations

from collections.abc import Mapping

from dagster import DefaultSensorStatus, SensorEvaluationContext, SkipReason, sensor

from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_tasks
from shiro_mlops.ml_tasks.model_versions import ModelVersions
from shiro_mlops.ml_tasks.reconciler import ReconcileOutcome, Reconciliation
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO, platform_model_versions

# SYNC(docs/reference/dagster-schedules.md): 名稱與間隔寫在 dagster-schedules.md 的 reconciler 一節
RECONCILER_SENSOR = "serving_reconciler"
RECONCILE_INTERVAL_SECONDS = 30


def reconcile_tasks(
    models: ModelVersions, tasks: Mapping[str, TaskDefinition], *, write: bool
) -> list[Reconciliation]:
    """Reconcile (``write``) or only plan every task against its desired-state file, in task id order."""
    decide = models.reconcile if write else models.plan
    return [decide(tasks[task_id]) for task_id in sorted(tasks)]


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
    results = reconcile_tasks(platform_model_versions(engine), deployed_tasks(), write=True)
    for result in results:
        log = (
            context.log.warning if result.outcome is ReconcileOutcome.REJECTED else context.log.info
        )
        log(result.summary())
    return SkipReason("\n".join(result.summary() for result in results))
