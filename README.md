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

运行自动化测试（含 4 线程并发抢名额、8 线程并发同截止关账幂等、分账拆分/结转/
重启续算，以及发行交接的进程内规则测试与真实 HTTP + 后端重启 E2E，共 44 项）：

```bash
python3 -m unittest discover -s tests -v

# 发行交接专项
python3 -m unittest tests.test_distribution -v
python3 -m unittest tests.test_distribution_http -v
```

跨平台独家发行交接（可恢复换台/首次上线、模拟平台故障与裁定下架）的一键演示见
下文「跨平台独家发行交接」一节，或直接运行 `./scripts/distribution_demo.sh`。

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

# 跨平台独家发行交接（详见下文「跨平台独家发行交接」一节）
GET  /api/distribution/platforms
POST /api/distribution/platforms
GET  /api/distribution/requests
POST /api/distribution/requests            # 同一入口受理换台与首次上线（编号幂等）
GET  /api/distribution/requests/{request_id}
POST /api/distribution/requests/{request_id}/advance
POST /api/distribution/requests/{request_id}/cancel
POST /api/distribution/advance              # 推进全部未结束请求与未结案裁定
POST /api/distribution/receipts              # 接收/重送合作方回执信封
GET  /api/distribution/rulings
POST /api/distribution/rulings
GET  /api/distribution/rulings/{ruling_id}
POST /api/distribution/rulings/{ruling_id}/advance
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

## 跨平台独家发行交接（可恢复编排 + 本地模拟平台）

发行团队把一部广播剧在某地区的独家播放从一家合作平台换到另一家，或用同一入口
安排首次上线。该子系统在现有权利后端之上新增一套**可恢复的交接编排**，并配套
一个独立进程的**本地模拟合作平台**（不接真实合作方）。它与收听订单/名额体系
完全解耦：发行交接不写 `order_license_slots`，不占用收听订单的许可名额。

### 一键演示（含真实重启与 97 项断言）

```bash
cd /workspace
./scripts/distribution_demo.sh
# 默认 API=http://127.0.0.1:8100  模拟平台=http://127.0.0.1:8101
# 可用 API_PORT / MOCK_PORT / DB 环境变量覆盖
```

脚本会：重置 `data/distribution.db` → 启动模拟平台（预置 6 个槽位的实际在播状态）
→ 启动后端 → 运行 phase1（受理、编号幂等/复用拒绝、槽位互斥、同平台拒绝、
注入“旧下架已执行但回执丢失”并写检查点）→ **杀掉后端进程并用同一 SQLite 重启**
→ 运行 phase2：重启后经接口续跑、平台离线（指令未执行）→恢复重发、回执延迟与
重送、平台独立提交可播、独家交接完成；随后演示立即停止裁定的多平台追踪与栅栏
防护、目标许可失效的两种终止策略、普通撤销后迟到成功回执不得标成功。最终全部
断言通过，并以**模拟平台自身维护的实际可播状态**核对结果。

也可以手动起两个进程后跑单进程全流程：

```bash
python3 -m radio_rights.mock_platform --host 127.0.0.1 --port 8101 --seed-world &
python3 -m radio_rights.server --host 127.0.0.1 --port 8100 --db data/distribution.db --reset &
python3 -m radio_rights.distribution_demo --base-url http://127.0.0.1:8100 \
    --mock-url http://127.0.0.1:8101 --phase all
```

自动化测试（确定性服务层 + 真实 HTTP/重启两层，共 21 项）：

```bash
python3 -m unittest tests.test_distribution -v       # 进程内模拟平台核心，覆盖全部规则与故障
python3 -m unittest tests.test_distribution_http -v  # 真实双 HTTP 服务 + 后端重启 + 故障注入
python3 -m unittest discover -s tests -v             # 全部 44 项（含原有订单/分账测试）
```

### 领域规则与状态机

发行请求 `distribution_requests` 提交字段：`id`（请求编号，客户端指定）、
`show_id`、`territory`、`target_platform_id`、`version_id`（剪辑版）、
`play_deadline_at`（播放截止时刻，ISO-8601；也接受 `play_deadline_ms`）、
可选 `reason`。

