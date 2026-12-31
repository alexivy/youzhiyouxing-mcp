"""yzyx MCP server（stdio，全异步非阻塞）。

环境变量开关（默认均关闭，保持与上游行为兼容；设为 1/true/yes 生效）：
  YZYX_READ_ONLY=1          不注册全部 6 个写工具，且禁用 yzyx_channels --refresh
  YZYX_DISABLE_FX=1         隐藏 yzyx_members/yzyx_four_money 的 fx 参数并禁用外部汇率接口
  YZYX_DISABLE_BENCHMARK=1  隐藏 yzyx_performance 的 benchmark 参数并禁用外部基准行情接口

Cookie 读取规则见 client.py（默认 ~/.config/yzyx/cookie.txt）。
"""
from __future__ import annotations

import json
import os

import anyio
from mcp.server.fastmcp import FastMCP

from . import parsers
from .cli import fetch_inventory
from .client import AuthError, Client


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


READ_ONLY = _flag("YZYX_READ_ONLY")
DISABLE_FX = _flag("YZYX_DISABLE_FX")
DISABLE_BENCHMARK = _flag("YZYX_DISABLE_BENCHMARK")

mcp = FastMCP("yzyx")


def _write_tool():
    return (lambda fn: fn) if READ_ONLY else mcp.tool()


def _run(fn):
    try:
        with Client() as c:
            return json.dumps(fn(c), ensure_ascii=False, indent=2)
    except AuthError as e:
        return json.dumps({"error": "auth", "message": str(e)}, ensure_ascii=False)


async def _run_async(fn):
    return await anyio.to_thread.run_sync(_run, fn)


@mcp.tool()
async def yzyx_status() -> str:
    """检查有知有行网页版登录态（Cookie 是否有效）。"""
    def f(c: Client):
        c.get_html("/dashboard")
        return {"ok": True, "message": "Cookie 有效，已登录。"}
    return await _run_async(f)


@mcp.tool()
async def yzyx_overview() -> str:
    """家庭财务总览：总资产、更新日期、月度资产/负债变化、投资年化、今年净投入、本月现金流、财务晴雨表六项比率、心理账户目标。"""
    return await _run_async(lambda c: parsers.parse_overview(c.get_html("/dashboard")))


@mcp.tool()
async def yzyx_inventory(category: str = "") -> str:
    """资产盘点：五大分类小计与账户清单（cid、名称、金额、日期）。category 可选 liquid_assets/fixed_assets/investment/receivables/liabilities，空=全部。"""
    return await _run_async(lambda c: fetch_inventory(c, category or None))


@mcp.tool()
async def yzyx_cell(cid: str) -> str:
    """某个盘点账户（cid 来自 yzyx_inventory）的当前金额与最近记录。"""
    return await _run_async(lambda c: parsers.parse_cell(c.get_html(f"/balance/inventory?cid={cid}")))


