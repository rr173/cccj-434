# 广播剧联合销售网络收听权后端

一个仅使用 Python 3.11 标准库 + SQLite 的本地 HTTP 后端，实现多区域上线订单、版本权利校验、
必选场次覆盖、叠层出演检查、许可名额竞争、先售后换、撤销裁定、剩余天数退款和重启持久化查询，
并支持销售分账：按剧目登记分账协议、财务按期关账出具付款清单、退款付出或补签协议后结清差额
（不接真实付款渠道）。

## 一键本地演示

```bash
cd /workspace
./scripts/demo.sh
```

该脚本会：

1. 重置 `data/demo.db` 并写入固定演示数据；
2. 在 `http://127.0.0.1:8000` 启动服务；
3. 运行完整场景，包含 89 项断言；
4. 停止服务进程；
5. 用同一个 SQLite 文件重启服务；
6. 执行 32 项重启后订单、收听版本、退款、撤销状态与历史账单校验。

也可以手动启动：

```bash
./run.sh --host 127.0.0.1 --port 8000 --reset

# 另一个终端运行场景
python3 -m radio_rights.demo --base-url http://127.0.0.1:8000

# 停止并以同一 data/radio_rights.db 重新启动（不要加 --reset）后，再执行：
./run.sh --host 127.0.0.1 --port 8000 --no-seed
python3 -m radio_rights.demo --base-url http://127.0.0.1:8000 --verify-restart
```

运行自动化测试（含 4 线程并发抢名额、8 线程并发同截止关账幂等、分账拆分/结转/重启续算）：

```bash
python3 -m unittest discover -s tests -v
```

## 演示剧情与对应需求

种子剧为《夜廊回声》，制作组预先定义四个不可少语料轮次：

- `S1 雨夜敲门`：`00:00.000–00:45.000`
- `S2 廊下对话第一轮`：`00:45.000–02:00.000`
- `S2 廊下对话第二轮`：`02:00.000–03:10.000`
- `S3 灯下真相`：`03:10.000–04:40.000`

脚本依次证明：

1. **多个区域下单**：创建 `ORD-CN-DEMO-001`（CN）、`ORD-HK-DEMO-001`（HK）、
   `ORD-JP-DEMO-001`（JP）。
2. **许可上限与地域隔离**：CN/HK 两笔订单占满 `lic-nc-cn-core` 和
   `lic-nc-cn-finale` 的上限 2；第三笔 TW 订单返回
   `409 LICENSE_CAPACITY_EXCEEDED`，已有订单不会被抢占。
3. **先售后换**：CN 订单从 `ver-nc-original` 切换到 `ver-nc-replaced-r2`。
   仍使用的灯匣许可保留同一订单已有名额；第二轮改用正式登记替录
   `REG-REPL-NC-S2R2-001`，并占用上限为 1 的 `lic-nc-echo-cn-r2`。
4. **换版竞争**：HK 订单随后尝试切换到同一替录版时，因 CN 订单已持有该许可唯一名额，
   事务回滚并返回 409；HK 当前版本和名额保持不变。
5. **混剪禁播与可解释预览**：非法样稿把仅授权 CN/JP 的星声叠录片段放到 US 请求中，
   同时缺少第二轮必选语料、署名也不满足许可要求。预览返回 422 和分段诊断；
   保存该版本后用它下单仍被拒绝。
6. **立即停止裁定、换版或退款**：`lic-ruling-cn` 被附 `RULING-CN-2026-12-001`
   正式裁定立即撤销。一笔订单切换到合规登记替录版 `ver-ruling-repl`；
   另一笔订单明确停止，系统记录 44 个完整剩余天数、应退 `5866` 分，并可将退款置为
   `processed`。重启后所有状态仍可查询。
7. **销售分账与关账**：无协议时首次关账全部成交列为待结；补签两份协议后第二次关账
   出具分币种付款清单（换版订单仍按成交时许可分账）；替录订单退款付出后第三次关账
   只列负差额并结转；新成交正额先抵扣结转负额再列付款清单；原截止重送返回同一张
   账单，未来截止与不递增截止分别返回 400/409。重启后历史账单原样可查并继续关账。

