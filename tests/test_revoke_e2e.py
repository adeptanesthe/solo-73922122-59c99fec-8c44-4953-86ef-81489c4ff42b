# -*- coding: utf-8 -*-
"""撤回（链重组冲账）与流水快照的端到端自测。

用 Flask 测试客户端 + 临时 SQLite 账本跑“转让与撤回交错”的完整链路：
 1. 正常试算 -> 确认，铸出升级件
 2. 升级件多次转手（含转给外部地址再转回），逐笔留痕
 3. 撤回前再开一个待确认单（选中即将被退回的旧件）
 4. 撤回：旧件按原编号退回原地址、升级件撤下；校验账面与写入量
 5. 升级件撤回前的转让全部失效、撤回后拒绝再转让；重送撤回幂等
 6. 撤回前选中旧件的待确认单仍不可办（STALE）；重新试算可得到新单
 7. 流水快照：首次打开冻结，翻页稳定（中途转让/撤回不影响），重开看最新
 8. 撤回失败原子性：触发器让撤下升级件失败 -> 整体回滚、账面照旧，修复后可成功
 9. 重启语义：重新 create_app 连同一账本，重送撤回/原确认仍是已撤回与原升级编号
10. 写入量不随转手次数增长：对比“转 0 次”与“转多次”两笔撤回的事件写入条数
"""

import os
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="nft-revoke-")
DB_PATH = os.path.join(_tmp, "revoke.db")
os.environ["NFT_DB_PATH"] = DB_PATH
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import get_conn  # noqa: E402

app = create_app(DB_PATH)
client = app.test_client()


def call(method, path, body=None):
    resp = client.open(path, method=method, json=body)
    return resp.status_code, resp.get_json()


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  OK:", msg)


def events_of(db, etype, token_id=None):
    rows = db.execute(
        "SELECT id FROM events WHERE event_type = ?"
        + (" AND token_id = ?" if token_id is not None else "")
        + " ORDER BY id",
        (etype, token_id) if token_id is not None else (etype,),
    ).fetchall()
    return [r["id"] for r in rows]


# ---------- 1. 正常试算确认（确认前先开两个选中相同旧件的待确认单）----------
print("[1] 试算并确认兑换，铸出升级件")
code, trial = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
check(code == 200 and trial["status"] == "PENDING", "地址 A 试算出待办单 #1")
order_id = trial["order_id"]
burned = [c["token_id"] for c in trial["burn_candidates"]]
check(burned == [1, 3, 4, 6], "销毁清单 [1,3,4,6]")
# 关键构造：确认之前再开一单，两单快照都选中同一批旧件（同版本号）。
# 之后第一单确认->撤回，旧件退回时版本号自增，第二单的快照即过期、仍不可办。
code, trial_dup = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
check(code == 200 and trial_dup["status"] == "PENDING",
      "确认前开出第二个选中相同旧件的待确认单")
pending_id = trial_dup["order_id"]
check([c["token_id"] for c in trial_dup["burn_candidates"]] == burned,
      "第二个待确认单同样选中 [1,3,4,6]（撤回后它应仍不可办）")
code, done = call("POST", "/api/confirm", {"order_id": order_id})
check(code == 200 and done["status"] == "DONE", "确认入账成功")
up_id = done["new_token_id"]
check(isinstance(up_id, int), "升级件编号 %s" % up_id)


# ---------- 2. 升级件多次转手 ----------
print("[2] 升级件转手多次（含外部地址），逐笔留痕")
code, t1 = call("POST", "/api/transfer",
                {"token_id": up_id, "to_address": "EXTERNAL-1"})
check(code == 200 and t1["token"]["owner"] == "EXTERNAL-1", "升级件转给 EXTERNAL-1")
code, t2 = call("POST", "/api/transfer",
                {"token_id": up_id, "to_address": "SYNTH-ADDR-B"})
check(code == 200 and t2["token"]["owner"] == "SYNTH-ADDR-B", "升级件再转给 B")
code, t3 = call("POST", "/api/transfer",
                {"token_id": up_id, "to_address": "EXTERNAL-1"})
