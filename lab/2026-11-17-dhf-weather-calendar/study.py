# ---
# jupyter:
#   jupytext:
#     formats: ipynb,py:percent
#     text_representation:
#       extension: .py
#       format_name: percent
#       format_version: '1.3'
#       jupytext_version: 1.19.6
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # `dynamic_horizon_forecast` 加權天氣與放假日採用研究：重跑
#
# 以同一份凍結資料比較四個候選的滾動起點回測（GitHub #497；前一輪為 #98）：
#
# | 候選 | 天氣 | 放假日 |
# | :--- | :--- | :--- |
# | `baseline` | 臺北 | 關 |
# | `day_off` | 臺北 | 開 |
# | `three_point` | 臺北／臺中／高雄加權 | 關 |
# | `three_point_day_off` | 臺北／臺中／高雄加權 | 開 |
#
# 起點取四個候選合格起點的交集，評估起點為最後 7 個日曆日，搜尋起點為更早且目標時段不重疊者。
# 在搜尋起點上選出最佳候選，它在評估起點贏過基線時才採用。
#
# 執行前先依 `docs/how-to/run-lab-study.md` 凍結資料並推算權重，全部變更 commit 後再執行：
#
# ```bash
# uv run --package lab python lab/2026-11-17-dhf-weather-calendar/study.py --freeze <凍結檔> --weights <臺北> <臺中> <高雄>
# ```

# %%
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import mlflow
import numpy as np
import pandas as pd
from mlflow.exceptions import MlflowException
from shiro_mlops.contracts.task_type import TrainingData
from shiro_mlops.core.config import settings
from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.features.transformers import DAY_OFF_COL, create_calendar_features
from shiro_mlops.freeze import FreezeManifest, open_freeze, read_freeze_manifest
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.runner import TaskRuntime, load_training_data
from shiro_mlops.pipelines.tracking import flatten_params

# `lab` is a non-packaged uv workspace member, so it is importable only when the repo root is
# on sys.path. `python -m lab.origins` gets that from the cwd, but a script inside a dated topic
# folder (or its paired notebook, whose kernel starts in this folder) does not.
_SEARCH_START = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
_REPO_ROOT = next(
    path
    for path in (_SEARCH_START, *_SEARCH_START.parents)
    if (path / "lab" / "__init__.py").is_file()
)
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lab.backtest import (  # noqa: E402
    BacktestMode,
    BacktestReport,
    OriginSplit,
    eligible_origins,
    recursive_regression_params,
    rolling_origin_backtest,
    split_search_and_eval_origins,
    target_hours,
    training_row_count,
)
from lab.origins import with_weather  # noqa: E402

logger = logging.getLogger(__name__)

# %% [markdown]
# ## 1. 實驗常數
#
# 訓練截止包含該小時。固定在 1/1 23:00，最後 7 個日曆日的評估起點才是 2026-12-25..12-31，
# 而且不隨凍結的日期移動；取 1/2 00:00 會整批後移一天，漏掉 12/25。

# %%
TRAINING_CUTOFF = datetime(2027, 1, 1, 23)
HORIZON_HOURS = 24
EVAL_CALENDAR_DAYS = 7
HOUR_STEP = 6
PLANNED_EVAL_ORIGINS = tuple(
    pd.date_range("2026-12-25 00:15", "2026-12-31 18:15", freq=f"{HOUR_STEP}h")
)
# 搜尋起點少於這個日曆日數時，先回報再決定是否採信結果（GitHub #497）。
MIN_SEARCH_CALENDAR_DAYS = 7
THREE_POINTS = ("Taipei", "Taichung", "Kaohsiung")
MLFLOW_EXPERIMENT_NAME = "lab/dhf-weather-calendar"
REPORT_DECIMALS = 4
BASELINE = "baseline"
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 497


# %% [markdown]
# ## 2. 候選與凍結資料


# %%
@dataclass(frozen=True)
class Candidate:
    """One task variant and the training data it reads from the shared freeze."""

    name: str
    task: TaskDefinition
    data: TrainingData


def _with_day_off(task: TaskDefinition) -> TaskDefinition:
    params = require_training(task).params.model_copy(update={"day_off": True})
    return replace_training(task, params=params)


