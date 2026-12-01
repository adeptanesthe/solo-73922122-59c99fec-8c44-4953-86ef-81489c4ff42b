# -*- coding: utf-8 -*-
"""SQLite 账本：旧件/升级版、流转事件、试算订单。

所有写操作都在单个事务内完成；确认兑换时“销毁清单旧件 + 铸造升级版 +
订单入账”同事务提交，任何一步抛错都会回滚，账面保持原样。
"""

import json
import os
import sqlite3

from .recipe import SEED_HOLDINGS, UPGRADED_KIND

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    token_id   INTEGER PRIMARY KEY AUTOINCREMENT,  -- 唯一编号（旧件与升级版共用编号空间）
    kind       TEXT NOT NULL,                      -- 'OLD' 旧件 / 'UPGRADED' 升级版
    series     TEXT NOT NULL,                      -- 系列（升级版为 UPGRADED）
    retain_score INTEGER,                          -- 保留分，仅旧件有意义
    owner      TEXT NOT NULL,                      -- 当前持有人地址
    burned     INTEGER NOT NULL DEFAULT 0,         -- 1 = 已销毁
    revoked    INTEGER NOT NULL DEFAULT 0,         -- 1 = 升级件已被撤回（拒绝再转让）
    version    INTEGER NOT NULL DEFAULT 0,         -- 每次转让/退回自增；试算快照后不一致即视为转出过
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,                      -- MINT_SEED/TRANSFER/BURN/MINT_UPGRADED/RETURN_OLD/RECALL
    token_id   INTEGER,
    detail     TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,                 -- 试算时生成的订单号
    address      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING / DONE / FAILED
    total_score  INTEGER NOT NULL,                 -- 试算得到的总保留分
    chosen_ids   TEXT NOT NULL,                    -- JSON: 销毁清单编号
    snapshot     TEXT NOT NULL,                    -- JSON: 试算取样时的清单明细与版本
    new_token_id INTEGER,                          -- 确认后铸造的升级版编号
    result       TEXT,                             -- JSON: 确认入账后的完整结果（幂等重放用）
    error        TEXT,
    revoked_at   TEXT,                             -- 撤回入账时间；NULL = 未撤回（仅 DONE 单可被撤回）
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    done_at      TEXT
);

-- 流水页首次打开时建立的只读快照：翻页始终沿用该时刻的记录范围与有效状态。
-- 每次“重新打开”只新插一行，写入量与转手次数无关；页面浏览本身不再产生写入。
CREATE TABLE IF NOT EXISTS flow_snapshots (
    snapshot_id   TEXT PRIMARY KEY,
    last_event_id INTEGER NOT NULL,                -- 快照时刻 events 表最大 id
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_db_path():
    # 默认相对路径，便于本地直接运行；容器内通过 NFT_DB_PATH=/data/... 覆盖
    return os.environ.get("NFT_DB_PATH", "data/nft_ledger.db")


def get_conn(db_path=None):
    """打开一个连接。WAL 模式下读写并发不会互相阻塞太久；写事务串行提交。"""
    path = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path=None):
    """建表并写入固定的初始旧件（仅在账本为空时播种，保证可重复启动）。"""
    conn = get_conn(db_path)
    try:
        conn.executescript(SCHEMA)
        # 兼容旧账本：补齐后加的列，已有 SQLite 账本可继续使用、无需重建
        token_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(tokens)").fetchall()
        }
        if "version" not in token_cols:
            conn.execute("ALTER TABLE tokens ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
        if "revoked" not in token_cols:
            conn.execute(
                "ALTER TABLE tokens ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0"
            )
        order_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "revoked_at" not in order_cols:
            conn.execute("ALTER TABLE orders ADD COLUMN revoked_at TEXT")
        count = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
        if count == 0:
            with conn:
                for address, holdings in SEED_HOLDINGS.items():
                    for token_id, series, score in holdings:
                        conn.execute(
                            "INSERT INTO tokens(token_id, kind, series, retain_score, owner)"
                            " VALUES (?, 'OLD', ?, ?, ?)",
                            (token_id, series, score, address),
                        )
                        conn.execute(
                            "INSERT INTO events(event_type, token_id, detail)"
                            " VALUES ('MINT_SEED', ?, ?)",
                            (token_id, json.dumps({"owner": address}, ensure_ascii=False)),
                        )
    finally:
        conn.close()


def list_holdings(conn, address):
    """某地址当前持有的未销毁旧件，按编号升序。"""
    rows = conn.execute(
        "SELECT token_id, kind, series, retain_score, owner, burned, revoked, version"
        " FROM tokens WHERE owner = ? AND burned = 0 AND kind = 'OLD'"
        " ORDER BY token_id",
        (address,),
    ).fetchall()
    return [dict(row) for row in rows]


def list_all_tokens(conn):
    rows = conn.execute(
        "SELECT token_id, kind, series, retain_score, owner, burned, revoked, version"
        " FROM tokens ORDER BY token_id"
    ).fetchall()
    return [dict(row) for row in rows]


FLOW_PAGE_SIZE = 20


def create_flow_snapshot(conn, snapshot_id):
    """流水页首次打开：冻结此刻 events 表的最大 id。仅一行写入，与转手次数无关。"""
    last_id = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM events"
    ).fetchone()["m"]
    conn.execute(
        "INSERT INTO flow_snapshots(snapshot_id, last_event_id) VALUES (?, ?)",
        (snapshot_id, last_id),
    )
    return last_id


