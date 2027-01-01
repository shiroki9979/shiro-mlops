"""Forecast track record named states, artifact serialization and the empty compilation."""

from datetime import datetime, timedelta

import pytest

from shiro_mlops.data.forecast_track_record import (
    ForecastTrackRecord,
    InsufficientTrackRecord,
    TrackRecordMetrics,
    TrackRecordPair,
    compile_forecast_track_record,
    track_record_from_artifact,
    track_record_to_artifact,
    uncompiled_track_record,
)

CUTOFF = datetime(2026, 11, 20, 10, 0)


def _pair(target_hour: datetime, lead: int, predicted: float, actual: float) -> TrackRecordPair:
    return TrackRecordPair(
        issued_at=target_hour - timedelta(hours=lead) + timedelta(minutes=45),
        target_hour=target_hour,
        predicted_load_mw=predicted,
        actual_load_mw=actual,
    )


def _one_pair_per_day(days: int) -> list[TrackRecordPair]:
    return [
        _pair(datetime(2026, 11, 20, 9, 0) - timedelta(days=offset), 1, 30000.0, 25000.0)
        for offset in range(days)
    ]


def test_under_seven_days_is_insufficient_without_metrics() -> None:
    record = compile_forecast_track_record(CUTOFF, _one_pair_per_day(6))

    assert isinstance(record, InsufficientTrackRecord)
    assert record.accumulated_days == 6
    assert record.metrics is None


def test_seven_days_is_the_full_track_record_with_metrics() -> None:
    record = compile_forecast_track_record(CUTOFF, _one_pair_per_day(7))

    assert isinstance(record, ForecastTrackRecord)
    assert record.accumulated_days == 7
    assert record.metrics is not None


def test_seven_days_without_metrics_cannot_be_constructed() -> None:
    with pytest.raises(ValueError, match="metrics"):
        ForecastTrackRecord(cutoff=CUTOFF, accumulated_days=7, metrics=None)  # type: ignore[arg-type]


def test_under_seven_days_with_metrics_cannot_be_constructed() -> None:
    metrics = compile_forecast_track_record(CUTOFF, _one_pair_per_day(7)).metrics
    assert isinstance(metrics, TrackRecordMetrics)

    with pytest.raises(ValueError, match="accumulated_days"):
        ForecastTrackRecord(cutoff=CUTOFF, accumulated_days=6, metrics=metrics)

    with pytest.raises(ValueError, match="accumulated_days"):
        InsufficientTrackRecord(cutoff=CUTOFF, accumulated_days=7)


def test_compilation_with_no_pairs_is_insufficient_zero_days() -> None:
    record = compile_forecast_track_record(CUTOFF, ())

    assert isinstance(record, InsufficientTrackRecord)
    assert record.cutoff == CUTOFF
    assert record.accumulated_days == 0
    assert record.metrics is None


def test_uncompiled_track_record_is_insufficient_zero_days_at_the_hour() -> None:
    record = uncompiled_track_record(datetime(2026, 11, 20, 10, 35))

    assert record == InsufficientTrackRecord(cutoff=CUTOFF, accumulated_days=0)


def test_artifact_roundtrip_keeps_insufficient_and_full_records() -> None:
    insufficient = compile_forecast_track_record(CUTOFF, _one_pair_per_day(3))
    full = compile_forecast_track_record(CUTOFF, _one_pair_per_day(7))

    insufficient_artifact = track_record_to_artifact(insufficient)
    full_artifact = track_record_to_artifact(full)

    assert insufficient_artifact == {
        "cutoff": "2026-11-20T10:00:00",
        "accumulated_days": 3,
        "metrics": None,
    }
    assert track_record_from_artifact(insufficient_artifact) == insufficient
    assert track_record_from_artifact(full_artifact) == full
    assert full_artifact["metrics"] is not None
    assert full_artifact["cutoff"] == "2026-11-20T10:00:00"


def test_artifact_with_seven_days_and_no_metrics_is_rejected() -> None:
    with pytest.raises(ValueError, match="metrics"):
        track_record_from_artifact(
            {"cutoff": "2026-11-20T10:00:00", "accumulated_days": 7, "metrics": None}
        )


def test_artifact_under_seven_days_with_metrics_is_rejected() -> None:
    full = track_record_to_artifact(compile_forecast_track_record(CUTOFF, _one_pair_per_day(7)))

    with pytest.raises(ValueError, match="metrics"):
        track_record_from_artifact(
            {"cutoff": "2026-11-20T10:00:00", "accumulated_days": 3, "metrics": full["metrics"]}
        )