def load_candidates(runtime: TaskRuntime, weights: Sequence[float]) -> list[Candidate]:
    """Build the four candidates; the day-off ones share their weather's training data."""
    base_task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    weighted_task = with_weather(base_task, THREE_POINTS, weights)
    candidates = []
    for task, plain, day_off in (
        (base_task, BASELINE, "day_off"),
        (weighted_task, "three_point", "three_point_day_off"),
    ):
        data = load_training_data(task, runtime, as_of=TRAINING_CUTOFF)
        candidates.append(Candidate(plain, task, data))
        candidates.append(Candidate(day_off, _with_day_off(task), data))
    return candidates


# %% [markdown]
# ## 3. 共同起點與搜尋／評估切分


# %%
def common_split(
    candidates: Sequence[Candidate], runtime: TaskRuntime, mode: BacktestMode
) -> OriginSplit:
    """Split the origins every candidate accepts; raises ``ValueError`` when none are left to search.

    The day-off switch changes no input an origin check reads, so each weather is screened
    once; the backtest still rejects an origin that a candidate cannot use.
    """
    one_per_weather = {id(candidate.data): candidate for candidate in candidates}.values()
    accepted = [
        set(eligible_origins(c.task, c.data, HORIZON_HOURS, runtime=runtime, mode=mode))
        for c in one_per_weather
    ]
    split = split_search_and_eval_origins(
        sorted(set.intersection(*accepted)),
        horizon_hours=HORIZON_HOURS,
        eval_calendar_days=EVAL_CALENDAR_DAYS,
        hour_step=HOUR_STEP,
    )
    if missing := missing_eval_origins(split):
        logger.warning("Planned evaluation origins missing: %s", ", ".join(missing))
    if (days := search_calendar_days(split)) < MIN_SEARCH_CALENDAR_DAYS:
        logger.warning("Search origins cover only %d calendar day(s)", days)
    return split


def missing_eval_origins(split: OriginSplit) -> list[str]:
    return [
        origin.isoformat() for origin in PLANNED_EVAL_ORIGINS if origin not in split.eval_origins
    ]


def search_calendar_days(split: OriginSplit) -> int:
    return len({origin.date() for origin in split.search_origins})


# %% [markdown]
# ## 4. 參考指標：逐起點比較
#
# 這些數字只供解讀，不改變採用規則。相鄰起點的 24 小時目標時段互相重疊、誤差相關，
# 因此信賴區間以起點的日曆日為單位重抽；只有 7 個日曆日，區間只能看大致範圍。


# %%
def origin_mapes(report: BacktestReport, data: TrainingData) -> pd.Series[float]:
    """Each origin's MAPE (%); their mean is the report's overall MAPE."""
    actual = data.load.set_index(DATETIME_COL)[LOAD_MW_COL]
    mapes = {}
    for origin, predicted in report.predictions.items():
        truth = actual.loc[target_hours(origin, report.horizon_hours)].to_numpy(dtype=float)
        mapes[origin] = float(np.mean(np.abs(np.asarray(predicted) - truth) / truth) * 100)
    return pd.Series(mapes, dtype=float)


