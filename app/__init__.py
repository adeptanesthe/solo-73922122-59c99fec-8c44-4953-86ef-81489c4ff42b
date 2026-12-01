# -*- coding: utf-8 -*-
"""离线 NFT 兑换页（Flask）。

页面：
  GET /          兑换页：试算配方、查看销毁清单、确认兑换、撤回已办兑换单
  GET /transfer  转让页：试算期间仍然可以把旧件转给其他地址
  GET /flow      流水页：分页浏览事件，首次打开即冻结记录范围与有效状态

接口：
  GET  /api/config             内置合成地址与固定配方
  GET  /api/tokens?address=..  某地址当前持有的旧件
  POST /api/trial              取样并求最低保留分销毁清单，生成待办订单
  POST /api/confirm            校验清单未变动，同事务销毁+铸造，失败回滚
  POST /api/transfer           转让旧件（不依赖任何订单状态）
  POST /api/revoke             撤回已办兑换单：旧件按原编号退回原地址、撤下升级件
  GET  /api/flow               流水分页（首次打开建快照，翻页沿用快照时刻的状态）
"""

import json
import sqlite3
import uuid

from flask import Flask, jsonify, render_template, request

from .db import (
    FLOW_PAGE_SIZE,
    create_flow_snapshot,
    get_conn,
    init_db,
    list_all_tokens,
    list_flow_page,
    list_holdings,
)
from .recipe import (
    MAX_CANDIDATES,
    RECIPE_SLOTS,
    SYNTH_ADDRESSES,
    UPGRADED_KIND,
    recipe_view,
)
from .solver import NoSolution, solve


def json_error(status, code, message, **extra):
    payload = {"error": code, "message": message}
    payload.update(extra)
    return jsonify(payload), status


def token_view(row):
    return {
        "token_id": row["token_id"],
        "kind": row["kind"],
        "series": row["series"],
        "retain_score": row["retain_score"],
        "owner": row["owner"],
        "burned": bool(row["burned"]),
        "revoked": bool(row["revoked"]),
        "version": row["version"],
    }


