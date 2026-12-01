# 旧 NFT 离线兑换页（Flask + SQLite + Docker Compose）

旧 NFT 可兑换一枚升级版。持有人希望尽量留住自己看重的旧件，因此系统按
**总保留分最低**给出销毁清单。全部页面与接口均为本地资源，无任何外网依赖。

升级版转手后若发现**原铸造交易因链重组被撤下**，可在兑换页输入已办兑换单号
做**撤回冲账**：旧件按原编号退回原地址、升级件撤下并禁止再转让；另有流水页
按“首次打开快照”分页展示每条记录在该时刻的有效/失效状态。

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 两个内置合成地址、一份固定配方 | `app/recipe.py` 常量：`SYNTH-ADDR-A/B`；配方 4 槽（≤6），其中 FIRE 同时符合槽 2、槽 3 |
| 每枚旧件有唯一编号、系列、整数保留分 | `tokens` 表：`token_id` 自增主键（旧件/升级版共用编号空间，天然不撞号） |
| 每槽一枚、编号各异，同一系列可符合多槽 | `app/solver.py` 位掩码 DP，按槽推进，掩码保证一枚旧件不进两个槽 |
| 至多取本地址 20 枚旧件 | 试算只对编号最小的 20 枚持仓取样（`MAX_CANDIDATES`），单测 `test_candidate_cap_20` 覆盖 |
| 总保留分最低，凑不齐提示无解 | DP 求最小总分，同分按小编号决胜；无解返回 `status=NO_SOLUTION`，不生成订单 |
| 试算期间另一页仍能转让 | `/transfer` 页面 + `POST /api/transfer`，不读取也不锁定订单 |
| 清单内旧件取样后转出过即作废，转回也算 | `tokens.version` 每次转让自增；试算快照版本，确认时版本/归属/销毁状态任一不符即 `STALE`，订单置 `FAILED` |
| 清单外转手不影响原单 | 确认只校验清单内编号；实测中 8 号（WIND）转出后原单照常确认 |
| 确认只销毁清单旧件，同时铸一枚升级版并显示新编号 | 单事务内逐条 `burned=1` + 插入一枚 `UPGRADED`，响应返回 `new_token_id` |
| 失败时账面照旧 | `BEGIN IMMEDIATE` 事务包裹全部写操作，异常即 `rollback`；触发器强制铸造失败的实测验证零痕迹 |
| 重送已办单返回原结果 | DONE 订单直接返回存档 `result`（`replayed=true`），不再次销毁/铸造 |
| **撤回入口：输入已办兑换单号** | 兑换页第 4 区 + `POST /api/revoke`，只接受 `status=DONE` 且未撤回的订单 |
| **按原编号把旧件退回原地址，同时撤下升级件** | 同事务内对清单旧件 `burned=0`、`owner` 改回订单地址、编号不变；升级件置 `revoked=1`（无论当前在谁名下） |
| **撤回失败账面照旧** | 退回/撤下/订单入账同一 `BEGIN IMMEDIATE` 事务，触发器强制撤下失败的实测验证整笔回滚、无半截流水 |
| **升级件撤回前已入账的转让全部失效，撤回后拒绝再转让** | 转手 `TRANSFER` 记录逐笔保留不删改，流水页按是否存在同 token 的 `RECALL` 标记失效；转让接口对 `revoked=1` 返回 409 `TOKEN_REVOKED` |
| **退回旧件后，撤回前选中这些旧件的待确认单仍不可办** | 退回时 `version` 自增，待确认单快照版本过期，确认命中 `STALE`；未选中退回旧件的其他待确认单不受影响 |
| **转手记录逐笔保留，撤回写入量不随转手次数增长** | 撤回只写 N 条 `RETURN_OLD`（N=槽数 ≤6）+ 1 条 `RECALL`，升级件转多少次都不额外写入；实测对比转 3 次与转 0 次净增同为 5 行 |
| **流水翻页沿用首次打开时的记录和有效状态** | 首次 `GET /api/flow` 在 `flow_snapshots` 写一行冻结 `last_event_id`；有效性只用 `id <= 快照点` 的 `RECALL/RETURN_OLD` 计算，翻页与中途转让/撤回完全隔离 |
| **重新打开则看最新账面** | 不带 `snapshot_id` 即新建快照（仅一行写入），终点推进到最新事件并重新计算有效性 |
| **浏览长流水时转让和兑换仍可入账** | 翻页是纯只读查询（WAL），不持有写锁；实测浏览期间并发转让/确认/撤回均成功且快照不漂移 |
| **已有 SQLite 账本可继续用** | `init_db` 用 `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE` 补 `tokens.revoked`、`orders.revoked_at` 并新建 `flow_snapshots`，旧库数据原样保留（迁移实测见 `test_revoke_e2e.py` 前置脚本） |
| **重启后重送撤回或原确认，仍显示已撤回和原升级编号** | 撤回状态持久化在 SQLite（`orders.revoked_at`、`tokens.revoked`）；重送撤回返回 `REVOKED/replayed=true`，重送确认也返回 `REVOKED` 并带原 `revoked_token_id`，已用全新 gunicorn 进程连同一库实测 |
| 账本存 SQLite、Docker Compose 启动 | `docker-compose.yml` + 命名卷 `nft-ledger` 持久化 `/data/nft_ledger.db` |

