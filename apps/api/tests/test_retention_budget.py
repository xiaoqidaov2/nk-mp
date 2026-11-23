"""观测表预算判定：行数触发删除，文件大小只触发"需要压缩"的告警。"""

from __future__ import annotations

from app.config import Settings
from app.services.retention import budget_state

GB = 1024**3


def _settings(**overrides) -> Settings:
    return Settings(**overrides)


def test_rows_over_budget_triggers_pruning() -> None:
    settings = _settings(observation_max_rows=1000, observation_max_bytes=6 * GB)
    assert budget_state(size_bytes=1 * GB, rows=1001, settings=settings) == "prune_rows"


def test_big_file_with_few_rows_is_fragmentation_not_data_loss() -> None:
    """以字节触发会永远为真（DELETE 不缩小文件）：只能告警，不能再删数据。"""
    settings = _settings(observation_max_rows=1000, observation_max_bytes=6 * GB)
    assert budget_state(size_bytes=9 * GB, rows=500, settings=settings) == "fragmented"


def test_within_both_budgets_is_ok() -> None:
    settings = _settings(observation_max_rows=1000, observation_max_bytes=6 * GB)
    assert budget_state(size_bytes=1 * GB, rows=500, settings=settings) == "ok"