@mcp.tool()
async def yzyx_accounts() -> str:
    """【只读】投资记账全部账户清单（包含未加入任何汇总分组的独立账户，如负债、收入、换汇等账户）：返回每个账户的 id、名称、更新时间、币种、当前金额、累计收益与年化收益率。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("abook_accounts.py", ["--json"], timeout=120)


@mcp.tool()
async def yzyx_groups() -> str:
    """投资记账分组汇总：每组总资产、累计收益、年化收益率。单个账户详情静态读取到不了（页面 websocket 加载），结果中含注脚。"""
    return await _run_async(lambda c: parsers.parse_abooks(c.get_html("/abooks")))


@_write_tool()
async def yzyx_update_cell(cid: str, amount: str, date: str = "", comment: str = "") -> str:
    """【写操作】给资产盘点账户新增一条金额记录（cid 来自 yzyx_inventory；amount 如 "12345.67"；date 为 YYYY-MM-DD，空=今天；comment 备注可空）。提交后自动读回验证并在结果中标注 verified_by_readback。本工具禁止删除：没有任何删除工具，写入通道在代码层硬禁删除类事件。"""
    import datetime

    from .live import WriteError, update_cell_record

    def _do():
        try:
            with Client() as c:
                prev = os.environ.get("YZYX_OP_SOURCE")
                os.environ["YZYX_OP_SOURCE"] = "mcp:yzyx_update_cell"
                try:
                    result = update_cell_record(
                        c, cid, amount,
                        date or datetime.date.today().isoformat(), comment)
                finally:
                    if prev is None:
                        os.environ.pop("YZYX_OP_SOURCE", None)
                    else:
                        os.environ["YZYX_OP_SOURCE"] = prev
                return json.dumps(result, ensure_ascii=False, indent=2)
        except AuthError as e:
            return json.dumps({"error": "auth", "message": str(e)}, ensure_ascii=False)
        except WriteError as e:
            return json.dumps({"error": "write", "message": str(e)}, ensure_ascii=False)

    return await anyio.to_thread.run_sync(_do)


@_write_tool()
async def yzyx_add_record(account: str, date: str, amount: str, comment: str,
                          channel: str = "", type: str = "TRANSFER_IN",
                          to_account: str = "", to_amount: str = "") -> str:
    """【写操作】给投资记账账户记一笔流水（经 abook_record.py 子进程）。"""
    from .script_bridge import run_script_json_async
    args = ["add", "--json", "--account", account, "--date", date,
            "--amount", amount, "--comment", comment, "--type", type]
    if channel:
        args += ["--channel", channel]
    if to_account:
        args += ["--to-account", to_account]
    if to_amount:
        args += ["--to-amount", to_amount]
    return await run_script_json_async("abook_record.py", args, timeout=600,
                                       source="mcp:yzyx_add_record")


@_write_tool()
async def yzyx_update_assets(account: str = "", name: str = "", total: str = "",
                             channels: str = "", date: str = "") -> str:
    """【写操作】更新投资记账账户的资产总额快照（经 abook_update_assets.py 子进程）。"""
    from .script_bridge import run_script_json_async
    args = ["--json"]
    if account:
        args += ["--account", account]
    if name:
        args += ["--name", name]
    if total:
        args += ["--total", total]
    for pair in channels.split(","):
        pair = pair.strip()
        if pair:
            args += ["--channel", pair]
    if date:
        args += ["--date", date]
    return await run_script_json_async("abook_update_assets.py", args, timeout=600,
                                       source="mcp:yzyx_update_assets")


@_write_tool()
async def yzyx_cashflow_write(action: str, category: str = "expense", year: int = 2026,
                              cellid: str = "", variety: str = "", name: str = "",
                              amount: str = "", periodic: str = "",
                              category_name: str = "") -> str:
    """【写操作】现金流预算项读写（经 cashflow_write.py 子进程）。"""
    from .script_bridge import run_script_json_async
    args = [action, "--json", "--category", category, "--year", str(year)]
    if action in ("show", "set"):
        if not cellid:
            return json.dumps({"error": "bad_args", "message": "show/set 需要 cellid"},
                              ensure_ascii=False)
        args += ["--cellid", cellid]
    if action == "create":
        if not (variety and name and amount):
            return json.dumps({"error": "bad_args",
                               "message": "create 需要 variety、name、amount"},
                              ensure_ascii=False)
        args += ["--variety", variety, "--name-to", name, "--amount", amount, "--yes"]
        if periodic:
            args += ["--periodic", periodic]
        if category_name:
            args += ["--category-name", category_name]
    if action == "set":
        args += ["--yes"]
        if amount:
            args += ["--amount", amount]
        if name:
            args += ["--name-to", name]
        if periodic:
            args += ["--periodic", periodic]
        if category_name:
            args += ["--category-name", category_name]
    if action not in ("list", "show", "set", "create"):
        return json.dumps({"error": "bad_args", "message": f"未知 action {action}"},
                          ensure_ascii=False)
    src = "mcp:yzyx_cashflow_write" if action in ("set", "create") else None
    return await run_script_json_async("cashflow_write.py", args, timeout=600, source=src)


@_write_tool()
async def yzyx_goals_write(action: str, mid: str = "", name: str = "",
                           target_amount: str = "", target_date: str = "",
                           goal: str = "", memo: str = "", template: str = "") -> str:
    """【写操作】心理账户读写（经 goals_write.py 子进程）。"""
    from .script_bridge import run_script_json_async
    args = [action, "--json"]
    if action in ("show", "edit"):
        if not mid:
            return json.dumps({"error": "bad_args", "message": "show/edit 需要 mid"},
                              ensure_ascii=False)
        args += ["--mid", mid]
    if action == "create":
        if not name:
            return json.dumps({"error": "bad_args", "message": "create 需要 name"},
                              ensure_ascii=False)
        args += ["--name", name, "--yes"]
        if template:
            args += ["--template", template]
    if action == "edit":
        args += ["--yes"]
        if name:
            args += ["--name", name]
    if action in ("create", "edit"):
        if target_amount:
            args += ["--target-amount", target_amount]
        if target_date:
            args += ["--target-date", target_date]
        if goal:
            args += ["--goal", goal]
        if memo:
            args += ["--memo", memo]
    if action not in ("list", "show", "create", "edit"):
        return json.dumps({"error": "bad_args", "message": f"未知 action {action}"},
                          ensure_ascii=False)
    src = "mcp:yzyx_goals_write" if action in ("create", "edit") else None
    return await run_script_json_async("goals_write.py", args, timeout=600, source=src)


@_write_tool()
async def yzyx_abook_config(action: str, account_id: str = "", name: str = "",
                            loc: str = "", name_to: str = "", memo: str = "",
                            four_money: str = "", currency: str = "", term: str = "",
                            returns: str = "", perspective: str = "",
                            view_ids: str = "") -> str:
    """【写操作】投资账户设置与归档（经 abook_config.py 子进程）。"""
    from .script_bridge import run_script_json_async
    args = [action, "--json"]
    if account_id:
        args += ["--id", account_id]
    elif action in ("show", "archive", "unarchive") and name:
        args += ["--name", name]
    elif action == "set" and loc:
        args += ["--loc", loc]
    else:
        return json.dumps({"error": "bad_args",
                           "message": "需要 account_id，或 show/archive/unarchive 用 name、set 用 loc"},
                          ensure_ascii=False)
    if action in ("archive", "unarchive"):
        args += ["--yes"]
    if action == "set":
        args += ["--yes"]
        pairs = [("--name-to", name_to), ("--memo", memo),
                 ("--four-money", four_money), ("--currency", currency),
                 ("--term", term), ("--returns", returns),
                 ("--perspective", perspective), ("--view-ids", view_ids)]
        if not any(v for _, v in pairs):
            return json.dumps({"error": "bad_args", "message": "set 至少给一个要改的字段"},
                              ensure_ascii=False)
        for flag, v in pairs:
            if v:
                args += [flag, v]
    if action not in ("show", "set", "archive", "unarchive"):
        return json.dumps({"error": "bad_args", "message": f"未知 action {action}"},
                          ensure_ascii=False)
    src = "mcp:yzyx_abook_config" if action in ("set", "archive", "unarchive") else None
    return await run_script_json_async("abook_config.py", args, timeout=600, source=src)


@mcp.tool()
async def yzyx_cashflow_forecast(start_cash: float, salary: float,
                                 monthly_expense: float, start_month: str = "",
                                 months: int = 12, events: str = "",
                                 recurring: str = "") -> str:
    """【只读·纯本地计算】未来现金流推演：起始可用现金 + 月工资 - 月日常支出，逐月推演月末余额。"""
    from .script_bridge import run_script_json_async
    args = ["--json", "--start-cash", str(start_cash), "--salary", str(salary),
            "--monthly-expense", str(monthly_expense), "--months", str(months)]
    if start_month:
        args += ["--start-month", start_month]
    for pair in events.split(","):
        if pair.strip():
            args += ["--event", pair.strip()]
    for pair in recurring.split(","):
        if pair.strip():
            args += ["--recurring", pair.strip()]
    return await run_script_json_async("cashflow_forecast.py", args, timeout=60)


@mcp.tool()
async def yzyx_account(account_id: str = "", name: str = "", recent: int = 10) -> str:
    """【只读】单个投资账户明细：重放余额、累计投入/转出、快照次数与最近记录。account_id 与 name 二选一（name 需在本地账户映射中）。优先读取本地最新全量备份秒级返回。"""
    from .script_bridge import run_script_json_async
    args = ["--json", "--recent", str(recent)]
    if account_id:
        args += ["--id", account_id]
    elif name:
        args += ["--name", name]
    else:
        return json.dumps({"error": "bad_args", "message": "account_id 与 name 至少给一个"},
                          ensure_ascii=False)
    return await run_script_json_async("abook_account.py", args, timeout=600)


@mcp.tool()
async def yzyx_channels(account_id: str = "", name: str = "",
                        refresh: bool = False) -> str:
    """【只读】渠道检测：探测投资账户的资产更新表单形态——total 单金额还是 composition 多渠道（含渠道顺序与币种），并与本地账户映射缓存比对。"""
    from .script_bridge import run_script_json_async
    args = ["--json"]
    if account_id:
        args += ["--id", account_id]
        if name:
            args += ["--name", name]
    elif name:
        args += ["--name", name]
    else:
        return json.dumps({"error": "bad_args",
                           "message": "account_id 与 name 至少给一个"},
                          ensure_ascii=False)
    if refresh and not READ_ONLY:
        args.append("--refresh")
    return await run_script_json_async("abook_channels.py", args, timeout=300)


@mcp.tool()
async def yzyx_groups_detail(view: str = "") -> str:
    """【只读】投资记账分组明细：每个分组的成员账户清单（含资产与负债成员）与各自余额/累计收益。view 可选（分组 id），空=全部分组；已归档账户不在成员名单内。"""
    from .script_bridge import run_script_json_async
    args = ["--json"] + (["--view", view] if view else [])
    return await run_script_json_async("abook_groups_detail.py", args, timeout=900)


@mcp.tool()
async def yzyx_cashflow(year: str = "") -> str:
    """【只读】年度现金流（预算口径）：预估收入/支出/结余/储蓄率与收支构成、支出预算追踪、收入追踪。year 可选，如 "2025" 或 "2025,2026"，空=当前年。"""
    from .script_bridge import run_script_json_async
    args = ["--json"] + (["--year", year] if year else [])
    return await run_script_json_async("cashflow.py", args, timeout=300)


if DISABLE_FX:
    @mcp.tool()
    async def yzyx_members() -> str:
        """【只读】分成员盘点汇总：按家庭成员的分类小计、负债与人民币净额占比（外币单列展示，已禁用外币汇率外部接口）。"""
        from .script_bridge import run_script_json_async
        return await run_script_json_async("cell_members.py", ["--json"], timeout=300)
else:
    @mcp.tool()
    async def yzyx_members(fx: bool = False) -> str:
        """【只读】分成员盘点汇总：按家庭成员的分类小计、负债与人民币净额占比。fx=true 时外币按公开参考汇率折人民币并给出折算后净额（默认外币单列未折算）。"""
        from .script_bridge import run_script_json_async
        return await run_script_json_async("cell_members.py", ["--json"] + (["--fx"] if fx else []), timeout=300)


@mcp.tool()
async def yzyx_calendar() -> str:
    """【只读】资产月历：按分类（流动/投资/固定资产/应收款/负债）的当前金额、年度增减与 1-12 月逐月金额（全部成员、当前年口径）。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("balance_calendar.py", ["--json"], timeout=300)


