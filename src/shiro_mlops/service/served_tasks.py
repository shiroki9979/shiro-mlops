"""The deployed tasks as this API process serves them: model state, readiness and prediction.

Each task's model state holds the model the task's newest activation names, with that
sha256. It is loaded at startup, which fails when that model is not servable, and
swapped by ``refresh`` when a newer activation names another model (ADR-0020 §2.4);
every load attempt is recorded in ``model_load``. A swap replaces the whole state at
once, and a request reads the state once, so a prediction carries the SHA-256 of the
model that made it. ``served_models`` hands callers that state itself, not flags derived from it.
Without a model, the state's ``reason`` is the only source of the text that model
state, readiness and prediction report. Readiness is the closed ``ReadinessState``
union, handed to callers as it is, never as flags. ``_classify`` decides what an error
that escapes the runner means. ``predict_task`` raises the runner's refusal, so a
refused prediction passes through it; ``check_task_ready`` returns its own refusal as
``InputsUnavailable``, so from readiness ``_classify`` sees only persistence and
unexpected errors. Unreachable persistence is reported as the fixed
``PERSISTENCE_UNAVAILABLE_REASON``; the database error itself reaches only a warning in the
log. Readiness returns the verdict as a state; prediction raises it as
``ServingUnavailableError`` (also raised without a model) or ``ServingFailedError``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import ClassVar, Self, assert_never

import pandas as pd
from sqlalchemy.exc import SQLAlchemyError

from shiro_mlops.data.activation_store import RecordedActivation
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.tasks.artifact import DeclaredModel
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import UnknownTaskError
from shiro_mlops.tasks.model_store import ModelNotStoredError, ModelSha256MismatchError
from shiro_mlops.tasks.model_versions import (
    ModelNotServableError,
    ModelVersions,
    TaskModelVersions,
)
from shiro_mlops.tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.tasks.runner import (
    InputsUnavailable,
    PredictionOutcome,
    Ready,
    TaskRuntime,
    check_task_ready,
    predict_task,
)
from shiro_mlops.tasks.servability import ServabilityRule, Violation

MODEL_NOT_LOADED_REASON = "Model is not loaded or trained yet."
PERSISTENCE_UNAVAILABLE_REASON = "Persistence unavailable"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Loaded:
    model: DeclaredModel
    sha256: str


@dataclass(frozen=True)
class Untrained:
    reason: ClassVar[str] = MODEL_NOT_LOADED_REASON


@dataclass(frozen=True)
class LoadFailed:
    reason: str


ModelState = Loaded | Untrained | LoadFailed


@dataclass(frozen=True)
class ServedModel:
    """One deployed task's type and the state of its model.

    ``task_type`` is the loaded model's declared one, else the ``[training]`` one; ``None``
    for a task without ``[training]`` (only a pin serves it) while no model is loaded.
    """

    task_type: str | None
    state: ModelState


@dataclass(frozen=True)
class Failed:
    """An unexpected error stopped the readiness check or prediction; its traceback is logged."""

    reason: str


ReadinessState = Untrained | LoadFailed | InputsUnavailable | Failed | Ready


class ServingUnavailableError(RuntimeError):
    """The task cannot predict right now: no model, or inputs that cannot support it."""


class ServingFailedError(RuntimeError):
    """The prediction failed unexpectedly; the traceback is already logged."""


class StartupLoadError(RuntimeError):
    """The model a task's newest activation names did not load at startup; the API does not start."""


@dataclass(frozen=True)
class ServedPrediction:
    """A prediction and the SHA-256 of the model that made it, taken from one model state."""

    outcome: PredictionOutcome
    model_sha256: str


@dataclass(frozen=True)
class ServedReadiness:
    """A task's readiness, the model it serves and the model its desired state names.

    ``desired_sha256`` is what the reconciler would have serve now
    (``ModelVersions.plan``); ``None`` when nothing is desired or it cannot be told.
    ``desired_error`` says why it cannot be told, so ``None`` for both means nothing is
    desired; unreachable persistence reads as ``PERSISTENCE_UNAVAILABLE_REASON``.
    """

    state: ReadinessState
    serving_sha256: str | None
    desired_sha256: str | None
    desired_error: str | None = None


