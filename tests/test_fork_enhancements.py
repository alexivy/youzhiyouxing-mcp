"""Fork 增强与修复回归测试：分组负债成员解析、全部账户卡片解析、安全开关。"""
import importlib
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import abook_accounts
import abook_groups_detail
import abook_performance
from yzyx import fx, live


def test_parse_account_rows_includes_liability_and_ignores_sidebar():
    sample_msgs = [
        # 资产成员（含 phx-value-id）
        {"0": ' phx-value-id="1001"', "1": "股票账户", "2": "¥", "3": "10,000.00", "4": "¥", "5": "500.00"},
        # 分组内负债成员（无 phx-value-id，带 hover:text-primary）
        {
            "d": [[
                {
                    "0": ' href="/abooks/accounts/2002"',
                    "1": ' data-phx-link-state="push"',
                    "2": ' class="hover:text-primary"',
                    "3": {"0": "负债账本", "s": 0},
                },
                {"0": "100.00", "s": 2},
                "",
                "¥",
                "-3,210.50",
            ]]
        },
        # 左侧全局导航栏卡片（未进本分组，不应被误收进本组成员）
        [
            {
                "0": ' href="/abooks/accounts/3003"',
                "1": ' data-phx-link-state="push"',
                "2": ' class="block rounded-xl border bg-white"',
                "3": {"0": "未分组账户", "1": {"0": "1天前更新"}, "2": "¥", "3": "999.00", "6": "0.00", "8": "暂无"},
            }
        ],
    ]
    rows = abook_groups_detail.parse_account_rows(sample_msgs)
    assert set(rows.keys()) == {"1001", "2002"}
    assert rows["1001"]["name"] == "股票账户"
    assert rows["1001"]["balance"] == 10000.0
    assert rows["1001"]["profit"] == 500.0
    assert rows["2002"]["name"] == "负债账本"
    assert rows["2002"]["balance"] == -3210.5
    assert rows["2002"]["currency"] == "¥"
    assert rows["2002"]["kind"] == "liability"


def test_parse_all_account_cards():
    msgs = [[
        {
            "0": ' href="/abooks/accounts/100001"',
            "2": ' class="block rounded-xl"',
            "3": {
                "0": "示例负债账户",
                "1": {"0": "1天前更新"},
                "2": "¥",
                "3": "-1,234.56",
                "6": "-100.00",
                "8": "暂无",
            },
        },
        {
            "0": ' href="/abooks/accounts/100002"',
            "2": ' class="block rounded-xl"',
            "3": {
                "0": "示例独立账户",
                "1": {"0": "2026-12-05 更新"},
                "2": "¥",
                "3": "5,000.00",
                "6": "200.00",
                "8": "4.00%",
            },
        },
    ]]
    cards = abook_accounts.parse_all_account_cards(msgs)
    assert len(cards) == 2
    assert cards[0]["id"] == "100001" and cards[0]["balance"] == -1234.56
    assert cards[1]["id"] == "100002" and cards[1]["name"] == "示例独立账户"


def test_disable_fx_and_benchmark_env_flags(monkeypatch):
    monkeypatch.setenv("YZYX_DISABLE_FX", "1")
    assert fx.fetch_rates() is None
    monkeypatch.setenv("YZYX_DISABLE_BENCHMARK", "1")
    assert abook_performance.fetch_benchmark("2026-01-01", "2026-12-31") is None


def test_read_only_guard(monkeypatch):
    monkeypatch.setenv("YZYX_READ_ONLY", "1")
    with pytest.raises(live.WriteError):
        live.update_cell_record(None, "1", "100", "2026-12-31")  # type: ignore[arg-type]

    monkeypatch.setenv("YZYX_DISABLE_FX", "1")
    monkeypatch.setenv("YZYX_DISABLE_BENCHMARK", "1")
    import yzyx.mcp_server as ms
    importlib.reload(ms)
    tools = set(ms.mcp._tool_manager._tools.keys())
    assert "yzyx_accounts" in tools
    for w in ("yzyx_update_cell", "yzyx_add_record", "yzyx_update_assets",
              "yzyx_cashflow_write", "yzyx_goals_write", "yzyx_abook_config"):
        assert w not in tools
    assert "fx" not in ms.mcp._tool_manager._tools["yzyx_members"].parameters.get("properties", {})
    assert "benchmark" not in ms.mcp._tool_manager._tools["yzyx_performance"].parameters.get("properties", {})


def test_snapshot_only_metrics_sanitized_by_default(monkeypatch):
    import abook_account

    # 纯余额快照账户（0 流水）
    snap_rows = [
        ["2026-12-31", "银行卡A", "2,000.00", "¥", "2,000.00"],
        ["2025-01-01", "银行卡A", "100,000.00", "¥", "100,000.00"],
    ]
    monkeypatch.delenv("YZYX_SANITIZE_SNAPSHOT_METRICS", raising=False)

    perf = abook_performance.performance(snap_rows)
    assert perf["account_mode"] == "snapshot_only"
    assert perf["balance"] == 2000.0
    assert perf["profit"] is None
    assert perf["snapshot_adjust"] is None
    assert perf["xirr_pct"] is None
    assert perf["twr_pct"] is None
    assert perf["curve"] == []

    summary = abook_account.summarize(snap_rows)
    assert summary["account_mode"] == "snapshot_only"
    assert summary["snapshot_adjust_net"] is None

    # 网页卡片同样清空误导性累计收益
    cards = [{"id": "100001", "name": "示例现金快照", "balance": 2000.0,
              "cumulative_return": -98000.0, "cumulative_return_text": "-98,000.00", "annualized": "暂无"}]
    cleaned = abook_accounts.apply_snapshot_metrics_policy(cards, {"100001"})
    assert cleaned[0]["account_mode"] == "snapshot_only"
    assert cleaned[0]["cumulative_return"] is None
    assert cleaned[0]["cumulative_return_text"] is None
    assert cleaned[0]["annualized"] is None

    # 显式设为 0 时关闭净化，恢复原计算
    monkeypatch.setenv("YZYX_SANITIZE_SNAPSHOT_METRICS", "0")
    raw_perf = abook_performance.performance(snap_rows)
    assert "account_mode" not in raw_perf
    assert raw_perf["profit"] == 2000.0
    assert raw_perf["xirr_pct"] is not None
    raw_cards = abook_accounts.apply_snapshot_metrics_policy(cards, {"100001"})
    assert raw_cards[0]["cumulative_return"] == -98000.0