if DISABLE_FX:
    @mcp.tool()
    async def yzyx_four_money() -> str:
        """【只读】四笔钱配置：活钱/稳健/长期/保险的汇总、占比与逐项资产（成员/币种/金额；已禁用外币汇率外部接口）。"""
        from .script_bridge import run_script_json_async
        return await run_script_json_async("four_money.py", ["--json"], timeout=300)
else:
    @mcp.tool()
    async def yzyx_four_money(fx: bool = False) -> str:
        """【只读】四笔钱配置：活钱/稳健/长期/保险的汇总、占比与逐项资产（成员/币种/金额）。fx=true 时每类另给折人民币总计。"""
        from .script_bridge import run_script_json_async
        return await run_script_json_async("four_money.py", ["--json"] + (["--fx"] if fx else []), timeout=300)


@mcp.tool()
async def yzyx_search(query: str = "", amount: float = 0, date_from: str = "",
                      date_to: str = "", record_type: str = "") -> str:
    """【只读】全局记录搜索：在最近一份全量备份里跨全部投资账户检索记录。"""
    from .script_bridge import run_script_json_async
    args = ["--json"]
    if query:
        args.append(query)
    if amount:
        args += ["--amount", str(amount)]
    if date_from:
        args += ["--from", date_from]
    if date_to:
        args += ["--to", date_to]
    if record_type:
        args += ["--type", record_type]
    return await run_script_json_async("abook_search.py", args, timeout=120)