1. **合规沿用同一套判定**：提交时用 `evaluation.evaluate_payload` 按
   `territory + as_of=现在 + rights_deadline=播放截止` 检查地域、源范围、
   署名、必选场次覆盖与许可期限；不通过返回 `422 RIGHTS_VIOLATION` 及分段报告。
   每个分段每一层 item 实际选中的许可（`auto_license_id`，优先 item 的
   `selected_license_id`）连同许可快照（地域、有效期、撤销状态、署名要求）
   存入 `adopted_licenses`，并完整保存合规报告——**每一层实际采用的许可都可查**。
2. **当前平台由合作方实际状态发现**：提交时读取所有已登记模拟平台的
   `GET /mock/.../state`，统计 `(show_id, territory)` 上 `playable=true` 的槽位：
   - 恰好一家且就是目标 → `409 TARGET_SAME_AS_CURRENT`（换台目标须与当前平台不同）；
   - 多于一家 → `409 EXCLUSIVITY_VIOLATION`（同一剧目同一地区至多一家实际可播）；
   - 一家旧平台且不同于目标 → `kind=handover`；没有在播 → `kind=first_launch`。
3. **槽位互斥**：`distribution_requests` 上有部分唯一索引
   `UNIQUE(show_id, territory) WHERE status='in_progress'`，配合
   `BEGIN IMMEDIATE` 预检，保证同一剧目+地区同一时间只受理一项未结束请求；
   并发提交只有一项成功（`ACTIVE_DISTRIBUTION_EXISTS`）。
4. **编号幂等**：相同 `id` + 相同参数哈希重送返回原请求（HTTP 200，`created=false`）；
   相同编号携带不同参数返回 `409 REQUEST_ID_REUSED`。
5. **分阶段推进**（`POST .../advance` 或全局 `POST /api/distribution/advance`，
   每次调用做一个收敛步骤；所有进度在 SQLite，重启后可继续）：

   ```text
   submitted
     → 重新核实目标授权（每次推进都重跑合规判定）
     → handover：交办旧平台 delist（先核实目标授权后才交办旧版下架）
     → 等待「平台回执 executed + 平台独立提交的实际 playable=false」双确认
     → 再次重新核实目标授权 → 交办目标平台 list（指令固化 adopted_licenses）
     → 等待「回执 executed + 平台独立提交 playable=true」双确认
     → 全槽位独家复核（目标在播、旧版不播、playable 恰为 1）
     → completed
   ```

   中间停播是允许的：旧下架未确认前绝不会交办目标上架；目标未被观察到
   `playable=true` 前绝不会 `completed`。播放截止已过则拒绝/终止
   （`play_deadline_exceeded`），模拟平台对超过截止的 list 指令也会拒绝。

### 指令、回执与栅栏（可恢复的关键）

- 每条平台指令在 `distribution_commands` 有持久行，使用**确定性幂等 `command_id`**
  （请求级 `CMD-{request_id}-{LIST|DELIST}-A{n}`；裁定级含平台+槽位指纹）。
  发送前先落库为 `planned`；HTTP 结果不明（离线、连接断开、回执响应丢失）记为
  `in_flight` 并保存 `last_error`；下次推进先 `GET .../commands/{command_id}`
  轮询回执，查无此指令则用同一 `command_id` 幂等重发——模拟平台对重复
  `command_id` 只返回原指令/原回执，不重复执行。
- 每条指令带按 `(platform_id, listing_key)` 单调递增的 `fence_seq`；模拟平台侧
  对 `fence < generation` 的迟到旧指令返回 `stale` 且不改状态；发行服务收到
  旧 fence 回执时同样置 `superseded/stale_ignored` 并写
  `stale_receipt_ignored` 事件。**迟到的旧指令/旧回执不能推翻已确认下架，
  也不能把已取消目标标为成功**（取消/终止后的请求不再进入完成转移）。
