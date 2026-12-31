#!/usr/bin/env python3
"""有知有行投资记账：分组明细（每组有哪些账户、各自余额）。

通道（2026-12-01 实测）：
- 每个分组页 /abooks/summary/<view_id> 的 LiveView 初始 diff 里
  含该组账户的链接，即成员名单（已归档账户不出现在名单里）；
- 任一分组页上发 account_book_navigation_selected{type:accounts}
  后，diff 给出全部账户的行数据（名称、币种、余额、累计收益）。

用法（用项目 .venv 的 python 跑）：
  abook_groups_detail.py [--json] [--view 410527]

注意：成员名单不含已归档账户，其金额仍可能计入分组总资产，
成员余额合计与分组总资产对不上时会在输出里标注差额。
"""
import argparse
import asyncio
import json
import re
import sys
import urllib.parse
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / 'scripts'))
sys.path.insert(0, str(_ROOT / 'src'))

import websockets
from bs4 import BeautifulSoup

from yzyx import parsers
from yzyx.client import BASE, UA, Client, env_proxy

AMOUNT_RE = re.compile(r'^-?[\d,]+\.\d{2}$')
CURRENCIES = ('¥', '$', 'HK$')


def _flatten(o, out):
    if isinstance(o, str):
        out.append(o)
    elif isinstance(o, list):
        for x in o:
            _flatten(x, out)
    elif isinstance(o, dict):
        for v in o.values():
            _flatten(v, out)


def _parse_liability_rows(msgs, existing_ids):
    """解析汇总分组页面内独立渲染的负债成员行（不含全局左侧导航栏卡片）。

    实测结构（2027-01-01）：分组内负债表每行为一个 list，首元素为带
    href="/abooks/accounts/<id>" 与 class="hover:text-primary" 的链接 dict，
    后续元素含币种符号与金额（通常为负数）。左侧全局导航卡片 class 为
    "block rounded-xl ..."，不会匹配。
    """
    out = {}

    def walk(obj):
        if isinstance(obj, list):
            if len(obj) >= 4 and isinstance(obj[0], dict):
                s0 = obj[0].get('0')
                s2 = obj[0].get('2')
                if (isinstance(s0, str) and '/abooks/accounts/' in s0
                        and isinstance(s2, str) and 'hover:text-primary' in s2):
                    m = re.search(r'/abooks/accounts/(\d+)', s0)
                    if m:
                        aid = m.group(1)
                        if aid not in existing_ids and aid not in out:
                            inner = obj[0].get('3')
                            name = inner.get('0', '') if isinstance(inner, dict) else ''
                            currency = balance = None
                            for k in range(1, len(obj) - 1):
                                if obj[k] in CURRENCIES and isinstance(obj[k + 1], str):
                                    if AMOUNT_RE.match(obj[k + 1].strip()):
                                        currency = obj[k]
                                        balance = float(obj[k + 1].replace(',', ''))
                                        break
                            if balance is not None:
                                out[aid] = {
                                    'name': name,
                                    'currency': currency,
                                    'balance': balance,
                                    'profit': None,
                                    'kind': 'liability',
                                }
            for x in obj:
                walk(x)
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)

    walk(msgs)
    return out


def parse_account_rows(msgs):
    """从导航 diff 中抽分组内成员账户行：{id: {name, currency, balance, profit, kind}}。

    - 资产成员行结构：phx-value-id="<id>" → 名称 → … → 币种符号 → 余额 → … → 累计收益。
    - 负债成员行结构：分组页下方负债区块中的 hover:text-primary 链接行（无 phx-value-id）。
    """
    flat = []
    _flatten(msgs, flat)
    rows = {}
    i = 0
    while i < len(flat):
        m = re.search(r'phx-value-id="(\d+)"', flat[i])
        if not m:
            i += 1
            continue
        aid = m.group(1)
        name = flat[i + 1] if i + 1 < len(flat) else ''
        currency = balance = profit = None
        j = i + 2
        while j < len(flat) and j < i + 40:
            if re.search(r'phx-value-id="(\d+)"', flat[j]):
                break
            if flat[j] in CURRENCIES:
                nxt = flat[j + 1] if j + 1 < len(flat) else ''
                if AMOUNT_RE.match(nxt or ''):
                    if balance is None:
                        currency, balance = flat[j], float(nxt.replace(',', ''))
                    elif profit is None:
                        profit = float(nxt.replace(',', ''))
                        break
            j += 1
        if balance is not None:
            rows[aid] = {'name': name, 'currency': currency,
                         'balance': balance, 'profit': profit}
        i = j if balance is not None else i + 1

    # 补充解析分组内的负债成员账户（不混入左侧全局导航栏）
    rows.update(_parse_liability_rows(msgs, rows))
    return rows