## 核心领域模型

- `teams`：联合销售的广播剧团队/权利人。
- `shows` 与 `required_intervals`：演出、不可少场次、轮次和原始语料区间。
- `recordings`：原版录音、正式登记替录、新混片段；替录可通过
  `replaces_interval_id` 映射到必选区间。
- `clips` 与 `clip_performers`：登记片段、源时间范围和出演者。
- `licenses`：权利人、生效/到期时刻、`max_active_orders`、署名要求、撤销状态、
  撤销原因和是否附立即停止正式裁定。
- `license_territories`：许可地域，支持 `CN`、`HK`、`TW`、`JP`、`US` 或 `*`。
- `license_scopes`：许可覆盖的录音和源时间范围；使用范围必须被完整包含。
- `versions` / `version_segments` / `version_segment_items`：
  成品版本、每段署名、段内一个或多个叠层片段及其实际使用源范围。
- `orders`：固定地域、固定承诺到期时间、价格、状态和退款字段。
- `order_license_slots`：订单在每个许可上的当前名额；一个订单对同一许可只占一个名额。
- `order_version_events`：创建、换版、停止、退款处理和许可撤销审计事件。
- `share_agreements` / `share_agreement_items`：按剧目登记的分账协议（适用成交时刻区间、
  各许可整数万分比、服务记录的登记时刻与受理序号、剧目内版本号）。
- `settlement_bills`：冻结的关账账单（截止时刻唯一，全文 JSON 原样保存）。
- `settlement_bill_lines` / `settlement_bill_totals`：账单按订单×团队的分账行和
  按团队×币种的汇总/抵扣/结转记录，用于后续账单的累计已入账与负额结转计算。

源时间范围是相对于录音时间轴的毫秒偏移；API 也接受 `"01:23.500"` 形式。
许可生效/到期和订单承诺到期是绝对 ISO-8601 时刻。

## 合规判定

`POST /api/versions/preview` 和订单/换版事务都会执行同一套判定：

1. 每个片段必须有非空署名。
2. 每个 item 的 `[source_start_ms, source_end_ms]` 必须合法且位于登记 clip 范围内。
3. 每个 item 至少有一个许可同时满足：
   - 源范围被某个 `license_scopes` 完整覆盖；
   - 订单地域在许可地域内；
   - 许可在判定时刻已生效，且有效期覆盖订单承诺到期时刻；
   - 许可未撤销；
   - 段署名包含许可要求的 `credit_text`。
4. 同一段内多个叠层 item 的所有出演都必须分别满足上述权利；报告按叠层组给出
   `satisfied` 和未满足原因。
5. 所有 `required_intervals` 必须被覆盖：
   - 原版源范围可合并后完整覆盖必选区间；
   - 或使用正式登记替录，并完整使用其登记片段以覆盖对应轮次。
6. 预览不通过时返回 HTTP 422 和 `report.violations`、
   `report.segments[].items[].diagnostics`、`report.required_coverage`，
   明确指出是地域、源范围、时间、撤销、署名还是必选场次问题。

## 名额与并发

容量按 **许可 × 当前有效订单** 计数，而不是按片段数计数：

- 订单创建时，在 `BEGIN IMMEDIATE` 事务内重新读取 held slots 和许可上限。
- 每个 item 的候选许可通过回溯规划选择；同一订单选择同一许可只插入一个 slot。
- 已售订单换版时，当前订单已持有的许可优先复用；仍需要的旧许可保留原 slot，
  不再重复占新名额；不再使用的许可释放；新许可必须在同一事务中检查空位。
- 新订单与换版竞争时，已有订单持有的计数对新事务可见；容量不足则整个事务回滚，
  不会插入订单或部分 slot。
- `tests/test_service.py::test_concurrent_orders_atomic_capacity` 使用 4 个线程
  同时创建上限为 2 的订单，验证恰好 2 笔成功、2 笔容量冲突。

## 撤销与退款策略

- 普通撤销：`status=revoked`、`immediate_stop_ruling=false`。
  撤销后新订单和新的 prospective 校验不能使用该许可；已售订单不被自动停止，
  已有 slot 保留，订单仍可查询当前收听版本。