- 模拟平台的 `playable` 是**独立提交的合作方事实**：指令执行只写发布/下架记录，
  可播状态由 `POST /mock/platforms/{pid}/listings/playable` 单独上报；服务的
  确认必须同时看到回执与该实际状态。发行服务的数据库事务回滚只影响自己的表，
  无法撤销模拟平台已经执行的操作（测试与演示都直接读取模拟平台状态佐证）。
- `POST /api/distribution/receipts` 接收合作方回执信封（或直接转发 mock 回执
  JSON），与轮询走同一套幂等应用/栅栏逻辑，可用于回执回调或人工重送。

请求详情 `GET /api/distribution/requests/{id}` 包含：`adopted_licenses`
（每层许可+快照）、完整 `compliance_report_summary` 与 `last_recheck`、
`commands`（含状态/尝试次数/回执/错误）、`confirmations`（实际已确认的上下架
事实）、`pending_verification`（仍待核实事项及下一步 needs）、`events` 审计流、
`live_slot_state` 与 `exclusivity`（实时读取各平台实际状态）。

### 普通撤销、许可失效终止与立即停止裁定

- **普通撤销** `POST /api/distribution/requests/{id}/cancel`：请求置 `cancelled`
  （终态，重复撤销 409）。**不要求撤下已在播版本**，也不新交办任何指令；
  已发出的指令仍由全局/单请求推进继续轮询核对。若目标在取消后才被平台确认
  可播，请求保持 `cancelled`，详情如实展示合作方真实状态，绝不产生
  `handover_completed`。
- **目标许可失效**（重新合规判定出现 `LICENSE_REVOKED`/`LICENSE_EXPIRED_*`
  等）时请求置 `terminated`，`terminated_reason=target_license_invalid`，
  并按是否已交办旧下架分别处理（`termination_detail.old_delist_ordered`）：
  - 尚未交办旧下架：合规旧版可继续保留在播，不自动下架；
  - 已交办旧下架：继续核对到确认不可播，**不自动恢复**旧版，也不交办目标。
- **附立即停止裁定的撤销**仍走原有 `POST /api/licenses/{id}/revoke`
  （`immediate_stop_ruling=true`、`ruling_reference`）；撤销事务提交后，发行
  子系统自动建立 `distribution_rulings` 追踪案并首轮推进。也可对已撤销的
  裁定许可调用 `POST /api/distribution/rulings` 建案、
  `POST /api/distribution/rulings/{id}/advance` 推进。追踪案枚举两类目标：
  1. 各模拟平台上 `playable=true` 且许可快照/指令 `license_ids` 包含该许可的
     **在播版本**（可跨剧目区域、跨平台，如种子中 `lic-dr-old` 在 R-CN/R-HK
     两个区域各有在播版）；
  2. 我们已交办、引用该许可但仍无确定结论的 **list 上架指令**。

  对每个目标交办更高栅栏的 delist 并核对到 `confirmed_down`，同时等来源上架
  指令回执有结论；全部目标确认不可播后裁定案 `resolved`。此后若某交接请求的
  目标版本仍满足合规（如改用未被裁定的登记替录许可 `lic-dr-new`），继续调用
  advance 即可完成交接——演示场景 B 完整覆盖“旧版按裁定下架后，仍符合许可的
  目标继续交接”。

### 接口用法（curl 示例）

先启动模拟平台（默认 8101，启动时自动播种演示世界）与后端（默认 8000；
发行演示用 8100 + `data/distribution.db`）：

```bash
python3 -m radio_rights.mock_platform --host 127.0.0.1 --port 8101 --seed-world
python3 -m radio_rights.server --host 127.0.0.1 --port 8100 --db data/distribution.db --reset
```

登记模拟平台端点（测试/演示也可由脚本自动登记）：

```bash
curl -sS -X POST http://127.0.0.1:8100/api/distribution/platforms \
  -H 'Content-Type: application/json' \
  -d '{"id":"plat-shenghuo","name":"声活FM（模拟）","base_url":"http://127.0.0.1:8101"}'

curl -sS http://127.0.0.1:8100/api/distribution/platforms | python3 -m json.tool
```

提交换台（首次上线用同一入口，系统按当前实际状态自动判定 `kind`）：