check(code == 200 and t3["token"]["version"] == 3, "第三次转手，版本号 3")
db = get_conn(DB_PATH)
transfer_ids_before = events_of(db, "TRANSFER", up_id)
db.close()
check(len(transfer_ids_before) == 3, "升级件已有 3 笔 TRANSFER 流水（逐笔保留）")


# ---------- 3. 撤回前另开一个不相关待确认单（对照：退回后它也应 STALE）----------
print("[3] 撤回前再构造一个选中剩余旧件的待确认单")
# A 剩余旧件：2(EARTH,30) 5(FIRE,40) 7(WATER,35) 9(WIND) 10(EARTH,60)；
# 补一枚 FIRE(17) 让配方可凑齐，新单选中 2/5/7/10/17 等剩余旧件。
db = get_conn(DB_PATH)
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'FIRE', 9, 'SYNTH-ADDR-A')")
db.commit()
db.close()
code, trial2 = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
check(code == 200 and trial2["status"] == "PENDING", "凑出第三个待确认单（剩余材料）")
pending_other_id = trial2["order_id"]
pending_chosen = [c["token_id"] for c in trial2["burn_candidates"]]
check(2 in pending_chosen, "对照单选中了未被第一单销毁的旧件 2")


# ---------- 4. 撤回入账 ----------
print("[4] 撤回已办单：旧件退回原地址、升级件撤下")
db = get_conn(DB_PATH)
count_before = db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
db.close()
code, rev = call("POST", "/api/revoke", {"order_id": order_id})
check(code == 200 and rev["status"] == "REVOKED" and rev["replayed"] is False,
      "撤回接口返回 REVOKED（首次真实入账）")
check(rev["returned_token_ids"] == [1, 3, 4, 6], "退回清单与原销毁清单一致")
check(rev["revoked_token_id"] == up_id, "撤下的就是原升级件 #%s" % up_id)

db = get_conn(DB_PATH)
for tid in (1, 3, 4, 6):
    row = db.execute("SELECT * FROM tokens WHERE token_id=?", (tid,)).fetchone()
    check(row["burned"] == 0 and row["owner"] == "SYNTH-ADDR-A"
          and row["kind"] == "OLD",
          "旧件 %s 按原编号退回 A、未销毁、编号不变" % tid)
upg = db.execute("SELECT * FROM tokens WHERE token_id=?", (up_id,)).fetchone()
check(upg["revoked"] == 1 and upg["burned"] == 0
      and upg["owner"] == "EXTERNAL-1",
      "升级件标记 revoked=1，持有人保留最后转手去向（EXTERNAL-1），不销毁")
ord_row = db.execute("SELECT status, revoked_at FROM orders WHERE order_id=?",
                     (order_id,)).fetchone()
check(ord_row["status"] == "DONE" and ord_row["revoked_at"] is not None,
      "订单保留 DONE 并记录撤回时间")
# 写入量：4 条 RETURN_OLD + 1 条 RECALL，与升级件转手 3 次无关
returns = events_of(db, "RETURN_OLD")
recalls = events_of(db, "RECALL")
check(len(returns) == 4 and len(recalls) == 1,
      "撤回固定写入 4 条 RETURN_OLD + 1 条 RECALL（共 5 条，不随转手次数增长）")
count_after = db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
check(count_after - count_before == 5, "本次撤回事件表净增恰好 5 行")
# 原 3 笔转让一条没少
check(events_of(db, "TRANSFER", up_id) == transfer_ids_before,
      "升级件撤回前的 3 笔转手流水逐笔保留、未被改写或删除")
db.close()


# ---------- 5. 撤回后：升级件禁转、重送撤回幂等 ----------
print("[5] 撤回后升级件拒绝再转让；重送撤回幂等")
code, blocked = call("POST", "/api/transfer",
                     {"token_id": up_id, "to_address": "SYNTH-ADDR-A"})
check(code == 409 and blocked["error"] == "TOKEN_REVOKED",
      "撤回后的升级件转让被拒 TOKEN_REVOKED")