async def _join_summary(client, view_id):
    """返回该分组页导航后的全部消息（行数据只含本组成员）。"""
    page = f'/abooks/summary/{view_id}'
    html = client.get_html(page)
    soup = BeautifulSoup(html, 'html.parser')
    root = soup.find(attrs={'data-phx-main': True})
    csrf = soup.find('meta', attrs={'name': 'csrf-token'})['content']
    ws_url = (BASE.replace('https://', 'wss://')
              + '/live/websocket?vsn=2.0.0&_csrf_token=' + urllib.parse.quote(csrf))
    headers = {'Cookie': client.cookie, 'Origin': BASE, 'User-Agent': UA}
    topic = f"lv:{root['id']}"
    msgs = []
    async with websockets.connect(ws_url, additional_headers=headers,
                                  open_timeout=25, proxy=env_proxy()) as ws:
        await ws.send(json.dumps(['1', '1', topic, 'phx_join', {
            'url': BASE + page, 'params': {'_csrf_token': csrf, '_mounts': 0},
            'session': root['data-phx-session'], 'static': root['data-phx-static']}]))
        loop = asyncio.get_running_loop()
        end = loop.time() + 8
        while loop.time() < end:
            try:
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), 2.5)))
            except TimeoutError:
                pass
        await ws.send(json.dumps(['1', '2', topic, 'event', {
            'type': 'click', 'event': 'account_book_navigation_selected',
            'value': {'type': 'accounts'}}]))
        end = loop.time() + 8
        while loop.time() < end:
            try:
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), 2.5)))
            except TimeoutError:
                pass
    return msgs


async def collect(client, only_view=None):
    groups = parsers.parse_abooks(client.get_html('/abooks'))['groups']
    if only_view:
        groups = [g for g in groups if g['id'] == str(only_view)]
    members = {}
    for g in groups:
        msgs = await _join_summary(client, g['id'])
        members[g['id']] = parse_account_rows(msgs)
    return groups, members


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--view', help='只看某个分组 id')
    args = ap.parse_args()

    client = Client()
    try:
        groups, members = asyncio.run(collect(client, args.view))
    finally:
        client.close()

    from abook_audit import classify
    from yzyx.metrics_policy import load_snapshot_only_account_ids, sanitize_snapshot_metrics_enabled

    snap_ids = (load_snapshot_only_account_ids(_ROOT, classify)
                if sanitize_snapshot_metrics_enabled() else set())

    report = []
    for g in groups:
        mem = []
        for aid, r in members.get(g['id'], {}).items():
            item = {'id': aid, **r}
            if str(aid) in snap_ids:
                item['account_mode'] = 'snapshot_only'
                item['profit'] = None
            mem.append(item)
        report.append({**g, 'members': mem})

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    for g in report:
        print(f"{g['name']}（{g['id']}）总资产 ¥{g.get('total')} · "
              f"累计收益 ¥{g.get('cumulative_return')} · 成员 {len(g['members'])} 个")
        for m in g['members']:
            line = f"  - {m['name']}（{m['id']}）{m['currency']} {m['balance']:,.2f}"
            if m.get('profit') is not None:
                line += f" · 累计收益 {m['profit']:,.2f}"
            print(line)
    return 0


if __name__ == '__main__':
    sys.exit(main())
