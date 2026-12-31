"""Offline tests for /token. No bot or database connection required."""

from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from atribot.commands.bromidic.token_report.data import build_report
from atribot.LLMchat.token_manage import TokenManager


def _row(model, prompt, output, cached=None, recorded=None):
    row = {
        "model": model,
        "model_total": prompt + output,
        "prompt_tokens": prompt,
        "completion_tokens": output,
    }
    if cached is not None:
        row.update(cached_tokens=cached, cache_prompt_tokens=prompt if recorded is None else recorded)
    return row


def test_approved_example_does_not_double_count_cached_input():
    period = {
        "total_tokens": 1_286_430,
        "prompt_tokens": 1_124_800,
        "completion_tokens": 161_630,
        "cached_tokens": 875_094,
        "cache_prompt_tokens": 1_124_800,
    }
    rows = [
        _row("qwen-plus", 78_960, 8_304, 55_272),
        _row("gpt-4o-mini", 32_880, 6_656, 18_084),
        _row("deepseek-chat", 173_580, 28_260, 136_400),
    ]
    before = deepcopy((period, rows))
    report = build_report(period, rows)

    assert (period, rows) == before
    assert report.period.uncached == 249_706
    assert round(report.period.hit_rate, 1) == 77.8
    assert report.week_total == 328_640
    assert [row.model for row in report.models] == ["deepseek-chat", "qwen-plus", "gpt-4o-mini"]
    assert [row.uncached for row in report.models] == [37_180, 23_688, 14_796]
    assert [round(row.share, 1) for row in report.models] == [61.4, 26.6, 12.0]
    for row in (report.period, *report.models):
        assert row.unknown == 0
        assert row.cached + row.uncached + row.output == row.total
        assert not row.is_other


def test_fourth_model_gets_its_own_other_bucket_and_ties_are_stable():
    report = build_report({}, [_row(name, 70, 30) for name in "dbca"])
    assert [row.model for row in report.models] == ["a", "b", "c", "其它模型"]
    other = report.models[-1]
    assert other.is_other and other.share == 25
    assert other.cached is None and other.uncached is None and other.hit_rate is None
    assert other.unknown == 70


def test_other_bucket_sums_all_tail_models_and_weights_rate_by_recorded_prompt():
    report = build_report({}, [
        _row("C", 100, 10, 0), _row("D", 90, 10, 45),
        _row("F", 35, 5), _row("A", 500, 10, 300),
        _row("B", 200, 10, 125), _row("E", 25, 5, 10, 10),
    ])
    other = report.models[-1]
    assert len(report.models) == 4 and other.is_other
    assert report.week_total == 1000
    assert (other.total, other.share) == (170, 17)
    assert (other.prompt, other.output) == (150, 20)
    assert (other.cached, other.cache_prompt, other.hit_rate) == (55, 100, 55)
    assert (other.uncached, other.unknown) == (45, 50)
    assert sum(row.share for row in report.models) == pytest.approx(100)


@pytest.mark.parametrize("cache", [
    {},
    {"cached_tokens": None, "cache_prompt_tokens": None},
    {"cached_tokens": 0, "cache_prompt_tokens": 0},
    {"cached_tokens": 201, "cache_prompt_tokens": 200},
])
def test_unreported_or_unreliable_cache_does_not_count_as_miss(cache):
    raw = {"prompt_tokens": 200, "completion_tokens": 5, **cache}
    report = build_report(raw, [raw])
    for row in (report.period, report.models[0]):
        assert row.cached is None and row.hit_rate is None and row.uncached is None
        assert row.prompt == row.unknown == 200
        assert row.total == 205


def test_real_zero_hits_and_partial_coverage():
    raw = _row("test", 200, 5, cached=0, recorded=75)
    report = build_report(raw, [raw])
    for row in (report.period, report.models[0]):
        assert row.cached == row.hit_rate == 0
        assert row.uncached == 75
        assert row.unknown == 125


def test_empty_history_and_zero_total():
    report = build_report({}, [])
    assert not report.models and report.week_total == report.period.total == 0
    assert report.period.hit_rate is None
    assert build_report({}, [_row("empty", 0, 0)]).models[0].share == 0


@pytest.mark.parametrize("has_cache", [False, True])
async def test_model_query_uses_rolling_week_and_optional_cache_column(has_cache):
    manager = TokenManager.__new__(TokenManager)
    manager._has_cache_column = has_cache
    manager.db = MagicMock()
    execute = AsyncMock(return_value=[])
    manager.db.__aenter__.return_value.execute_with_pool = execute
    await manager.get_model_token_breakdown(group_id=45)

    sql, params = execute.await_args.args
    assert "created_at >= NOW() - $1 * interval '1 day'" in sql
    assert ("FILTER (WHERE cached_tokens IS NOT NULL)" in sql) == has_cache
    assert "group_id = $2" in sql and params == (7, 45)