db = get_conn(DB_PATH)
check(db.execute("SELECT COUNT(*) c FROM events WHERE event_type='TRANSFER'")
      .fetchone()["c"] == 3, "被拒转让没有新增流水")
db.close()
code, rev2 = call("POST", "/api/revoke", {"order_id": order_id})
check(code == 200 and rev2["status"] == "REVOKED" and rev2["replayed"] is True,
      "重送撤回返回 REVOKED + replayed=true")
check(rev2["revoked_token_id"] == up_id and rev2["returned_token_ids"] == [1, 3, 4, 6],
      "重送仍回原升级编号与原退回清单")
db = get_conn(DB_PATH)
check(events_of(db, "RECALL") == recalls, "重送撤回没有新增任何写入")
db.close()


# ---------- 6. 撤回前的待确认单仍不可办；重算可得新单 ----------
print("[6] 撤回前已存在的待确认单确认均被拒（STALE）")
# 6a. 确认前就开好、选中被退回旧件 [1,3,4,6] 的单子：版本号因退回自增 -> STALE
code, stale = call("POST", "/api/confirm", {"order_id": pending_id})
check(code == 409 and stale["error"] == "STALE"
      and stale["stale_token_ids"] == [1, 3, 4, 6],
      "选中退回旧件的待确认单 STALE，作废清单正是退回的 [1,3,4,6]")
db = get_conn(DB_PATH)
check(db.execute("SELECT status FROM orders WHERE order_id=?",
                 (pending_id,)).fetchone()["status"] == "FAILED",
      "该待确认单落账 FAILED，退回旧件未被二次销毁")
db.close()
# 6b. 撤回前用“其他旧件”开的单子不受撤回影响，仍可正常入账（规则只锁定被退回的旧件）
code, ok_other = call("POST", "/api/confirm", {"order_id": pending_other_id})
check(code == 200 and ok_other["status"] == "DONE",
      "未选中退回旧件的待确认单不受撤回影响，照常确认入账")
up_other = ok_other["new_token_id"]
# 它销毁的是 2/5/7/10/17 中的 4 枚，与退回的 1/3/4/6 互不重叠
check(not (set(ok_other["burned_token_ids"]) & {1, 3, 4, 6}),
      "该单销毁清单与撤回退回清单互不重叠: %s" % ok_other["burned_token_ids"])
code, trial3 = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
check(code == 200 and trial3["status"] == "PENDING",
      "退回的旧件重新可参与试算，能开出新单")
new_chosen = [c["token_id"] for c in trial3["burn_candidates"]]
check(set(new_chosen) <= {1, 2, 3, 4, 5, 6, 7, 10, 17},
      "新单材料来自退回旧件与剩余持仓（编号沿用原编号）: %s" % new_chosen)


# ---------- 7. 流水快照：冻结、翻页稳定、重开看最新 ----------
print("[7] 流水快照语义")
code, first = call("GET", "/api/flow")
check(code == 200 and len(first["events"]) == 20 and first["has_more"] is True,
      "首次打开返回第 1 页 20 条且有下一页（每页 20）")
snap_id = first["snapshot_id"]
frozen_last = first["last_event_id"]
first_ids = [e["id"] for e in first["events"]]
check(first_ids == list(range(1, 21)), "第 1 页为事件 #1..#20")

