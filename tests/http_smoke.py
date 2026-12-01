# -*- coding: utf-8 -*-
"""对运行中的服务做真实 HTTP 实测（urllib，无第三方依赖）。

顺序经过安排：先在“未销毁任何旧件”的完整账本上演示
试算 → 清单内转手（再转回）→ 作废 → 重算 → 清单外转手 → 确认 → 重放。
"""

import json
import os
import urllib.request

BASE = os.environ.get("SMOKE_BASE", "http://127.0.0.1:8001")


def http(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title, code, data):
    print("\n=== %s -> HTTP %s ===" % (title, code))
    print(json.dumps(data, ensure_ascii=False, indent=2))


# 1. 地址 B 无解
code, no_sol = http("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
show("① 地址 B 凑不齐 -> 无解提示", code, no_sol)
assert no_sol["status"] == "NO_SOLUTION" and "order_id" not in no_sol

# 2. 地址 A 试算
code, trial = http("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
show("② 地址 A 试算最低保留分清单", code, trial)
oid = trial["order_id"]
listed = [c["token_id"] for c in trial["burn_candidates"]]
assert code == 200 and trial["total_retain_score"] == 70 and listed == [1, 3, 4, 6]

# 3. 清单内旧件转出，再转回
victim = listed[0]  # 1 号
code, tr_out = http("POST", "/api/transfer", {"token_id": victim, "to_address": "EXTERNAL-1"})
show("③ 转让页：清单内旧件 %s 转出" % victim, code, tr_out)
assert tr_out["token"]["version"] == 1
code, tr_back = http("POST", "/api/transfer", {"token_id": victim, "to_address": "SYNTH-ADDR-A"})
show("④ 该旧件再转回 A（版本号已不回落）", code, tr_back)
assert tr_back["token"]["version"] == 2 and tr_back["token"]["owner"] == "SYNTH-ADDR-A"

# 4. 原单确认 -> STALE
code, stale = http("POST", "/api/confirm", {"order_id": oid})
show("⑤ 确认原单 -> STALE，提示需重算", code, stale)
assert code == 409 and stale["error"] == "STALE" and stale["stale_token_ids"] == [victim]

# 5. 重新试算（确认前先留两个选中相同旧件的待办单：oid2 之外再留一单 oid_hold）
code, trial2 = http("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
show("⑥ 作废后重新试算得到新订单（清单仍为 [1,3,4,6]）", code, trial2)
oid2 = trial2["order_id"]
assert trial2["status"] == "PENDING" and oid2 != oid
assert [c["token_id"] for c in trial2["burn_candidates"]] == [1, 3, 4, 6]
code, trial_hold = http("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
oid_hold = trial_hold["order_id"]
assert [c["token_id"] for c in trial_hold["burn_candidates"]] == [1, 3, 4, 6]
print("（确认前另留待办单 %s，撤回后它应仍不可办）" % oid_hold)

# 6. 清单外旧件转手，原单不受影响
code, tr_other = http("POST", "/api/transfer", {"token_id": 8, "to_address": "EXTERNAL-1"})
show("⑦ 转让页：清单外旧件 8 转出", code, tr_other)
code, holdings = http("GET", "/api/tokens?address=SYNTH-ADDR-A")
assert all(t["token_id"] != 8 for t in holdings["tokens"])

# 7. 确认：销毁 + 铸造一并入账
code, done = http("POST", "/api/confirm", {"order_id": oid2})
show("⑧ 确认新订单：销毁 4 枚并铸造升级版，显示新编号", code, done)
assert done["status"] == "DONE" and done["burned_token_ids"] == [1, 3, 4, 6]
new_id = done["new_token_id"]
assert isinstance(new_id, int) and new_id > 10

# 8. 重放已办单
code, replay = http("POST", "/api/confirm", {"order_id": oid2})
show("⑨ 重送已办单 -> 原结果直接返回，不重复销毁/铸造", code, replay)
assert replay["replayed"] is True and replay["new_token_id"] == new_id

# 9. 页面可访问
for page in ("/", "/transfer", "/flow"):
    with urllib.request.urlopen(BASE + page) as r:
        assert r.status == 200 and b"html" in r.read()
print("\n⑩ 页面 / 、/transfer 与 /flow 均返回 200 HTML（纯本地资源，离线可用）")

# 10. 升级件转手多次后撤回（链重组冲账）
print("\n── 撤回链路：升级件先转手，再撤回已办单 ──")
code, tr_up1 = http("POST", "/api/transfer",
                    {"token_id": new_id, "to_address": "EXTERNAL-1"})
show("⑪ 升级件 #%s 转给 EXTERNAL-1" % new_id, code, tr_up1)
assert code == 200 and tr_up1["token"]["owner"] == "EXTERNAL-1"
code, tr_up2 = http("POST", "/api/transfer",
                    {"token_id": new_id, "to_address": "SYNTH-ADDR-B"})
show("⑫ 升级件再转给 B", code, tr_up2)
assert code == 200 and tr_up2["token"]["version"] == 2

code, rev = http("POST", "/api/revoke", {"order_id": oid2})
show("⑬ 撤回已办单：旧件按原编号退回 A、升级件撤下", code, rev)
assert code == 200 and rev["status"] == "REVOKED" and rev["replayed"] is False
assert rev["returned_token_ids"] == [1, 3, 4, 6]
assert rev["revoked_token_id"] == new_id

# 撤回后：升级件禁转；重送撤回幂等；重送原确认仍显示已撤回与原编号
code, blocked = http("POST", "/api/transfer",
                     {"token_id": new_id, "to_address": "SYNTH-ADDR-A"})
show("⑭ 撤回后的升级件再转让 -> TOKEN_REVOKED", code, blocked)
assert code == 409 and blocked["error"] == "TOKEN_REVOKED"
code, rev_again = http("POST", "/api/revoke", {"order_id": oid2})
show("⑮ 重送撤回 -> 幂等返回，无新增写入", code, rev_again)
assert rev_again["replayed"] is True and rev_again["revoked_token_id"] == new_id
code, confirm_revoked = http("POST", "/api/confirm", {"order_id": oid2})
show("⑯ 重送原确认 -> REVOKED，仍带原升级编号", code, confirm_revoked)
assert (confirm_revoked["status"] == "REVOKED"
        and confirm_revoked["revoked_token_id"] == new_id)

# 撤回前选中退回旧件的待确认单（确认前就开好的 oid_hold）仍不可办
code, stale_after_revoke = http("POST", "/api/confirm",
                                {"order_id": oid_hold})
show("⑰ 撤回前选中退回旧件的待确认单确认 -> STALE", code, stale_after_revoke)
assert code == 409 and stale_after_revoke["error"] == "STALE"
assert stale_after_revoke["stale_token_ids"] == [1, 3, 4, 6]

# 11. 流水快照：翻页冻结，重开看最新
code, flow1 = http("GET", "/api/flow")
show("⑱ 首次打开流水：建立快照并返回首页", code, flow1)
assert code == 200 and flow1["page_size"] == 20
snapshot_id = flow1["snapshot_id"]
frozen_last = flow1["last_event_id"]

# 快照外再制造一笔撤回，旧快照翻页必须看不到
code, tr9 = http("POST", "/api/transfer", {"token_id": 9, "to_address": "EXTERNAL-1"})
assert code == 200
code, page2 = http("GET", "/api/flow?snapshot_id=%s&after=%s"
                   % (snapshot_id, flow1["next_after"]))
show("⑲ 同一快照翻下一页：终点不变、无新事件", code, page2)
assert page2["snapshot_id"] == snapshot_id
assert page2["last_event_id"] == frozen_last
assert all(e["id"] <= frozen_last for e in page2["events"])

code, reopen = http("GET", "/api/flow")
show("⑳ 重新打开流水：新快照按最新账面计算有效性", code, reopen)
assert reopen["snapshot_id"] != snapshot_id
assert reopen["last_event_id"] > frozen_last
# 把新快照所有页取完，确认升级件的转让已标失效、记录仍在
seen, cursor, snap2 = [], 0, reopen["snapshot_id"]
while True:
    code, pg = http("GET", "/api/flow?snapshot_id=%s&after=%s" % (snap2, cursor))
    seen.extend(pg["events"])
    if not pg["has_more"]:
        break
    cursor = pg["next_after"]
up_transfers = [e for e in seen
                if e["event_type"] == "TRANSFER" and e["token_id"] == new_id]
assert len(up_transfers) == 2 and all(not e["valid"] for e in up_transfers), \
    "撤回升级件的 2 笔历史转让逐笔保留但全部失效"
mint = [e for e in seen
        if e["event_type"] == "MINT_UPGRADED" and e["token_id"] == new_id]
assert len(mint) == 1 and mint[0]["valid"] is False

print("\nHTTP 实测全部通过：撤回单号 %s，撤下升级件 #%s" % (oid2, new_id))
