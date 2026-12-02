"""LightGBM settings shared by the regression and classification types."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt

if TYPE_CHECKING:
    import lightgbm as lgb

MODEL_FILE = "model.txt"
# 固定種子讓同一份訓練資料重新訓練時得到相同模型；各任務類型只再補上自己的 objective。
LIGHTGBM_BASE_PARAMS: dict[str, Any] = {"boosting_type": "gbdt", "random_state": 42, "verbose": -1}


class LightGBMParams(BaseModel):
    """Tunable LightGBM parameters; each task type fixes its own objective and seed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    n_estimators: PositiveInt
    learning_rate: PositiveFloat
    num_leaves: int = Field(ge=2)


def read_booster(directory: Path) -> lgb.Booster:
    """The booster in LightGBM's native text format ``model.txt`` (ADR-0010)."""
    # WHY-NOT(lgb): 用到時才 import；lightgbm 4.7.0 在 python -OO 下一 import 就崩潰，
    # 放在模組頂層會讓只讀任務設定的 CLI（smoke check 的 --help）在解析參數前就失敗。
    import lightgbm as lgb

    return lgb.Booster(model_file=str(directory / MODEL_FILE))