# 快照打开之后，再做一笔完整的“兑换 -> 升级件转手 -> 撤回”。
# 旧快照翻页时必须完全看不到这些新事件、有效性判断也停留在快照时刻。
db = get_conn(DB_PATH)
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'EARTH', 6, 'SYNTH-ADDR-B')")
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'FIRE', 6, 'SYNTH-ADDR-B')")
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'FIRE', 7, 'SYNTH-ADDR-B')")
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'WATER', 6, 'SYNTH-ADDR-B')")
db.commit()
db.close()
code, tr_b = call("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
check(code == 200 and tr_b["status"] == "PENDING", "快照后：B 补料开出可办单")
oid_b = tr_b["order_id"]
code, done_b = call("POST", "/api/confirm", {"order_id": oid_b})
check(code == 200, "快照后：B 的兑换确认入账（流水浏览不受影响）")
up_b = done_b["new_token_id"]
code, _ = call("POST", "/api/transfer",
               {"token_id": up_b, "to_address": "EXTERNAL-1"})
check(code == 200, "快照后：新升级件转手（浏览期间转让仍可入账）")
code, _ = call("POST", "/api/transfer",
               {"token_id": 9, "to_address": "EXTERNAL-1"})
check(code == 200, "快照后：无关旧件 9 转让也入账")
code, rev_b = call("POST", "/api/revoke", {"order_id": oid_b})
check(code == 200, "快照后：该兑换单被撤回（旧快照不应感知）")

# 用旧快照翻完所有页：范围仍冻结在 frozen_last
snap_events = {}
after = 0
while True:
    code, pg = call("GET", "/api/flow?snapshot_id=%s&after=%s" % (snap_id, after))
    check(code == 200 and pg["snapshot_id"] == snap_id, "翻页沿用同一快照 id")
    check(pg["last_event_id"] == frozen_last, "翻页过程快照终点始终不变")
    for e in pg["events"]:
        check(e["id"] <= frozen_last, "本页记录 id 均不超过快照终点")
        snap_events[e["id"]] = e
    if not pg["has_more"]:
        break
    after = pg["next_after"]
check(max(snap_events) == frozen_last and len(snap_events) == frozen_last,
      "旧快照恰好包含打开时刻的全部 %d 条事件，看不到快照后的转让/撤回" % frozen_last)
# 旧快照里第一次撤回（up_id）的 3 笔转让：撤回发生在快照之前，已标失效
old_bad = [e for e in snap_events.values()
           if e["event_type"] == "TRANSFER" and e["token_id"] == up_id]
check(len(old_bad) == 3 and all(not e["valid"] for e in old_bad),
      "快照时刻已撤回的 up_id：3 笔转让均标失效，失效说明保留")

# 重新打开：新快照按最新账面计算
code, reopen = call("GET", "/api/flow")
new_snap = reopen["snapshot_id"]
check(new_snap != snap_id and reopen["last_event_id"] > frozen_last,
      "重新打开生成新快照，终点推进到最新事件")
latest = {}
after = 0
while True:
    code, pg = call("GET", "/api/flow?snapshot_id=%s&after=%s" % (new_snap, after))
    for e in pg["events"]:
        latest[e["id"]] = e
    if not pg["has_more"]:
        break
    after = pg["next_after"]
# 快照后才撤回的 up_b：它的转让在新快照中应全部失效（旧快照里根本不存在该事件）
b_transfers = [e for e in latest.values()
               if e["event_type"] == "TRANSFER" and e["token_id"] == up_b]
check(len(b_transfers) == 1 and not b_transfers[0]["valid"],
      "最新账面：快照后撤回的升级件，其转手记录保留但标记失效")
b_mint = [e for e in latest.values()
          if e["event_type"] == "MINT_UPGRADED" and e["token_id"] == up_b]
check(len(b_mint) == 1 and not b_mint[0]["valid"],
      "最新账面：该升级件原铸造流水标记失效（链重组撤下）并附说明")
# 第一次撤回的 up_id：3 笔转让仍全部失效、记录仍在
up_transfers = [e for e in latest.values()
                if e["event_type"] == "TRANSFER" and e["token_id"] == up_id]
check(len(up_transfers) == 3 and all(not e["valid"] for e in up_transfers),
      "最新账面：up_id 的 3 笔历史转让全部失效、逐笔保留")
burn_invalid = [e for e in latest.values()
                if e["event_type"] == "BURN" and e["token_id"] in (1, 3, 4, 6)]
check(len(burn_invalid) == 4 and all(not e["valid"] for e in burn_invalid),
      "被退回旧件的 4 条原 BURN 流水标记失效")
returns_valid = [e for e in latest.values() if e["event_type"] == "RETURN_OLD"]
recalls_valid = [e for e in latest.values() if e["event_type"] == "RECALL"]
check(len(returns_valid) == 8 and all(e["valid"] for e in returns_valid)
      and len(recalls_valid) == 2 and all(e["valid"] for e in recalls_valid),
      "两笔撤回共 8 条 RETURN_OLD + 2 条 RECALL，均为有效流水")
# 旧件 9 的转让未被退回，在最新快照中仍有效
nine = [e for e in latest.values()
        if e["event_type"] == "TRANSFER" and e["token_id"] == 9]
check(len(nine) == 1 and nine[0]["valid"], "无关旧件 9 的转让保持有效")

# 未知快照
code, unknown = call("GET", "/api/flow?snapshot_id=does-not-exist")
check(code == 404 and unknown["error"] == "SNAPSHOT_NOT_FOUND",
      "未知快照 id 返回 404，提示重新打开")


# ---------- 8. 撤回失败原子性 ----------
print("[8] 原子性：人为让撤下升级件失败，整笔撤回回滚、账面照旧")
# 再准备一笔可撤回的 DONE 单：A 当前材料仍够（1,3,4,6 已退回）
code, tr_c = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
check(code == 200 and tr_c["status"] == "PENDING", "准备第三笔兑换单")
oid_c = tr_c["order_id"]
chosen_c = [c["token_id"] for c in tr_c["burn_candidates"]]
code, done_c = call("POST", "/api/confirm", {"order_id": oid_c})
check(code == 200, "第三笔兑换确认")
up_c = done_c["new_token_id"]

db = get_conn(DB_PATH)
db.execute("CREATE TRIGGER IF NOT EXISTS fail_revoke BEFORE UPDATE ON tokens "
           "WHEN NEW.revoked = 1 AND OLD.revoked = 0 "
           "BEGIN SELECT RAISE(ABORT, 'forced revoke failure'); END")
db.commit()
db.close()
code, fail_rev = call("POST", "/api/revoke", {"order_id": oid_c})
check(code == 500, "撤下升级件失败 -> 接口 500")
db = get_conn(DB_PATH)
db.execute("DROP TRIGGER IF EXISTS fail_revoke")
db.commit()
for tid in chosen_c:
    row = db.execute("SELECT burned, owner FROM tokens WHERE token_id=?",
                     (tid,)).fetchone()
    check(row["burned"] == 1, "回滚后旧件 %s 仍是销毁状态（退回未生效）" % tid)
check(db.execute("SELECT revoked FROM tokens WHERE token_id=?",
                 (up_c,)).fetchone()["revoked"] == 0,
      "回滚后升级件未被标记撤回")
check(db.execute("SELECT COUNT(*) c FROM events WHERE event_type IN ('RETURN_OLD','RECALL')")
      .fetchone()["c"] == 10,
      "回滚后没有留下半截撤回流水（仍只有前两笔撤回的 8+2 条）")
check(db.execute("SELECT revoked_at FROM orders WHERE order_id=?",
                 (oid_c,)).fetchone()["revoked_at"] is None,
      "失败撤回单保持未撤回状态，账面照旧，可重试")
db.close()
code, rev_c = call("POST", "/api/revoke", {"order_id": oid_c})
check(code == 200 and rev_c["status"] == "REVOKED", "修复后重试撤回成功")


# ---------- 9. 重启语义：重连同一账本 ----------
print("[9] 模拟重启：新建 app 连同一 SQLite 账本")
app2 = create_app(DB_PATH)
client2 = app2.test_client()
def call2(method, path, body=None):
    resp = client2.open(path, method=method, json=body)
    return resp.status_code, resp.get_json()

code, replay_rev = call2("POST", "/api/revoke", {"order_id": order_id})
check(code == 200 and replay_rev["replayed"] is True
      and replay_rev["revoked_token_id"] == up_id,
      "重启后重送撤回：仍显示已撤回与原升级编号 #%s，无新增写入" % up_id)
code, replay_confirm = call2("POST", "/api/confirm", {"order_id": order_id})
check(code == 200 and replay_confirm["status"] == "REVOKED"
      and replay_confirm["replayed"] is True
      and replay_confirm["revoked_token_id"] == up_id,
      "重启后重送原确认：返回 REVOKED 并带原升级编号，不再次销毁/铸造")
db = get_conn(DB_PATH)
check(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind='UPGRADED' AND revoked=1")
      .fetchone()["c"] == 3, "三枚升级件均保持撤回状态（持久化在 SQLite）")
db.close()


# ---------- 10. 写入量与转手次数无关 ----------
print("[10] 撤回写入量不随转手次数增长")
# 第四笔兑换：升级件一次手都不转，直接撤回
db = get_conn(DB_PATH)
db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
           " VALUES ('OLD', 'EARTH', 7, 'SYNTH-ADDR-B')")