```bash
curl -sS -X POST http://127.0.0.1:8100/api/distribution/requests \
  -H 'Content-Type: application/json' \
  -d '{
    "id": "DIST-EXAMPLE-001",
    "show_id": "show-dist-harbor",
    "territory": "CN",
    "target_platform_id": "plat-shenghuo",
    "version_id": "ver-dh-new",
    "play_deadline_at": "2027-12-05T12:00:00Z",
    "reason": "独家从云栖听书换到声活FM"
  }' | python3 -m json.tool
# 201 新建；同编号同参数重送 → 200 原请求；同编号异参数 → 409 REQUEST_ID_REUSED
```

查询进度与待核实事项；手动推进/全局推进；普通撤销：

```bash
curl -sS http://127.0.0.1:8100/api/distribution/requests/DIST-EXAMPLE-001 | python3 -m json.tool
curl -sS -X POST http://127.0.0.1:8100/api/distribution/requests/DIST-EXAMPLE-001/advance
curl -sS -X POST http://127.0.0.1:8100/api/distribution/advance
curl -sS -X POST http://127.0.0.1:8100/api/distribution/requests/DIST-EXAMPLE-001/cancel \
  -H 'Content-Type: application/json' -d '{"reason":"发行计划调整"}'
```

模拟平台侧控制（测试/演示充当合作方与故障注入；这些路由只在 mock 进程上）：

```bash
# 下一条指令：丢弃已执行后的回执响应（已执行但回执丢失）
curl -sS -X POST http://127.0.0.1:8101/mock/control -H 'Content-Type: application/json' \
  -d '{"platform_id":"plat-yunting","next_command_fault":"drop_response"}'
# 下一条指令延迟 500ms 执行（回执延迟）；或平台离线/恢复（指令未执行→重试）
curl -sS -X POST http://127.0.0.1:8101/mock/control -H 'Content-Type: application/json' \
  -d '{"platform_id":"plat-shenghuo","next_command_fault":"delay_execution","delay_ms":500}'
curl -sS -X POST http://127.0.0.1:8101/mock/control -H 'Content-Type: application/json' \
  -d '{"platform_id":"plat-shenghuo","online":false}'
curl -sS -X POST http://127.0.0.1:8101/mock/control -H 'Content-Type: application/json' \
  -d '{"platform_id":"plat-shenghuo","online":true}'
# 平台独立提交实际可播状态（上架确认的最后一步）
curl -sS -X POST http://127.0.0.1:8101/mock/platforms/plat-shenghuo/listings/playable \
  -H 'Content-Type: application/json' \
  -d '{"listing_key":"show-dist-harbor::CN","playable":true,"note":"媒体管线开播"}'
# 查合作方实际状态/聚合独家视图/指令回执
curl -sS 'http://127.0.0.1:8101/mock/aggregate?show_id=show-dist-harbor&territory=CN'
curl -sS http://127.0.0.1:8101/mock/platforms/plat-yunting/commands/CMD-DIST-EXAMPLE-001-DELIST-A1
```

附立即停止裁定（原有撤销接口；响应内带 `distribution_ruling` 追踪案）：

```bash
curl -sS -X POST http://127.0.0.1:8100/api/licenses/lic-dr-old/revoke \
  -H 'Content-Type: application/json' \
  -d '{"reason":"立即停止传播裁定","immediate_stop_ruling":true,
       "ruling_reference":"RULING-DIST-2026-12-009"}'
curl -sS http://127.0.0.1:8100/api/distribution/rulings | python3 -m json.tool
```

### 发行演示种子数据

`radio_rights/distribution_seed.py` 在标准种子中追加三个剧目与三家模拟平台
（平台端点默认指向 `http://127.0.0.1:8101`，可经登记接口改到临时端口）：

- `show-dist-harbor`《雾港夜航》：两段必选语料；旧版 `ver-dh-old` 用
  `lic-dh-old-1/2`（CN/HK/TW，云栖/吉雨在播种子）；目标 `ver-dh-new` 用
  `lic-dh-new-1` + 登记替录许可 `lic-dh-new-2`；另有专属易失许可
  `lic-dh-fragile-2`/`lic-dh-fragile-a` 与版本 `ver-dh-fragile`/`ver-dh-fragile-a`
  用于许可失效终止分支。