class ActivatedModels:
    """Load the model a task's newest activation names, and record every attempt in ``model_load``.

    ``ModelVersions`` loads it, and checks it first; the failure of an attempt is its
    reason text.
    """

    def __init__(self, models: ModelVersions, loads: ModelLoadStore) -> None:
        self._models = models
        self._loads = loads

    def snapshot(self, task_id: str) -> TaskModelVersions:
        return self._models.snapshot(task_id)

    def load(self, task: TaskDefinition, versions: TaskModelVersions) -> Loaded | str:
        """The serving model of ``versions``, or why it is not served; writes no record."""
        try:
            loaded = self._models.load_serving(task, versions)
        except Exception as error:  # WHY-NOT(Exception): 任何載入例外都只讓這次嘗試失敗
            return _load_failure(error)
        if loaded is None:
            return "no activation names a model"
        return Loaded(loaded.model, loaded.sha256)

    def record(self, task_id: str, activation: RecordedActivation, *, reason: str | None) -> None:
        self._loads.record(
            task_id, activation.model_sha256, activation_id=activation.id, reason=reason
        )


class ServedTasks:
    """Model state, readiness and prediction of every deployed task, keyed by task id.

    A task missing from ``models`` is untrained. ``refresh`` swaps in the model a newer
    activation names; without ``activated`` there is nothing to refresh from.
    ``desired`` names the SHA-256 a task's desired state would have serve.
    """

    def __init__(
        self,
        tasks: Mapping[str, TaskDefinition],
        models: Mapping[str, ModelState],
        *,
        runtime: TaskRuntime,
        clock: Callable[[], pd.Timestamp],
        activated: ActivatedModels | None = None,
        desired: Callable[[TaskDefinition], str | None] | None = None,
    ) -> None:
        self._tasks = dict(tasks)
        self._models = dict(models)
        self._runtime = runtime
        self._clock = clock
        self._activated = activated
        self._desired = desired
        self._failures: dict[str, tuple[str, str]] = {}

    @classmethod
    def load(
        cls,
        tasks: Mapping[str, TaskDefinition],
        models: ModelVersions,
        *,
        loads: ModelLoadStore,
        runtime: TaskRuntime,
        clock: Callable[[], pd.Timestamp],
        desired: Callable[[TaskDefinition], str | None] | None = None,
    ) -> Self:
        """Load each task's activated model and record each attempt.

        Raises ``StartupLoadError`` when a model an activation names fails its
        servability check or does not load: no other model serves instead. Activations
        that cannot be read leave only their own task unserved until a later ``refresh``.
        """
        activated = ActivatedModels(models, loads)
        states: dict[str, ModelState] = {}
        failures = []
        for task_id, task in tasks.items():
            try:
                versions = activated.snapshot(task_id)
            except Exception as error:
                logger.exception("Could not read the %s activation.", task_id)
                states[task_id] = LoadFailed(f"Model failed to load: {_describe(error)}")
                continue
            activation = versions.serving
            if activation is None:
                continue
            loaded = activated.load(task, versions)
            activated.record(
                task_id, activation, reason=loaded if isinstance(loaded, str) else None
            )
            if isinstance(loaded, str):
                failures.append(f"{task_id}: {activation.model_sha256}: {loaded}")
            else:
                states[task_id] = loaded
        if failures:
            raise StartupLoadError("; ".join(failures))
        return cls(
            tasks, states, runtime=runtime, clock=clock, activated=activated, desired=desired
        )

    def refresh(self) -> None:
        """Swap in the model each task's newest activation names, when it is not the loaded one.

        The old model keeps serving when the new one fails; a failure is recorded again
        only when its reason changes, and the attempt that later succeeds is recorded.
        A request reads one model state, so it gets the whole old or the whole new model.
        """
        if self._activated is None:
            return
        for task_id, task in self._tasks.items():
            try:
                self._refresh(task_id, task, self._activated)
            except Exception:
                logger.exception("Could not refresh the %s model.", task_id)

    def _refresh(self, task_id: str, task: TaskDefinition, activated: ActivatedModels) -> None:
        versions = activated.snapshot(task_id)
        activation = versions.serving
        current = self._models.get(task_id)
        if activation is None or (
            isinstance(current, Loaded) and current.sha256 == activation.model_sha256
        ):
            return
        loaded = activated.load(task, versions)
        if isinstance(loaded, str):
            failure = (activation.model_sha256, loaded)
            if self._failures.get(task_id) != failure:
                activated.record(task_id, activation, reason=loaded)
                self._failures[task_id] = failure
                logger.warning(
                    "%s keeps serving its loaded model; %s did not load: %s",
                    task_id,
                    activation.model_sha256,
                    loaded,
                )
            return
        activated.record(task_id, activation, reason=None)
        self._failures.pop(task_id, None)
        self._models = {**self._models, task_id: loaded}
        logger.info("%s now serves model %s.", task_id, loaded.sha256)

    def task(self, task_id: str) -> TaskDefinition:
        """One served task definition; unknown ids fail loudly."""
        if task_id not in self._tasks:
            raise UnknownTaskError(
                f"Unknown task {task_id!r}; deployed tasks: {sorted(self._tasks)}"
            )
        return self._tasks[task_id]

    def served_models(self) -> dict[str, ServedModel]:
        return {
            task_id: ServedModel(_task_type(task, state), state)
            for task_id, task in self._tasks.items()
            for state in (self._state(task_id),)
        }

    def readiness(self, task_id: str) -> ReadinessState:
        return self._readiness(task_id, self._state(task_id))

    def readiness_report(self, task_id: str) -> ServedReadiness:
        """Readiness with the serving and the desired SHA-256; a desired model not serving keeps the state."""
        state = self._state(task_id)
        desired_sha256, desired_error = self._desired_sha256(self.task(task_id))
        return ServedReadiness(
            self._readiness(task_id, state),
            serving_sha256=state.sha256 if isinstance(state, Loaded) else None,
            desired_sha256=desired_sha256,
            desired_error=desired_error,
        )

    def _desired_sha256(self, task: TaskDefinition) -> tuple[str | None, str | None]:
        """The desired SHA-256, or why it cannot be told; an error never fails readiness."""
        if self._desired is None:
            return None, None
        try:
            return self._desired(task), None
        except SQLAlchemyError as error:
            return None, _persistence_unavailable(
                error, activity="Desired model lookup", task_id=task.task_id
            )
        except Exception as error:
            logger.warning(
                "Cannot tell the desired model of task %s: %s", task.task_id, _describe(error)
            )
            return None, _describe(error)

    def _readiness(self, task_id: str, state: ModelState) -> ReadinessState:
        if not isinstance(state, Loaded):
            return state
        try:
            return check_task_ready(
                self.task(task_id), state.model, self._runtime, as_of=self._clock()
            )
        except Exception as error:
            return _classify(error, activity="Readiness check", task_id=task_id)

    def predict(self, task_id: str, *, horizon_hours: int) -> ServedPrediction:
        state = self._state(task_id)
        if not isinstance(state, Loaded):
            raise ServingUnavailableError(state.reason)
        try:
            outcome = predict_task(
                self.task(task_id),
                state.model,
                self._runtime,
                as_of=self._clock(),
                horizon_hours=horizon_hours,
            )
        except Exception as error:
            match _classify(error, activity="Prediction", task_id=task_id):
                case InputsUnavailable(reason=reason):
                    raise ServingUnavailableError(reason) from error
                case Failed(reason=reason):
                    raise ServingFailedError(f"Prediction error: {reason}") from error
                case unraised:
                    assert_never(unraised)
        return ServedPrediction(outcome, state.sha256)

    def _state(self, task_id: str) -> ModelState:
        return self._models.get(self.task(task_id).task_id, Untrained())


