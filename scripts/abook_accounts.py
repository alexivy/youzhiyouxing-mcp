#!/usr/bin/env python3
"""有知有行投资记账：全部账户列表（含未加入任何汇总分组的账户）。

通道：GET /abooks -> LiveView phx_join -> click account_book_navigation_selected{type:accounts}，
解析全部 /abooks/accounts/<id> 卡片（名称、更新时间、币种、当前金额、累计收益、年化）。
只读操作，不写任何站点数据。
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

from yzyx.client import BASE, UA, Client, env_proxy


def _parse_num(val):
    if not isinstance(val, str):
        return None
    s = val.strip().replace(',', '')
    try:
        return float(s)
    except ValueError:
        return None


def parse_all_account_cards(msgs):
    found = {}

    def walk(obj):
        if isinstance(obj, dict):
            s0 = obj.get('0')
            if isinstance(s0, str) and '/abooks/accounts/' in s0:
                m = re.search(r'/abooks/accounts/(\d+)', s0)
                if m and isinstance(obj.get('3'), dict):
                    aid = m.group(1)
                    card = obj['3']
                    upd = card.get('1')
                    if isinstance(upd, dict):
                        upd = upd.get('0')
                    bal_raw = card.get('3')
                    prof_raw = card.get('6')
                    ann_raw = card.get('8')
                    found[aid] = {
                        'id': aid,
                        'name': card.get('0'),
                        'updated': upd,
                        'currency': card.get('2'),
                        'balance': _parse_num(bal_raw),
                        'balance_text': bal_raw,
                        'cumulative_return': _parse_num(prof_raw),
                        'cumulative_return_text': prof_raw,
                        'annualized': ann_raw,
                    }
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    walk(msgs)
    return [found[k] for k in sorted(found, key=lambda x: int(x))]


async def fetch_all_accounts(client):
    html = client.get_html('/abooks')
    soup = BeautifulSoup(html, 'html.parser')
    root = soup.find(attrs={'data-phx-main': True})
    if root is None:
        raise RuntimeError('页面找不到 LiveView 根节点')
    csrf = soup.find('meta', attrs={'name': 'csrf-token'})['content']
    ws_url = (BASE.replace('https://', 'wss://')
              + '/live/websocket?vsn=2.0.0&_csrf_token=' + urllib.parse.quote(csrf))
    headers = {'Cookie': client.cookie, 'Origin': BASE, 'User-Agent': UA}
    topic = f"lv:{root['id']}"
    msgs = []
    async with websockets.connect(ws_url, additional_headers=headers,
                                  open_timeout=25, proxy=env_proxy()) as ws:
        await ws.send(json.dumps(['1', '1', topic, 'phx_join', {
            'url': BASE + '/abooks',
            'params': {'_csrf_token': csrf, '_mounts': 0},
            'session': root['data-phx-session'],
            'static': root['data-phx-static'],
        }]))
        loop = asyncio.get_running_loop()
        end = loop.time() + 3
        while loop.time() < end:
            try:
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), 0.8)))
            except TimeoutError:
                break
        await ws.send(json.dumps(['1', '2', topic, 'event', {
            'type': 'click',
            'event': 'account_book_navigation_selected',
            'value': {'type': 'accounts'},
        }]))
        end = loop.time() + 4
        while loop.time() < end:
            try:
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), 1.0)))
            except TimeoutError:
                break
    return parse_all_account_cards(msgs)


def sync_account_map(accounts):
    """仅补充更新本地 data/account_map.json 中的账户 id/name/currency（保留已有字段）。"""
    map_path = _ROOT / 'data' / 'account_map.json'
    map_path.parent.mkdir(parents=True, exist_ok=True)
    if map_path.exists():
        try:
            m = json.loads(map_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            m = {}
    else:
        m = {}
    accts = m.setdefault('accounts', {})
    m.setdefault('aliases', {})
    for a in accounts:
        aid = str(a['id'])
        cur = accts.get(aid) or {}
        if a.get('name'):
            cur['name'] = a['name']
        if a.get('currency'):
            cur['currency'] = a['currency']
        accts[aid] = cur
    map_path.write_text(json.dumps(m, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def apply_snapshot_metrics_policy(accounts, snapshot_only_ids):
    """当 YZYX_SANITIZE_SNAPSHOT_METRICS 开启时，清空纯快照账户的网页端误导性累计收益与年化。"""
    from yzyx.metrics_policy import sanitize_snapshot_metrics_enabled

    if not sanitize_snapshot_metrics_enabled() or not snapshot_only_ids:
        return accounts
    out = []
    for a in accounts:
        item = dict(a)
        if str(item.get('id')) in snapshot_only_ids:
            item['account_mode'] = 'snapshot_only'
            item['cumulative_return'] = None
            item['cumulative_return_text'] = None
            item['annualized'] = None
        out.append(item)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--sync-map', action='store_true', help='将名称/币种同步到本地 data/account_map.json')
    args = ap.parse_args()

    with Client() as c:
        accounts = asyncio.run(fetch_all_accounts(c))

    if args.sync_map:
        sync_account_map(accounts)

    from abook_audit import classify
    from yzyx.metrics_policy import load_snapshot_only_account_ids, sanitize_snapshot_metrics_enabled

    if sanitize_snapshot_metrics_enabled():
        snap_ids = load_snapshot_only_account_ids(_ROOT, classify)
        accounts = apply_snapshot_metrics_policy(accounts, snap_ids)

    if args.json:
        print(json.dumps({'count': len(accounts), 'accounts': accounts}, ensure_ascii=False, indent=1))
        return 0
    print(f'共 {len(accounts)} 个投资记账账户:')
    for a in accounts:
        print(f"- [{a['id']}] {a['name']}  {a['currency']} {a['balance_text']}  累计收益 {a['cumulative_return_text']}  年化 {a['annualized']}  ({a['updated']})")
    return 0


if __name__ == '__main__':
    sys.exit(main())