- `show-dist-ruling`《潮声裁定》：`lic-dr-old`（CN/HK/TW，附裁定撤销）在
  R-CN（云栖）、R-HK（吉雨）有实际在播种子，R-TW 用于“结果不明上架”；
  `lic-dr-new` + `ver-dr-new` 是裁定后仍合规的续接目标。
- `show-dist-cancel`《午夜调频》：普通撤销与迟到回执防护场景。
- 模拟平台 `mock_platform.seed_world` 把上述 6 个槽位的 `playable=true` 状态
  与种子指令写入模拟平台自己的内存状态（独立边界）。

## 并行剪辑合稿工作区

同一部广播剧常由多名剪辑师并行校订。本工作区让制作组收集基于旧稿的改稿提案，
把互不冲突的提案合并成一份可交付的新剪辑版，而无需音频编解码（只处理已登记录音片段
和剪辑元数据）。

### 一键演示与可复跑测试

```bash
cd /workspace
./scripts/merge_demo.sh        # 启动独立端口 + 真实 HTTP 全流程（含并发合稿）
python3 -m unittest tests.test_merge -v        # 28 项服务层规则测试
python3 -m unittest tests.test_merge_http -v   # 2 项真实 HTTP E2E（含现有下单接口）
python3 -m unittest discover -s tests -v       # 全部 74 项
```

`scripts/merge_demo.sh` 会用 `data/merge.db` 起一个 HTTP 服务、逐条调用下列接口并打印
断言结果；脚本是幂等的，可反复运行（默认 `--reset` 重置数据库，可用 `--db` / `--port`
覆盖）。

### 领域规则

- **时间轴**：工作区从一份现有剪辑版（`base_version_id`）开始，生成第 1 稿。时间轴从
  **0 毫秒**开始、连续无空隙。每段可有多层；每层的源区间与所在成品段**等长**（播放速度
  不变）。稿件不可变，按 `version_no`（1、2、3……）查询。
- **提案**：提交后内容固定（同一 `id` 重送同内容幂等、异内容 400）。提案包含
  `base_draft`（出发稿件的稿号或稿件 ID）和一组**互不重叠**的成品时间区间
  `[start_ms, end_ms)`（含起点、不含终点）；相邻端点不算重叠。每个区间可：
  - `replace`：换入带署名的多层 `pieces`（每层 `clip_id` + `source_start_ms`/`source_end_ms`，
    层间等长，范围须在 clip 内；换入时长可与原区间不同）；
  - `delete`：删去该区间。
- **切开段**：区间落在段内时，切开一段，各层保留部分的源起止按各自的源偏移切齐，
  原署名随保留部分迁移（拆分不改变内容身份，仅裁剪偏移）。
- **合稿**：只有当前**已签核**的提案能合入，且每份提案最多合入一次（重复合入 400）。
  合稿后的时间轴仍连续，且**至少保留一段**（删空则 400）。
- **冲突**：旧稿提案要动的原有内容若在出发稿之后已被其它已合入提案换掉或删掉，则
  指出**冲突区间**与**相关提案编号**，**整份提案都不合入**（返回 409，提案置
  `conflicted`）。即使后来又把相同录音加了回来，仍算冲突。相邻区间不算冲突。
  出发稿之后的改动若只让这些原有内容**挪了位置**，合稿会在**当前位置**处理它们。
- **并发**：合稿使用 `BEGIN IMMEDIATE` 串行化。互不冲突的并发提案都会成功（各生成
  一稿），彼此冲突的并发提案只有一份成功、另一份返回冲突。