def _load_failure(error: Exception) -> str:
    """The ``reason`` a failed load records (docs/reference/data-contracts.md §3.9)."""
    match error:
        case ModelNotStoredError():
            return str(error)
        case ModelNotServableError(report=report):
            return _not_servable(report.violations)
        case ModelSha256MismatchError():
            return _not_servable([Violation(ServabilityRule.SHA256_MISMATCH, "", str(error))])
        case _:
            return f"{type(error).__name__}: {error}"


def _not_servable(violations: Iterable[Violation]) -> str:
    return "not servable: " + "; ".join(
        f"{v.rule.value} at {v.path or '<artifact>'}: {v.message}" for v in violations
    )


def _task_type(task: TaskDefinition, state: ModelState) -> str | None:
    if isinstance(state, Loaded):
        return state.model.declaration.task_type
    return None if task.training is None else task.training.task_type


def _classify(error: Exception, *, activity: str, task_id: str) -> InputsUnavailable | Failed:
    """What an error that escaped the runner means.

    A runner refusal or unreachable persistence leaves the inputs unavailable; anything
    else failed, and only then is the traceback logged. Unreachable persistence reads as
    the fixed ``PERSISTENCE_UNAVAILABLE_REASON``, since the database error names hosts and
    SQL; its type and text go to a one-line warning, without a traceback. Only
    ``predict_task`` lets a refusal escape: ``check_task_ready`` returns its own as
    ``InputsUnavailable``.
    """
    match error:
        case TaskUnavailableError():
            return InputsUnavailable(str(error))
        case SQLAlchemyError():
            return InputsUnavailable(
                _persistence_unavailable(error, activity=activity, task_id=task_id)
            )
        case _:
            logger.error("%s failed for task %s", activity, task_id, exc_info=error)
            return Failed(str(error))


def _persistence_unavailable(error: SQLAlchemyError, *, activity: str, task_id: str) -> str:
    """Log the database error in one line and return the fixed ``PERSISTENCE_UNAVAILABLE_REASON``."""
    logger.warning(
        "%s for task %s: persistence unavailable: %s", activity, task_id, _describe(error)
    )
    return PERSISTENCE_UNAVAILABLE_REASON


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {' '.join(str(error).split())}"