def create_app(db_path=None):
    app = Flask(__name__)
    init_db(db_path)

    # ---- 页面 ----
    @app.get("/")
    def page_exchange():
        return render_template("exchange.html")

    @app.get("/transfer")
    def page_transfer():
        return render_template("transfer.html")

    @app.get("/flow")
    def page_flow():
        return render_template("flow.html")

    # ---- 只读接口 ----
    @app.get("/api/config")
    def api_config():
        return jsonify(
            {
                "synth_addresses": list(SYNTH_ADDRESSES),
                "upgraded_kind": UPGRADED_KIND,
                "max_slots": len(RECIPE_SLOTS),
                "max_candidates": MAX_CANDIDATES,
                "recipe": recipe_view(),
            }
        )

    @app.get("/api/tokens")
    def api_tokens():
        address = (request.args.get("address") or "").strip()
        db = get_conn(db_path)
        try:
            if not address:
                return jsonify({"tokens": [token_view(r) for r in list_all_tokens(db)]})
            return jsonify(
                {
                    "address": address,
                    "tokens": [token_view(r) for r in list_holdings(db, address)],
                }
            )
        finally:
            db.close()

    # ---- 试算 ----
    @app.post("/api/trial")
    def api_trial():
        payload = request.get_json(silent=True) or {}
        address = (payload.get("address") or "").strip()
        if address not in SYNTH_ADDRESSES:
            return json_error(400, "BAD_ADDRESS", "只支持内置的两个合成地址")

        db = get_conn(db_path)
        try:
            holdings = list_holdings(db, address)
            # 取样规则：至多 20 枚（list_holdings 已按编号升序）
            sampled = holdings[:MAX_CANDIDATES]
            candidates = [
                (t["token_id"], t["series"], t["retain_score"]) for t in sampled
            ]
            try:
                total_score, chosen_ids, chosen_details = solve(
                    RECIPE_SLOTS, candidates
                )
            except NoSolution as exc:
                return jsonify(
                    {
                        "status": "NO_SOLUTION",
                        "address": address,
                        "message": str(exc),
                        "recipe": recipe_view(),
                        "holding_count": len(holdings),
                        "sampled_count": len(sampled),
                    }
                )

            order_id = uuid.uuid4().hex
            # 快照：取样候选及其当前版本号。确认时版本号若变化，
            # 说明该旧件在取样后发生过转让（哪怕又转回），订单必须作废。
            snapshot = {
                "sampled_token_ids": [t["token_id"] for t in sampled],
                "chosen": chosen_details,
                "versions": {str(t["token_id"]): t["version"] for t in sampled},
            }
            db.execute(
                "INSERT INTO orders(order_id, address, status, total_score,"
                " chosen_ids, snapshot) VALUES (?, ?, 'PENDING', ?, ?, ?)",
                (
                    order_id,
                    address,
                    total_score,
                    json.dumps(chosen_ids),
                    json.dumps(snapshot, ensure_ascii=False),
                ),
            )
            db.commit()
            return jsonify(
                {
                    "status": "PENDING",
                    "order_id": order_id,
                    "address": address,
                    "recipe": recipe_view(),
                    "holding_count": len(holdings),
                    "sampled_count": len(sampled),
                    "total_retain_score": total_score,
                    "burn_candidates": chosen_details,
                    "note": "确认前若清单内旧件被转出，订单将作废，需要重新试算；"
                    "清单外旧件转手不影响本单。",
                }
            )
        finally:
            db.close()

    # ---- 确认：销毁 + 铸造一并入账 ----
    @app.post("/api/confirm")
    def api_confirm():
        payload = request.get_json(silent=True) or {}
        order_id = (payload.get("order_id") or "").strip()
        if not order_id:
            return json_error(400, "MISSING_ORDER_ID", "缺少 order_id")

        db = get_conn(db_path)
        try:
            # 先做一次廉价的存在性检查；真正的状态判断在写锁事务内重读，
            # 避免并发下“检查时 PENDING、入账时已被别的请求办结”的竞态。
            exists = db.execute(
                "SELECT 1 FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            if exists is None:
                return json_error(404, "ORDER_NOT_FOUND", "订单不存在，请先试算")

            chosen_ids = None
            # IMMEDIATE 立即拿写锁，把“状态/变动检查”和“销毁铸造”放进同一事务，
            # 与转让页的写事务串行化，杜绝检查与入账之间的空档。
            db.execute("BEGIN IMMEDIATE")
            try:
                order = db.execute(
                    "SELECT * FROM orders WHERE order_id = ?", (order_id,)
                ).fetchone()

                # 已办单：锁内重读后直接返回原结果（并发重放也走这里，
                # 不会把刚被其他请求销毁的旧件误判成 STALE）
                if order["status"] == "DONE":
                    # 已撤回的已办单：重启后重送确认也只回存档结论，不再销毁/铸造，
                    # 并带回原升级编号，便于页面展示“原升级件已撤下”。
                    if order["revoked_at"] is not None:
                        result = json.loads(order["result"])
                        db.rollback()
                        return jsonify(
                            {
                                "status": "REVOKED",
                                "replayed": True,
                                "order_id": order["order_id"],
                                "revoked_token_id": result["new_token_id"],
                                "message": "该兑换单已撤回：旧件已退回原地址，"
                                "升级件 %s 已撤下，原确认不可再入账。"
                                % result["new_token_id"],
                            }
                        )
                    result = json.loads(order["result"])
                    db.rollback()  # 纯读取，无需提交
                    return jsonify({"status": "DONE", "replayed": True, **result})

                chosen_ids = json.loads(order["chosen_ids"])
                snapshot = json.loads(order["snapshot"])
                snapshot_versions = snapshot.get("versions", {})
                placeholders = ",".join("?" * len(chosen_ids))
                rows = db.execute(
                    f"SELECT token_id, series, retain_score, owner, burned, version"
                    f" FROM tokens WHERE token_id IN ({placeholders})",
                    chosen_ids,
                ).fetchall()
                by_id = {row["token_id"]: row for row in rows}

                # 清单里的旧件自试算取样后转出过（即使又转回）即作废：
                # 版本号在每次转让时自增，转回也不会回到快照版本；
                # 同时兜底校验当前归属与销毁状态。
                stale = []
                for tid in chosen_ids:
                    row = by_id.get(tid)
                    if (
                        row is None
                        or row["burned"] == 1
                        or row["owner"] != order["address"]
                        or row["version"] != snapshot_versions.get(str(tid), -1)
                    ):
                        stale.append(tid)
                if stale:
                    db.execute(
                        "UPDATE orders SET status = 'FAILED', error = ?,"
                        " done_at = datetime('now') WHERE order_id = ?",
                        (
                            "清单旧件已转出或销毁，需重新试算: %s" % stale,
                            order_id,
                        ),
                    )
                    db.commit()
                    return json_error(
                        409,
                        "STALE",
                        "清单中的旧件自试算后转出过（即使已转回也需重算），"
                        "原单不可办，请重新试算。",
                        stale_token_ids=stale,
                    )

                slot_by_id = {item["token_id"]: item["slot"] for item in snapshot["chosen"]}
                burned_details = []
                for tid in chosen_ids:
                    cur = db.execute(
                        "UPDATE tokens SET burned = 1"
                        " WHERE token_id = ? AND burned = 0 AND owner = ?",
                        (tid, order["address"]),
                    )
                    # 双重保险：并发下归属被改时 rowcount 为 0，整体回滚
                    if cur.rowcount != 1:
                        raise RuntimeError("旧件 %s 状态已变化，销毁中止" % tid)
                    row = by_id[tid]
                    burned_details.append(
                        {
                            "slot": slot_by_id[tid],
                            "token_id": tid,
                            "series": row["series"],
                            "retain_score": row["retain_score"],
                        }
                    )
                    db.execute(
                        "INSERT INTO events(event_type, token_id, detail)"
                        " VALUES ('BURN', ?, ?)",
                        (
                            tid,
                            json.dumps(
                                {"order_id": order_id}, ensure_ascii=False
                            ),
                        ),
                    )

                cur = db.execute(
                    "INSERT INTO tokens(kind, series, retain_score, owner)"
                    " VALUES (?, ?, NULL, ?)",
                    (UPGRADED_KIND, UPGRADED_KIND, order["address"]),
                )
                new_token_id = cur.lastrowid
                db.execute(
                    "INSERT INTO events(event_type, token_id, detail)"
                    " VALUES ('MINT_UPGRADED', ?, ?)",
                    (
                        new_token_id,
                        json.dumps(
                            {"order_id": order_id, "burned": chosen_ids},
                            ensure_ascii=False,
                        ),
                    ),
                )

                result = {
                    "order_id": order_id,
                    "address": order["address"],
                    "burned_token_ids": chosen_ids,
                    "burned_details": sorted(
                        burned_details, key=lambda item: item["slot"]
                    ),
                    "new_token_id": new_token_id,
                    "new_series": UPGRADED_KIND,
                    "total_retain_score": order["total_score"],
                }
                db.execute(
                    "UPDATE orders SET status = 'DONE', new_token_id = ?,"
                    " result = ?, done_at = datetime('now') WHERE order_id = ?",
                    (
                        new_token_id,
                        json.dumps(result, ensure_ascii=False),
                        order_id,
                    ),
                )
                db.commit()
            except Exception:
                # 任何一步失败：回滚，销毁与铸造都不入账，账面照旧
                db.rollback()
                raise
            return jsonify({"status": "DONE", "replayed": False, **result})
        finally:
            db.close()

    # ---- 转让：试算期间另一页照常可用 ----
    @app.post("/api/transfer")
    def api_transfer():
        payload = request.get_json(silent=True) or {}
        token_id = payload.get("token_id")
        to_address = (payload.get("to_address") or "").strip()
        if token_id is None or not isinstance(token_id, int):
            return json_error(400, "BAD_TOKEN", "token_id 必须是整数")
        if not to_address:
            return json_error(400, "BAD_ADDRESS", "缺少 to_address")

        db = get_conn(db_path)
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM tokens WHERE token_id = ?", (token_id,)
                ).fetchone()
                if row is None:
                    db.rollback()
                    return json_error(404, "TOKEN_NOT_FOUND", "旧件不存在")
                if row["burned"] == 1:
                    db.rollback()
                    return json_error(409, "TOKEN_BURNED", "该旧件已销毁，无法转让")
                if row["revoked"] == 1:
                    # 升级件被撤回后永久拒绝再转让；撤回前已入账的转手记录
                    # 原样保留在流水里，只是全部标记为失效。
                    db.rollback()
                    return json_error(
                        409,
                        "TOKEN_REVOKED",
                        "升级件 #%s 已随原铸造交易撤回，禁止再转让" % token_id,
                    )
                if row["owner"] == to_address:
                    db.rollback()
                    return json_error(400, "SAME_OWNER", "目标地址与当前持有人相同")
                from_address = row["owner"]
                # 每次转让版本号自增：试算快照后的版本差异就是“转出过”的凭据，
                # 即便旧件之后又转回原地址，版本也不会回落。
                db.execute(
                    "UPDATE tokens SET owner = ?, version = version + 1"
                    " WHERE token_id = ?",
                    (to_address, token_id),
                )
                db.execute(
                    "INSERT INTO events(event_type, token_id, detail)"
                    " VALUES ('TRANSFER', ?, ?)",
                    (
                        token_id,
                        json.dumps(
                            {"from": from_address, "to": to_address},
                            ensure_ascii=False,
                        ),
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            row = db.execute(
                "SELECT * FROM tokens WHERE token_id = ?", (token_id,)
            ).fetchone()
            return jsonify({"status": "TRANSFERRED", "token": token_view(row)})
        finally:
            db.close()

    # ---- 撤回：原铸造交易因链重组被撤下后的冲账 ----
    @app.post("/api/revoke")
    def api_revoke():
        payload = request.get_json(silent=True) or {}
        order_id = (payload.get("order_id") or "").strip()
        if not order_id:
            return json_error(400, "MISSING_ORDER_ID", "缺少已办兑换单 order_id")

        db = get_conn(db_path)
        try:
            exists = db.execute(
                "SELECT 1 FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            if exists is None:
                return json_error(404, "ORDER_NOT_FOUND", "兑换单不存在，请核对单号")

            # IMMEDIATE 写锁：撤回与确认/转让串行，检查与冲账同事务，
            # 任一步失败整体回滚，账面照旧。
            db.execute("BEGIN IMMEDIATE")
            try:
                order = db.execute(
                    "SELECT * FROM orders WHERE order_id = ?", (order_id,)
                ).fetchone()

                # 幂等：撤回已入账后重送（含容器重启后重送），直接回存档结果，
                # 不重复退回/撤下，写入量不随重送或转手次数增长。
                if order["revoked_at"] is not None:
                    result = json.loads(order["result"])
                    db.rollback()
                    return jsonify(
                        {
                            "status": "REVOKED",
                            "replayed": True,
                            "order_id": order["order_id"],
                            "address": order["address"],
                            "revoked_token_id": result["new_token_id"],
                            "returned_token_ids": result["burned_token_ids"],
                            "message": "该兑换单此前已撤回，本次为重送，账面未再改动。",
                        }
                    )

                if order["status"] != "DONE":
                    db.rollback()
                    return json_error(
                        409,
                        "ORDER_NOT_DONE",
                        "只有已确认入账（DONE）的兑换单才能撤回；"
                        "待确认单请直接作废重算，失败单账面本就未改动。",
                    )

                result = json.loads(order["result"])
                burned_ids = result["burned_token_ids"]
                upgraded_id = result["new_token_id"]
                original_address = order["address"]
                placeholders = ",".join("?" * len(burned_ids))
                old_rows = db.execute(
                    f"SELECT token_id, owner, burned, version FROM tokens"
                    f" WHERE token_id IN ({placeholders})",
                    burned_ids,
                ).fetchall()
                by_id = {r["token_id"]: r for r in old_rows}

                returned = []
                for tid in burned_ids:
                    row = by_id.get(tid)
                    # 旧件确认后一直是 burned=1、不可转让，正常必然存在且已销毁；
                    # 若账本被外力改坏，整笔撤回中止并回滚，不做半截冲账。
                    if row is None or row["burned"] != 1:
                        raise RuntimeError(
                            "旧件 %s 不在可退回状态，撤回中止" % tid
                        )
                    # 按原编号退回原地址：编号不变、burned 清零；
                    # version 自增，使撤回前选中这些旧件的待确认单确认时
                    # 命中版本差异而 STALE，仍不可办。
                    cur = db.execute(
                        "UPDATE tokens SET burned = 0, owner = ?, version = version + 1"
                        " WHERE token_id = ? AND burned = 1",
                        (original_address, tid),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("旧件 %s 退回失败，撤回中止" % tid)
                    db.execute(
                        "INSERT INTO events(event_type, token_id, detail)"
                        " VALUES ('RETURN_OLD', ?, ?)",
                        (
                            tid,
                            json.dumps(
                                {"order_id": order_id, "owner": original_address},
                                ensure_ascii=False,
                            ),
                        ),
                    )
                    returned.append(tid)

                # 撤下升级件：无论它当前在谁名下（可能已多次转手），只做一行
                # 标记，逐笔转手记录原样保留，撤回写入量与转手次数无关。
                cur = db.execute(
                    "UPDATE tokens SET revoked = 1"
                    " WHERE token_id = ? AND kind = ? AND revoked = 0",
                    (upgraded_id, UPGRADED_KIND),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(
                        "升级件 %s 无法撤下，撤回中止" % upgraded_id
                    )
                db.execute(
                    "INSERT INTO events(event_type, token_id, detail)"
                    " VALUES ('RECALL', ?, ?)",
                    (
                        upgraded_id,
                        json.dumps(
                            {
                                "order_id": order_id,
                                "returned": returned,
                                "address": original_address,
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )

                db.execute(
                    "UPDATE orders SET revoked_at = datetime('now')"
                    " WHERE order_id = ?",
                    (order_id,),
                )
                db.commit()
            except Exception:
                # 任何一步失败：回滚，退回与撤下都不入账，账面照旧
                db.rollback()
                raise

            return jsonify(
                {
                    "status": "REVOKED",
                    "replayed": False,
                    "order_id": order_id,
                    "address": original_address,
                    "returned_token_ids": returned,
                    "revoked_token_id": upgraded_id,
                    "message": "旧件已按原编号退回 %s，升级件 #%s 已撤下；"
                    "其撤回前的全部转让记录保留但失效，且禁止再转让。"
                    % (original_address, upgraded_id),
                }
            )
        finally:
            db.close()

    # ---- 流水：首次打开建快照，翻页沿用快照时刻的记录与有效状态 ----
    @app.get("/api/flow")
    def api_flow():
        snapshot_id = (request.args.get("snapshot_id") or "").strip()
        after_raw = (request.args.get("after") or "0").strip()
        try:
            after_id = int(after_raw)
            if after_id < 0:
                raise ValueError
        except ValueError:
            return json_error(400, "BAD_CURSOR", "after 必须是非负整数")

        db = get_conn(db_path)
        try:
            # 首次打开（不带 snapshot_id）：只写一行快照，冻结此刻的事件范围。
            # 之后翻页不再写入；中途发生转让/撤回也不影响本快照看到的内容。
            if not snapshot_id:
                snapshot_id = uuid.uuid4().hex
                db.execute("BEGIN IMMEDIATE")
                try:
                    last_event_id = create_flow_snapshot(db, snapshot_id)
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                next_after = 0
            else:
                snap = db.execute(
                    "SELECT * FROM flow_snapshots WHERE snapshot_id = ?",
                    (snapshot_id,),
                ).fetchone()
                if snap is None:
                    return json_error(
                        404,
                        "SNAPSHOT_NOT_FOUND",
                        "流水快照不存在或已随账本重置，请重新打开流水页获取最新账面。",
                    )
                last_event_id = snap["last_event_id"]
                next_after = after_id

            page, has_more, next_cursor = list_flow_page(
                db, last_event_id, next_after, FLOW_PAGE_SIZE
            )
            events = []
            for item in page:
                events.append(
                    {
                        "id": item["id"],
                        "event_type": item["event_type"],
                        "token_id": item["token_id"],
                        "detail": json.loads(item["detail"] or "{}"),
                        "created_at": item["created_at"],
                        "valid": item["valid"],
                        "validity_note": item["validity_note"],
                    }
                )
            return jsonify(
                {
                    "snapshot_id": snapshot_id,
                    "last_event_id": last_event_id,
                    "page_size": FLOW_PAGE_SIZE,
                    "has_more": has_more,
                    "next_after": next_cursor,
                    "events": events,
                }
            )
        finally:
            db.close()

    @app.errorhandler(sqlite3.Error)
    def handle_sqlite_error(err):
        return json_error(500, "LEDGER_ERROR", "账本操作失败，账面未改动: %s" % err)

    @app.errorhandler(500)
    def handle_500(err):
        return json_error(500, "INTERNAL", "服务器内部错误，事务已回滚")

    return app


# gunicorn / flask run 的入口
app = create_app()