- **签核**：审片员按提案编号 `approve` / `withdraw`。撤回不回滚已合入的剪辑。
- **交付**：指定**预期当前稿**、地区和授权截止。拒绝条件：
  - 预期稿已过时（`STALE_DRAFT`）；或
  - 当前稿内仍保留的换入素材，其**来源提案的签核已撤回**（`DELIVERY_BLOCKED`，详情
    `missing_signoffs` 指出缺哪份签核）；或
  - 现有剪辑合规校验未通过（`DELIVERY_COMPLIANCE_FAILED`，422，沿用
    `evaluation.evaluate_payload`）。
  素材仅因前面增删而**挪动**时仍沿用原提案签核；某提案换入的素材被后续已签核改稿
  **全部替掉或删掉**后，该提案签核不再影响交付。工作区初始素材无需补签。
  成功交付返回**新成品版本编号**，可直接供现有下单（`POST /api/orders`）与发行接口使用。
  历次已交付成品保持原样，原订单与发行照常运行。
- **交付并发的完整性**：交付在单个 `BEGIN IMMEDIATE` 事务内复核预期稿、签核与合规并
  写入成品，因此与合稿/签核变更并发时，结果对应某一完整状态。

### 接口说明

所有请求/响应均为 JSON；错误格式同其它接口
`{"error":{"code":"...","message":"...","details":{...}}}`。

```text
POST /api/merge/workspaces
    创建合稿工作区并发第 1 稿。
    Body: {"show_id":"show-night-corridor","base_version_id":"ver-nc-original",
           "id":"WS-01"(可选), "title":"…"(可选)}
    返回 201：{"id","show_id","base_version_id","current_draft_id",
              "current_version_no":1,"draft_count",...}

GET  /api/merge/workspaces                  # ?show_id=… 过滤
GET  /api/merge/workspaces/{ws}             # 工作区详情（含当前稿号/计数）

GET  /api/merge/workspaces/{ws}/drafts      # 历次稿件（按 version_no）
GET  /api/merge/workspaces/{ws}/drafts/{n}  # 按稿号 n 或稿件 ID 查稿；n=current
    # 稿件详情含连续时间轴、每段 attribution、每段 pieces（clip/源区间/origin_proposal_id）

POST /api/merge/workspaces/{ws}/proposals
    Body: {"id":"P-01"(可选),"base_draft":1,"title":"…","note":"…",
           "ranges":[
             {"start_ms":120000,"end_ms":190000,"action":"replace",
              "attribution":"署名：回声实验室；登记号 REG-…",
              "pieces":[{"clip_id":"clip-nc-repl-talk2",
                         "source_start_ms":0,"source_end_ms":70000}]},
             {"start_ms":45000,"end_ms":120000,"action":"delete"}]}
    返回 201 完整提案（内容固定）。

GET  /api/merge/workspaces/{ws}/proposals
GET  /api/merge/workspaces/{ws}/proposals/{pid}
POST /api/merge/workspaces/{ws}/proposals/{pid}/approve   Body:{"reviewer":"审片员"}
POST /api/merge/workspaces/{ws}/proposals/{pid}/withdraw  Body:{"reviewer":"审片员"}
POST /api/merge/workspaces/{ws}/proposals/{pid}/merge
    返回 200：{"proposal":…,"draft":{新稿件详情}}；409 MERGE_CONFLICT / MERGE_SIGNOFF_REQUIRED

GET  /api/merge/workspaces/{ws}/delivery-status
    # 每段来自哪些提案（provenance）、当前是否可交付、缺哪份签核（missing_signoffs）
POST /api/merge/workspaces/{ws}/delivery-plan
    # 只预检：Body 同 deliver；返回签核快照与合规报告
POST /api/merge/workspaces/{ws}/deliver
    Body: {"expected_draft":2,"territory":"CN",
           "rights_deadline":"2027-12-04T12:00:00Z"(或 rights_deadline_ms),
           "title":"…"(可选),"version_id":"…"(可选)}
    返回 201：{"delivery":{"version_id","delivery_no","signoffs",...},"version":{完整成品}}
    拒绝：409 STALE_DRAFT / DELIVERY_BLOCKED；422 DELIVERY_COMPLIANCE_FAILED

GET  /api/merge/workspaces/{ws}/deliveries  # 历次交付（冻结的成品版本号）
```

最小的 `curl` 流程：

