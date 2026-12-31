"""官方接口与本地分析的语义净化策略（针对纯快照余额盘点账户）。

环境变量开关：
  YZYX_SANITIZE_SNAPSHOT_METRICS（默认开启 "1"，设为 0/false/no/off 关闭）

当一个投资记账账户的全部历史记录均为余额快照（0 条投入/转出流水）时，
它实质上是余额/负债盘点快照账户而非投资收益率账户。开启本开关后：
- abook_accounts / abook_groups_detail：清空网页版透传的误导性累计收益与年化；
- abook_performance：关闭 profit、snapshot_adjust、XIRR 与 TWR 收益率计算（置 None）；
- abook_account：标注 account_mode="snapshot_only"，将 snapshot_adjust_net 置 None。
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def sanitize_snapshot_metrics_enabled() -> bool:
    raw = os.environ.get("YZYX_SANITIZE_SNAPSHOT_METRICS", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def is_snapshot_only_records(records, classify_fn) -> bool:
    """无投入/转出流水且至少有 1 条快照记录时返回 True。"""
    if not isinstance(records, list) or not records:
        return False
    flows = 0
    snapshots = 0
    for row in records:
        if not row:
            continue
        kind, _ = classify_fn(tuple(row))
        if kind == "flow":
            flows += 1
        elif kind == "snapshot":
            snapshots += 1
    return flows == 0 and snapshots > 0


def load_snapshot_only_account_ids(root: Path, classify_fn) -> set[str]:
    """从本地最新全量备份识别全部纯快照账户 ID（无备份时返回空集合）。"""
    bdir = root / "backups"
    if not bdir.exists():
        return set()
    files = sorted(bdir.glob("yzyx-backup-*.json"), reverse=True)
    for bf in files[:3]:
        try:
            data = json.loads(bf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        out: set[str] = set()
        for aid, entry in (data.get("accounts") or {}).items():
            if isinstance(entry, dict) and is_snapshot_only_records(entry.get("records"), classify_fn):
                out.add(str(aid))
        return out
    return set()