## 目录结构

```
app/
  __init__.py        Flask 路由与事务逻辑（试算/确认/转让/撤回/流水快照）
  recipe.py          内置地址、固定配方、初始种子账本
  solver.py          最低保留分 DP 求解器
  db.py              SQLite 连接、建表、播种、兼容迁移、流水快照与有效性计算
  templates/         exchange.html（兑换+撤回）、transfer.html（转让）、flow.html（流水）
  static/style.css   本地样式
tests/
  test_solver.py       求解器单测（最优解、无解、平手、20 上限、6 槽）
  test_e2e.py          原流程端到端（作废、原子回滚、幂等、边界）
  test_revoke_e2e.py   撤回与流水端到端（转让/撤回交错、快照冻结、重启、写入量恒定）
  http_smoke.py        对真实运行服务的 HTTP 实测（含撤回与流水段落）
Dockerfile / docker-compose.yml / requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/          兑换页（含撤回入口）
#      http://localhost:8000/transfer  转让页
#      http://localhost:8000/flow      流水页（翻页快照冻结）
```

容器首次启动自动建表并写入 15 枚种子旧件（A 址 10 枚、B 址 5 枚；B 缺
EARTH，访问即可看到“无解”分支）。账本保存在命名卷 `nft-ledger` 中，
重启容器不丢数据；重置账本：`docker compose down -v` 后重新启动。
**升级前已有的 SQLite 账本可直接挂载继续使用**，启动时自动补列/补表。

## 不用容器的本地运行方式

```bash
pip install -r requirements.txt
NFT_DB_PATH=data/local.db python -m gunicorn \
  --bind 127.0.0.1:8000 --workers 1 --threads 8 app:app
```

## HTTP 接口摘要

| 方法/路径 | 说明 |
| --- | --- |
| `GET /api/config` | 内置地址、固定配方、槽位/取样上限 |
| `GET /api/tokens?address=...` | 某地址当前未销毁旧件（含版本号、撤回标记）；不带 address 返回全量 |
| `POST /api/trial` `{address}` | 试算，返回销毁清单与 `order_id`；无解返回 `NO_SOLUTION` |
| `POST /api/confirm` `{order_id}` | 校验未变动后同事务销毁+铸造；变动返回 409 `STALE`；重放已办单返回 `replayed=true`；已撤回单返回 200 `status=REVOKED` 与原升级编号 |
| `POST /api/transfer` `{token_id,to_address}` | 转让，版本号自增；已销毁 409 `TOKEN_BURNED`、已撤回升级件 409 `TOKEN_REVOKED`、转给本人 400 |
| `POST /api/revoke` `{order_id}` | 撤回已办单：同事务退回旧件（原编号/原地址、版本自增）并撤下升级件；重送返回 `REVOKED/replayed=true`；非 DONE 单 409 `ORDER_NOT_DONE` |
| `GET /api/flow` | 首次打开建快照并返回首页（每页 20 条） |
| `GET /api/flow?snapshot_id=...&after=<事件id>` | 沿同一快照键集翻页；有效性只按快照时刻之前的事实计算；未知快照 404 |

撤回与流水相关的事件类型：`RETURN_OLD`（旧件按原编号退回，每枚一条）、
`RECALL`（升级件撤下，每笔撤回一条）；原有 `TRANSFER/BURN/MINT_UPGRADED`
记录均不删改，失效状态在查询时按 `RECALL/RETURN_OLD` 是否先于该记录发生
实时计算，因此撤回写入量与升级件转手次数无关。

## 测试

```bash
python tests/test_solver.py       # 求解器单测
python tests/test_e2e.py          # 原流程端到端（含触发器强制失败的原子性验证）
python tests/test_revoke_e2e.py   # 撤回/流水端到端（转让与撤回交错、快照、重启、写入量恒定）
python tests/http_smoke.py        # 需先启动服务，SMOKE_BASE 可改地址
```