```bash
WS=http://127.0.0.1:8000/api/merge/workspaces
curl -sS -X POST $WS -H 'Content-Type: application/json' \
  -d '{"id":"WS-01","show_id":"show-night-corridor","base_version_id":"ver-nc-original"}'

curl -sS -X POST $WS/WS-01/proposals -H 'Content-Type: application/json' -d '{
  "id":"P-01","base_draft":1,
  "ranges":[{"start_ms":120000,"end_ms":190000,"action":"replace",
    "attribution":"第二轮替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室；出演：何听。",
    "pieces":[{"clip_id":"clip-nc-repl-talk2","source_start_ms":0,"source_end_ms":70000}]}]}'

curl -sS -X POST $WS/WS-01/proposals/P-01/approve \
  -H 'Content-Type: application/json' -d '{"reviewer":"审片员-甲"}'
curl -sS -X POST $WS/WS-01/proposals/P-01/merge
curl -sS $WS/WS-01/delivery-status
curl -sS -X POST $WS/WS-01/deliver -H 'Content-Type: application/json' -d '{
  "expected_draft":2,"territory":"CN","rights_deadline":"2027-12-04T12:00:00Z"}'
```

### 合稿演示种子与文件

- 新建文件 `radio_rights/merge.py`（工作区、提案、签核、合稿引擎与交付）
- `storage.py` 新增 10 张表：`merge_workspaces`、`merge_drafts`、`merge_draft_pieces`、
  `merge_proposals`、`merge_proposal_ranges`、`merge_proposal_range_pieces`、
  `merge_approvals`、`merge_approval_events`、`merge_insertions`、`merge_removals`、
  `merge_deliveries`
- `server.py` 新增上述 `/api/merge/...` 路由；`service.py` 以懒加载包装
  `RadioService.merge`
- `scripts/merge_demo.sh`、`tests/test_merge.py`、`tests/test_merge_http.py`

## 文件结构

```text
app.py                         # 可选根入口：python3 app.py
radio_rights/
  util.py       # ISO/时长解析、地域规范化、时间格式化
  errors.py     # HTTP 领域错误
  storage.py    # SQLite schema、连接、PRAGMA（含发行交接 7 张表与槽位部分唯一索引）
  evaluation.py # 片段/权利/叠层/必选区间解释性校验
  service.py    # 订单、事务名额规划、换版、退款、撤销、分账服务封装
  settlement.py # 分账协议、整数分拆分、关账账单与付款清单
  distribution_seed.py # 发行交接固定目录：剧目/剪辑版/许可/平台 ID 与种子数据、模拟世界规格
  distribution.py      # 可恢复发行交接编排：请求状态机、幂等指令/栅栏回执、裁定追踪、HTTP/进程内网关
  mock_platform.py     # 本地模拟合作平台：独立实际可播状态、指令日志、栅栏、故障注入与 HTTP 服务
  server.py     # stdlib ThreadingHTTPServer JSON API（订单/分账/发行交接路由）
  seed.py       # 多区域演示数据（含发行交接目录）
  demo.py       # 端到端演示客户端与重启校验（收听订单/分账）
  distribution_demo.py # 发行交接两阶段演示客户端（配合 scripts/distribution_demo.sh）
tests/
  test_service.py             # 订单/名额/换版/裁定/退款服务测试
  test_settlement.py          # 分账/关账测试
  test_distribution.py        # 发行交接服务层 17 项（进程内模拟平台，全规则+故障+重启）
  test_distribution_http.py   # 发行交接真实 HTTP 双服务 4 项（含后端重启与故障注入）
scripts/
  demo.sh                  # 原有订单/分账一键演示（重置、演示、重启、32 项校验）
  distribution_demo.sh     # 发行交接一键演示（模拟平台+后端+重启+97 项断言）
run.sh          # 启动 API 服务
data/           # SQLite 数据文件（运行后生成，*.db 已 gitignore）
```

服务默认数据库为 `data/radio_rights.db`；`scripts/demo.sh` 使用独立的
`data/demo.db`，`scripts/distribution_demo.sh` 使用 `data/distribution.db`。
删除数据库文件并重启即可重新种子化。

运行全部测试（44 项，含并发名额与真实 HTTP 发行交接）：

```bash
python3 -m unittest discover -s tests -v
```