- 附正式裁定的立即停止撤销：`immediate_stop_ruling=true`、
  `ruling_reference` 记录裁定编号。撤销响应列出所有持有该许可名额的订单，
  并计算其当前版本是否仍合规。这些订单只能：
  - 切换到仍满足原购买地域、承诺到期和必选覆盖的版本；或
  - 调用停止接口，释放名额并计算退款。
- 停止退款公式：

```text
term_days = ceil((committed_expires_at - created_at) / 86400000)
remaining_days = floor((committed_expires_at - stopped_at) / 86400000)
refund_amount_cents = floor(price_cents * remaining_days / term_days)
```

停止时退款状态为 `due`；`POST /api/orders/{id}/refund/process` 可登记打款，
状态变为 `processed`。订单详情中的 `refund` 和 `events` 在重启后可查。

## 销售分账与关账

财务为剧目登记分账协议，并按截止时刻关账出具付款清单；不接真实付款渠道。

### 分账协议

- `POST /api/shows/{show_id}/share-agreements` 登记协议。`effective_from`/`effective_to`
  指定适用的成交时刻区间（**含起点、不含终点**）；`items` 为各许可的整数万分比
  （`basis_points`），合计至多 10000，未分出的比例归剧目制作团队。
- 协议可**补签或更正**：重新登记即可，登记时刻由服务记录。对某笔订单，以成交时刻落在
  适用区间、且关账截止前**最后登记**的协议为准；同一时刻登记的取**后受理**的协议。
- `GET /api/shows/{show_id}/share-agreements`、`GET /api/share-agreements/{id}` 查询。

```bash
curl -sS -X POST http://127.0.0.1:8000/api/shows/show-ruling-case/share-agreements \
  -H 'Content-Type: application/json' \
  -d '{
    "id": "AGR-RULING-001",
    "effective_from": "2026-01-01T00:00:00Z",
    "effective_to": "2027-01-01T00:00:00Z",
    "items": [
      {"license_id": "lic-ruling-cn", "basis_points": 3000},
      {"license_id": "lic-ruling-repl-cn", "basis_points": 2500}
    ],
    "note": "补签：生效区间回溯覆盖既有成交"
  }'
```

### 分账口径

- 分账只计**成交时实际用到的许可**（下单事务锁定的许可，按单计一次），归该许可的
  权利团队；**换版或撤销许可不重分销售款**。
- 先按团队合并比例，再按净额分到整数分：先向下取整，余分按小数余数从大到小分配，
  余数相同按团队编号字典序。
- 净额 = 订单金额 − 截止前已标记为 `processed` 的退款；应退未支付（`due`）的款暂不扣。
- 缺适用协议的成交列为**待结**（`pending_orders`），协议补齐后纳入后续账单。

### 关账与付款清单

```bash
# 关账：截止不得晚于当前时间，且须晚于上一张账单
curl -sS -X POST http://127.0.0.1:8000/api/settlements/close \
  -H 'Content-Type: application/json' \
  -d '{"cutoff": "2026-12-04T12:00:00Z"}'
# 新账单返回 201；同一截止重送返回 200 与同一张账单（幂等，并发关账不会重复出款）

curl -sS http://127.0.0.1:8000/api/settlements            # 账单列表（含付款清单/结转摘要）
curl -sS http://127.0.0.1:8000/api/settlements/BILL-0001  # 冻结账单原文
```

- 采用服务记录的成交、协议登记及退款处理时刻；**等于截止的事实留给后一期**
  （严格小于截止才计入）。
- 每张账单按订单列各团队**累计应得**与**此前累计已入账**的差额，注明协议版本、
  成交许可和参与计算的退款记录；迟到的协议或退款只影响后续账单。
- 按团队和币种汇总，**先抵扣此前未抵完的负额**，只对正净额列 `payment_list`，
  其余负额进 `carry_forward` 结转。退款付出或补签协议后，差额在下一期自动结清。
- 账单一经生成即冻结，可原样查询；重启后可查历史账单并继续结算（截止单调递增）。

## 主要 HTTP 接口