if DISABLE_BENCHMARK:
    @mcp.tool()
    async def yzyx_performance(account_id: str = "") -> str:
        """【只读】逐账户绩效（基于最近一份全量备份）：余额、累计净投入、累计收益、XIRR 年化与时间加权收益率。account_id 空=全部账户（已禁用外部基准行情接口）。"""
        from .script_bridge import run_script_json_async
        args = ["--json"] + (["--account", account_id] if account_id else [])
        return await run_script_json_async("abook_performance.py", args, timeout=300)
else:
    @mcp.tool()
    async def yzyx_performance(account_id: str = "", benchmark: bool = False) -> str:
        """【只读】逐账户绩效（基于最近一份全量备份）：余额、累计净投入、累计收益、XIRR 年化与时间加权收益率。account_id 空=全部账户；benchmark=true 时附沪深300同期涨幅。"""
        from .script_bridge import run_script_json_async
        args = ["--json"] + (["--account", account_id] if account_id else []) \
            + (["--benchmark"] if benchmark else [])
        return await run_script_json_async("abook_performance.py", args, timeout=300)


@mcp.tool()
async def yzyx_monthly_report(month: str = "") -> str:
    """【只读】月度财务简报：指定月份（YYYY-MM，空=上个月）的总资产变化与归因拆解、主要账户变动、近月趋势、绩效参考、预算执行与异常信号。"""
    from .script_bridge import run_script_json_async
    args = ["--json"] + (["--month", month] if month else [])
    return await run_script_json_async("monthly_report.py", args, timeout=900)


