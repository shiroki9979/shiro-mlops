"""Which model is a task's platform model (平台模型), derived from the platform records.

The platform model is what platform training competes against and what serves when
nothing is pinned (ADR-0020 §2.2). No record names it directly; it is the newest of:

- a ``passed`` verdict on a platform training result whose opponent was the platform
  model at that moment (a cold start's opponent is the naive baseline, ``None``);
- an activation of a platform model with basis ``rollback``;
- an activation with basis ``grandfathered``.

Records are replayed in time order, so a pass against a model that was no longer the
platform model does not count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from shiro_mlops.data.activation_store import ActivationBasis, ActivationStore, Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict

_SETS_PLATFORM_MODEL = frozenset({ActivationBasis.ROLLBACK, ActivationBasis.GRANDFATHERED})


@dataclass(frozen=True)
class PlatformModel:
    """The platform model and the record that made it one.

    ``basis`` and ``basis_record_id`` are what an activation of it carries when nothing
    is pinned (ADR-0020 §2.5, unpinning needs no gate): ``gate`` with the ``passed``
    verdict's id, or the basis and record of the ``rollback`` or ``grandfathered``
    activation it came from.
    """

    sha256: str
    basis: ActivationBasis
    basis_record_id: int | None


def platform_model(
    task_id: str, *, activations: ActivationStore, verdicts: GateVerdictStore
) -> PlatformModel | None:
    """The task's platform model; ``None`` before it has one (cold start)."""
    events: list[tuple[datetime, int, bool, str | None, PlatformModel]] = []
    for recorded in activations.history(task_id):
        activation = recorded.activation
        if (
            activation.provenance is Provenance.PLATFORM
            and activation.basis in _SETS_PLATFORM_MODEL
        ):
            events.append(
                (
                    activation.activated_at,
                    recorded.id,
                    False,
                    None,
                    PlatformModel(
                        activation.model_sha256, activation.basis, activation.basis_record_id
                    ),
                )
            )
    for recorded_verdict in verdicts.history(task_id):
        verdict = recorded_verdict.verdict
        if (
            verdict.candidate_provenance is Provenance.PLATFORM
            and verdict.verdict is Verdict.PASSED
        ):
            events.append(
                (
                    verdict.evaluated_at,
                    recorded_verdict.id,
                    True,
                    verdict.opponent_sha256,
                    PlatformModel(
                        verdict.candidate_sha256, ActivationBasis.GATE, recorded_verdict.id
                    ),
                )
            )
    current: PlatformModel | None = None
    for _, _, is_verdict, opponent, candidate in sorted(events, key=lambda event: event[:2]):
        if not is_verdict or opponent == (None if current is None else current.sha256):
            current = candidate
    return current


def platform_model_sha256(
    task_id: str, *, activations: ActivationStore, verdicts: GateVerdictStore
) -> str | None:
    """The SHA-256 of the task's platform model; ``None`` before it has one (cold start)."""
    found = platform_model(task_id, activations=activations, verdicts=verdicts)
    return None if found is None else found.sha256