所有请求/响应均为 JSON。错误格式：

```json
{"error": {"code": "RIGHTS_VIOLATION", "message": "...", "details": {"report": {}}}}
```

### 目录与查询

```text
GET  /api/health
GET  /api/catalog
GET  /api/shows
GET  /api/shows/{show_id}
GET  /api/licenses
GET  /api/licenses/{license_id}
GET  /api/versions
GET  /api/versions/{version_id}
GET  /api/orders
GET  /api/orders/{order_id}
```

订单详情包含：订单固定承诺、`current_version` 完整片段、`license_slots`、
`refund` 和 `events`。

### 预览版本

```bash
curl -sS -X POST http://127.0.0.1:8000/api/versions/preview \
  -H 'Content-Type: application/json' \
  -d '{
    "territory": "CN",
    "committed_expires_at": "2027-12-04T12:00:00Z",
    "show_id": "show-night-corridor",
    "title": "我的剪辑",
    "segments": [
      {
        "position": 1,
        "attribution": "制作：灯匣广播剧团；出演：林夏。",
        "items": [
          {"clip_id": "clip-nc-open", "source_start_ms": 0, "source_end_ms": 45000}
        ]
      }
    ]
  }'
```

也可以校验已保存版本：

```text
POST /api/versions/{version_id}/validate
Body: {"territory":"CN","committed_expires_at":"2027-12-04T12:00:00Z"}
```

### 保存版本与下单

```text
POST /api/versions
POST /api/shows/{show_id}/versions
POST /api/orders
```

下单示例：

```json
{
  "id": "ORD-EXAMPLE-001",
  "show_id": "show-night-corridor",
  "version_id": "ver-nc-original",
  "territory": "CN",
  "buyer_name": "示例收听平台",
  "committed_expires_at": "2027-12-04T12:00:00Z",
  "price_cents": 12800,
  "currency": "CNY"
}
```

成功返回 `201` 和完整订单；权利不满足返回 `422 RIGHTS_VIOLATION`；
名额不足返回 `409 LICENSE_CAPACITY_EXCEEDED`。

### 换版、停止、退款、撤销

```text
POST /api/orders/{order_id}/switch-version
Body: {"version_id":"ver-nc-replaced-r2","reason":"改用登记替录"}

POST /api/orders/{order_id}/stop
Body: {"reason":"按立即停止裁定停止"}

POST /api/orders/{order_id}/refund/process
Body: {"reference":"REF-2026-001"}

POST /api/licenses/{license_id}/revoke
Body: {
  "reason": "片段权利撤销",
  "immediate_stop_ruling": true,
  "ruling_reference": "RULING-2026-001"
}
```

### 分账与关账

```text
POST /api/shows/{show_id}/share-agreements   # 登记/补签/更正分账协议
GET  /api/shows/{show_id}/share-agreements   # 剧目全部协议版本
GET  /api/share-agreements/{agreement_id}    # 单份协议详情
POST /api/settlements/close                  # 关账出付款清单（同截止幂等）
GET  /api/settlements                        # 账单列表
GET  /api/settlements/{bill_id}              # 冻结账单原文
```

## 文件结构

```text
app.py                         # 可选根入口：python3 app.py
radio_rights/
  util.py       # ISO/时长解析、地域规范化、时间格式化
  errors.py     # HTTP 领域错误
  storage.py    # SQLite schema、连接、PRAGMA
  evaluation.py # 片段/权利/叠层/必选区间解释性校验
  service.py    # 订单、事务名额规划、换版、退款、撤销、分账服务封装
  settlement.py # 分账协议、整数分拆分、关账账单与付款清单
  server.py     # stdlib ThreadingHTTPServer JSON API
  seed.py       # 多区域演示数据
  demo.py       # 端到端演示客户端与重启校验
tests/
  test_service.py
  test_settlement.py
scripts/
  demo.sh       # 重置、演示、重启、校验
run.sh          # 启动 API 服务
data/           # SQLite 数据文件（运行后生成）
```

服务默认数据库为 `data/radio_rights.db`；`scripts/demo.sh` 使用独立的
`data/demo.db`。删除数据库文件并重启即可重新种子化。