@mcp.tool()
async def yzyx_goals_forecast() -> str:
    """【只读】心理账户达成预测：目标金额、按目标日达标所需月供、按本月变动外推的预计达成日。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("goals_forecast.py", ["--json"], timeout=300)


@mcp.tool()
async def yzyx_audit(days: int = 45) -> str:
    """【只读】全量对账：关联盘点格重放余额交叉核对、缴存类账户分段差额、全部账户重放一览与久未更新清单。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("abook_audit.py", ["--json", "--days", str(days)],
                                       timeout=900)


@mcp.tool()
async def yzyx_watch(stale_days: int = 60) -> str:
    """【只读】异常巡检（只读模式，不写状态、不种基线）：现算 mismatch/diff/stale 三类信号，并与已有基线比对标出新信号。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("abook_watch.py",
                                       ["--json", "--read-only", "--stale-days", str(stale_days)],
                                       timeout=900)


@mcp.tool()
async def yzyx_attribution(date_from: str, date_to: str) -> str:
    """【只读】资产归因：把 (date_from, date_to] 区间内每个投资账户的余额变化拆成净流入 + 快照调整 + 期初项。date 格式 YYYY-MM-DD。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("abook_attribution.py",
                                       ["--json", "--from", date_from, "--to", date_to],
                                       timeout=900)


@mcp.tool()
async def yzyx_trend(months: int = 12) -> str:
    """【只读】月度净值趋势：近 months 个月的月末总余额、当月净流入、当月快照调整与累计净流入。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("abook_trend.py", ["--json", "--months", str(months)],
                                       timeout=900)


@mcp.tool()
async def yzyx_goals() -> str:
    """【只读】心理账户：每个目标的当前金额、本月变动、目标时间与完成进度。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("goals_report.py", ["--json"], timeout=300)


@mcp.tool()
async def yzyx_insurances() -> str:
    """【只读】保单管理：保单份数、年保费合计与保单清单（无保单时返回空状态）。"""
    from .script_bridge import run_script_json_async
    return await run_script_json_async("insurances.py", ["--json"], timeout=300)


@mcp.resource("yzyx://overview", name="财务总览",
              description="家庭财务总览快照（与 yzyx_overview 工具同内容）")
async def resource_overview() -> str:
    return await _run_async(lambda c: parsers.parse_overview(c.get_html("/dashboard")))


@mcp.resource("yzyx://inventory", name="资产盘点",
              description="资产盘点全部五类小计与账户清单（与 yzyx_inventory 同内容）")
async def resource_inventory() -> str:
    return await _run_async(lambda c: fetch_inventory(c))


@mcp.resource("yzyx://groups", name="投资记账分组",
              description="投资记账分组汇总（与 yzyx_groups 工具同内容）")
async def resource_groups() -> str:
    return await _run_async(lambda c: parsers.parse_abooks(c.get_html("/abooks")))


@mcp.resource("yzyx://cell/{cid}", name="盘点账户",
              description="单个盘点账户（cid）的当前金额与最近记录")
async def resource_cell(cid: str) -> str:
    return await _run_async(lambda c: parsers.parse_cell(c.get_html(f"/balance/inventory?cid={cid}")))


def main_entry():
    mcp.run()


if __name__ == "__main__":
    main_entry()