def list_flow_page(conn, last_event_id, after_id=0, limit=FLOW_PAGE_SIZE):
    """按快照时刻（last_event_id）取一页流水，并只依据该时刻之前的事实计算有效状态。

    有效状态的判断不使用任何快照之后才发生的撤回/退回，因此同一快照翻页时
    看到的记录与有效性始终稳定，不受中途转让/撤回影响。
    """
    rows = conn.execute(
        """
        SELECT e.id, e.event_type, e.token_id, e.detail, e.created_at,
               t.kind AS token_kind, t.revoked AS token_revoked
          FROM events e
          LEFT JOIN tokens t ON t.token_id = e.token_id
         WHERE e.id > ? AND e.id <= ?
         ORDER BY e.id ASC
         LIMIT ?
        """,
        (after_id, last_event_id, limit + 1),
    ).fetchall()
    has_more = len(rows) > limit
    page = [dict(r) for r in rows[:limit]]
    for item in page:
        item["valid"], item["validity_note"] = _event_validity(conn, item, last_event_id)
    next_after = page[-1]["id"] if page else after_id
    return page, has_more, next_after


def _event_validity(conn, item, last_event_id):
    """计算某条流水在快照时刻的有效状态与说明。"""
    etype = item["event_type"]
    tid = item["token_id"]

    if etype == "TRANSFER":
        # 升级件的转让：撤回（RECALL，同 token）一旦在快照时刻之前发生即全部失效；
        # 撤回前已入账的每一笔 TRANSFER 记录都原样保留，只是标记为失效。
        if item["token_kind"] == "UPGRADED":
            recalled = conn.execute(
                "SELECT 1 FROM events"
                " WHERE event_type = 'RECALL' AND token_id = ? AND id <= ? LIMIT 1",
                (tid, last_event_id),
            ).fetchone()
            if recalled:
                return False, "升级件已撤回，该笔转让失效"
            return True, "有效"
        # 旧件转让：若该旧件在快照时刻前已退回（RETURN_OLD），撤回前的转让失效
        returned = conn.execute(
            "SELECT 1 FROM events"
            " WHERE event_type = 'RETURN_OLD' AND token_id = ? AND id <= ? LIMIT 1",
            (tid, last_event_id),
        ).fetchone()
        if returned:
            return False, "旧件已按原编号退回，撤回前的转让失效"
        return True, "有效"

    if etype == "BURN":
        # 销毁被撤回抵消：快照时刻前出现同旧件的 RETURN_OLD 即不再有效
        returned = conn.execute(
            "SELECT 1 FROM events"
            " WHERE event_type = 'RETURN_OLD' AND token_id = ? AND id <= ? LIMIT 1",
            (tid, last_event_id),
        ).fetchone()
        if returned:
            return False, "撤回已退回该旧件，原销毁作废"
        return True, "有效"

    if etype == "MINT_UPGRADED":
        recalled = conn.execute(
            "SELECT 1 FROM events"
            " WHERE event_type = 'RECALL' AND token_id = ? AND id <= ? LIMIT 1",
            (tid, last_event_id),
        ).fetchone()
        if recalled:
            return False, "原铸造交易因链重组撤下，升级件已撤回"
        return True, "有效"

    if etype == "RETURN_OLD":
        return True, "撤回入账：旧件按原编号退回原地址"
    if etype == "RECALL":
        return True, "撤回入账：升级件撤下，撤回前转让全部失效"
    # MINT_SEED 等
    return True, "有效"