def difference_interval(difference: pd.Series[float]) -> tuple[float, float]:
    """95% bootstrap interval of the mean per-origin difference, resampling calendar days."""
    days = [
        group.to_numpy(dtype=float)
        for _, group in difference.groupby(pd.DatetimeIndex(difference.index).date)
    ]
    totals = np.array([day.sum() for day in days])
    counts = np.array([len(day) for day in days])
    drawn = np.random.default_rng(BOOTSTRAP_SEED).integers(
        len(days), size=(BOOTSTRAP_RESAMPLES, len(days))
    )
    means = totals[drawn].sum(axis=1) / counts[drawn].sum(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return float(low), float(high)


def day_off_origins(origins: Sequence[pd.Timestamp], *, weekdays_only: bool) -> list[pd.Timestamp]:
    """Origins with a target hour on a 放假日, or only on one that is not a weekend."""
    touching = []
    for origin in origins:
        hours = pd.DataFrame({DATETIME_COL: target_hours(origin, HORIZON_HOURS)})
        calendar = create_calendar_features(hours, day_off=True)
        day_off = calendar[DAY_OFF_COL] == 1
        if weekdays_only:
            day_off &= calendar["is_weekend"] == 0
        if day_off.any():
            touching.append(origin)
    return touching


# %% [markdown]
# ## 5. MLflow 紀錄


# %%
def _report_metrics(prefix: str, report: BacktestReport) -> dict[str, float]:
    metrics = {f"{prefix}_overall_mape": float(report.overall_mape)}
    for step, mape in report.mape_by_horizon.items():
        metrics[f"{prefix}_mape_h{step:02d}"] = float(mape)
    return metrics


def log_lab_run(
    run_name: str,
    task: TaskDefinition,
    metrics: Mapping[str, float],
    extra_params: Mapping[str, object],
) -> None:
    """Record a lab run in MLflow without touching the Model Registry; warn and continue on failure."""
    try:
        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        mlflow.set_experiment(MLFLOW_EXPERIMENT_NAME)
        with mlflow.start_run(run_name=run_name):
            mlflow.log_params({**flatten_params(task), **extra_params})
            mlflow.log_metrics({key: float(value) for key, value in metrics.items()})
    # An unreachable tracking server surfaces as MlflowException (MLflow wraps HTTP errors);
    # local file-store failures are OSError. Anything else is a programming error and must raise.
    except (MlflowException, OSError) as exc:
        logger.warning("MLflow unavailable when logging run %s; continuing: %s", run_name, exc)


# %% [markdown]
# ## 6. 回測、選擇與採用判定


# %%
@dataclass(frozen=True)
class CandidateResult:
    candidate: Candidate
    search: BacktestReport
    eval: BacktestReport
    training_rows: int

    @property
    def eval_origin_mapes(self) -> pd.Series[float]:
        return origin_mapes(self.eval, self.candidate.data)


def evaluate(
    candidate: Candidate,
    split: OriginSplit,
    runtime: TaskRuntime,
    mode: BacktestMode,
    manifest: FreezeManifest,
) -> CandidateResult:
    search, eval_report = (
        rolling_origin_backtest(
            candidate.task, candidate.data, origins, HORIZON_HOURS, runtime=runtime, mode=mode
        )
        for origins in (split.search_origins, split.eval_origins)
    )
    # 訓練列數取最後一個評估起點，揭露三點嚴格缺值造成的訓練列損失。
    rows = training_row_count(candidate.task, candidate.data, split.eval_origins[-1])
    log_lab_run(
        run_name=candidate.name,
        task=candidate.task,
        metrics={
            **_report_metrics("search", search),
            **_report_metrics("eval", eval_report),
            "training_rows": rows,
        },
        extra_params={
            "candidate": candidate.name,
            "freeze_sha256": manifest.sha256,
            "training_cutoff": TRAINING_CUTOFF.isoformat(),
            "backtest_mode": mode.value,
            "horizon_hours": HORIZON_HOURS,
        },
    )
    return CandidateResult(candidate, search, eval_report, rows)


def _round(value: float) -> float:
    return round(float(value), REPORT_DECIMALS)


def _degraded_origins(report: BacktestReport) -> int:
    return sum(mode is ForecastMode.DEGRADED for mode in report.forecast_modes.values())


def _versus_baseline(result: CandidateResult, baseline: CandidateResult) -> dict[str, object]:
    difference = result.eval_origin_mapes - baseline.eval_origin_mapes
    return {
        "origins_won": int((difference < 0).sum()),
        "origins_won_ratio": _round((difference < 0).mean()),
        "mape_difference": _round(difference.mean()),
        "mape_difference_ci95": [_round(bound) for bound in difference_interval(difference)],
    }


def _day_off_mapes(result: CandidateResult) -> dict[str, object]:
    mapes = result.eval_origin_mapes
    groups: dict[str, object] = {}
    for name, weekdays_only in (("day_off", False), ("weekday_day_off", True)):
        origins = day_off_origins(result.eval.origins, weekdays_only=weekdays_only)
        groups[name] = {
            "origins": len(origins),
            "mape": _round(mapes.loc[origins].mean()) if origins else None,
        }
    return groups


def _summarize(result: CandidateResult, baseline: CandidateResult) -> dict[str, object]:
    task = result.candidate.task
    summary: dict[str, object] = {
        "weather": [
            [p.location.alias, p.weight] for p in require_training(task).weather.reference_points
        ],
        "params": recursive_regression_params(task).model_dump(),
        "training_rows": result.training_rows,
        "min_history_hours": result.eval.min_history_hours,
        "search_overall_mape": _round(result.search.overall_mape),
        "eval_overall_mape": _round(result.eval.overall_mape),
        "search_degraded_origins": _degraded_origins(result.search),
        "eval_degraded_origins": _degraded_origins(result.eval),
        "search_mape_by_horizon": {k: _round(v) for k, v in result.search.mape_by_horizon.items()},
        "eval_mape_by_horizon": {k: _round(v) for k, v in result.eval.mape_by_horizon.items()},
        "eval_mape_by_origin": {
            origin.isoformat(): _round(mape)
            for origin, mape in zip(result.eval.origins, result.eval_origin_mapes, strict=True)
        },
        "eval_mape_on_day_off_targets": _day_off_mapes(result),
    }
    if result is not baseline:
        summary["eval_versus_baseline"] = _versus_baseline(result, baseline)
    return summary


def run_study(
    freeze: Path, weights: Sequence[float], mode: BacktestMode = BacktestMode.STANDARD
) -> dict[str, object]:
    """Backtest the four candidates; only the standard mode can decide adoption."""
    runtime = open_freeze(freeze)
    manifest = read_freeze_manifest(freeze)
    if manifest.frozen_at <= TRAINING_CUTOFF:
        raise ValueError(
            f"{freeze} was frozen at {manifest.frozen_at.isoformat()}, "
            f"before the training cutoff {TRAINING_CUTOFF.isoformat()} had passed"
        )
    candidates = load_candidates(runtime, weights)
    split = common_split(candidates, runtime, mode)
    results = {c.name: evaluate(c, split, runtime, mode, manifest) for c in candidates}
    baseline = results[BASELINE]
    best = min(
        (result for name, result in results.items() if name != BASELINE),
        key=lambda result: result.search.overall_mape,
    )
    beats = best.eval.beats(baseline.eval)
    return {
        "freeze": str(freeze),
        "frozen_at": manifest.frozen_at.isoformat(),
        "freeze_sha256": manifest.sha256,
        "training_cutoff": TRAINING_CUTOFF.isoformat(),
        "backtest_mode": mode.value,
        "weights": dict(zip(THREE_POINTS, weights, strict=True)),
        "horizon_hours": HORIZON_HOURS,
        "search_origins": [origin.isoformat() for origin in split.search_origins],
        "eval_origins": [origin.isoformat() for origin in split.eval_origins],
        "search_calendar_days": search_calendar_days(split),
        "eval_calendar_days": split.eval_calendar_days,
        "missing_eval_origins": missing_eval_origins(split),
        "candidates": {name: _summarize(result, baseline) for name, result in results.items()},
        "best_candidate_on_search": best.candidate.name,
        "best_beats_baseline_on_eval": beats,
        "adopt": mode is BacktestMode.STANDARD and beats,
    }


# %% [markdown]
# ## 7. 執行入口


# %%
def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backtest the weighted-weather and day-off candidates on one data freeze."
    )
    parser.add_argument(
        "--freeze",
        required=True,
        type=Path,
        help="Data freeze file (python -m shiro_mlops.freeze).",
    )
    parser.add_argument(
        "--weights",
        nargs=len(THREE_POINTS),
        type=float,
        required=True,
        help="Weights for Taipei, Taichung and Kaohsiung (from lab.regional_weights).",
    )
    parser.add_argument(
        "--mode",
        choices=[mode.value for mode in BacktestMode],
        default=BacktestMode.STANDARD.value,
        help="Backtest mode (default standard; weather_known is a diagnostic and never adopts).",
    )
    parser.add_argument("--output", type=Path, help="Also write the JSON summary to this path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    args = _parse_args(argv)
    checkout = GitCheckout(_REPO_ROOT)
    if checkout.uncommitted_changes():
        logger.warning("Uncommitted changes: the report's numbers must come from a commit")
    summary = {
        "git_revision": checkout.head(),
        **run_study(args.freeze, args.weights, BacktestMode(args.mode)),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