db.commit()
db.close()
code, tr_d = call2("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
if tr_d["status"] == "NO_SOLUTION":
    # B 的材料可能已被前两单耗尽，补一批完整材料
    db = get_conn(DB_PATH)
    for series, score in (("EARTH", 7), ("FIRE", 7), ("FIRE", 8), ("WATER", 7)):
        db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
                   " VALUES ('OLD', ?, ?, 'SYNTH-ADDR-B')", (series, score))
    db.commit()
    db.close()
    code, tr_d = call2("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
check(tr_d["status"] == "PENDING", "准备零转手的第四笔兑换单")
oid_d = tr_d["order_id"]
code, done_d = call2("POST", "/api/confirm", {"order_id": oid_d})
check(code == 200, "第四笔兑换确认（升级件未转手）")
up_d = done_d["new_token_id"]
db = get_conn(DB_PATH)
before_d = db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
db.close()
code, rev_d = call2("POST", "/api/revoke", {"order_id": oid_d})
check(code == 200, "零转手升级件同样可撤回")
db = get_conn(DB_PATH)
after_d = db.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
written = after_d - before_d
check(written == 1 + len(done_d["burned_token_ids"]),
      "零转手撤回净增 %d 条 = 1 RECALL + %d RETURN_OLD；与转 3 次的单同为固定条数"
      % (written, len(done_d["burned_token_ids"])))
check(db.execute("SELECT COUNT(*) c FROM events WHERE event_type='TRANSFER' AND token_id=?",
                 (up_d,)).fetchone()["c"] == 0,
      "该升级件无转手流水，撤回逻辑不依赖转手次数")
db.close()


# ---------- 11. 撤回边界校验 ----------
print("[11] 撤回边界：未知单 / 缺参 / 非 DONE 单")
code, miss = call("POST", "/api/revoke", {})
check(code == 400 and miss["error"] == "MISSING_ORDER_ID", "缺少单号 -> 400")
code, nf = call("POST", "/api/revoke", {"order_id": "no-such-order"})
check(code == 404 and nf["error"] == "ORDER_NOT_FOUND", "未知单号 -> 404")
# FAILED 单不可撤回（它本来就没入账，无账可冲）
code, not_done = call("POST", "/api/revoke", {"order_id": pending_id})
check(code == 409 and not_done["error"] == "ORDER_NOT_DONE",
      "FAILED 单撤回被拒 ORDER_NOT_DONE，账面不受影响")
# 新开一单但不确认，PENDING 单同样不可撤回
code, tr_p = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
if tr_p["status"] == "PENDING":
    code, pend_rev = call("POST", "/api/revoke", {"order_id": tr_p["order_id"]})
    check(code == 409 and pend_rev["error"] == "ORDER_NOT_DONE",
          "PENDING 单撤回被拒（待确认单应走作废重算，而非撤回）")
else:
    check(True, "当前材料无解，跳过 PENDING 撤回分支")
db = get_conn(DB_PATH)
check(db.execute("SELECT COUNT(*) c FROM events WHERE event_type='RECALL'")
      .fetchone()["c"] == 4, "被拒撤回没有产生任何 RECALL 流水")
db.close()

print("\nALL REVOKE/FLOW E2E TESTS PASSED")
