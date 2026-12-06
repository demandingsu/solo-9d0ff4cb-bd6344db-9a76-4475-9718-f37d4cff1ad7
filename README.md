# 版画服务：收藏证换证与合购报价

本服务在原有「版画收藏证换证」流程之外，新增「多位作者合售一组版画」的
**合购报价**能力：柜台用在册画号选画，录入各幅标价、保底价与买家愿付总价
（全部整数分），服务按标价比例分摊折让、触底重分、整分最大余数取整；
各作者凭「报价单号 + 画号 + 所见金额」确认分到的金额，改价时锁定已确认
金额、其余重算，金额变了旧确认被退回；全数确认后开具收款单，凭单号可查
开单时的逐幅金额快照。两条业务线共用 FastAPI + SQLite + Docker Compose，
接口文档在 `/docs`。

## 启动

```bash
docker compose up --build
```

- 接口文档 / 演示入口：<http://localhost:8000/docs>（页面内有「合购报价」分组，可直接填参数点试）
- 健康检查：<http://localhost:8000/healthz>
- 数据库：容器内 `/data/exchange.db`，由命名卷 `exchange-data` 持久化；
  首次启动自动建表（含报价/收款单表），旧库升级无需迁移脚本
- 端到端演示脚本：`./demo.sh http://localhost:8000`（起服务后另开终端运行）。
  脚本前 8 段演示换证流程，第 9 段调用 `demo_quotes.py` 跑完整合购报价流程并带断言
- 合购报价可单独演示：`python3 -I demo_quotes.py http://localhost:8000`（仅用标准库）
- 演示辅助：compose 默认开启 `EXCHANGE_DEMO_CLOCK=1`，`POST /api/admin/clock/advance`
  可向前拨动时钟，在 `/docs` 里演示「清单到期 → 当场领证」；生产部署设 `EXCHANGE_DEMO_CLOCK=0` 即关闭

直接本地运行：

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
EXCHANGE_DB=/tmp/exchange.db .venv/bin/uvicorn app.asgi:app --port 8000
.venv/bin/pytest
```

## 业务一：收藏证换证（原有功能）

展位在断网前会事先下载「验号清单」，断网后只凭本地清单 + 画号 + 证号核对收藏证。

| 功能 | 接口 | 说明 |
| --- | --- | --- |
| 预置画作 | `GET /api/prints` | 启动时写入 4 件版画，各 1 张收藏证；合购报价也用这套在册画号 |
| 按画号批量取清单 | `POST /api/manifests` | 请求体 `print_nos` + `valid_seconds`，返回带 Ed25519 签名的清单包 |
| 签名公钥 | `GET /api/signing-key` | 展位离线验号所需 |
| 单画号取清单 | `GET /api/prints/{print_no}/manifest?valid_seconds=` | 便于在 `/docs` 直接点 |
| 本地验号 | `POST /api/verify` | 凭清单、画号、证号查验；清单到期即 410 拒绝，重放清单不需要联网查库 |
| 查看证状态 | `GET /api/certificates/{cert_no}` | 状态、挂失记录、换证结果或换证等待时间 |
| 挂失 | `POST /api/loss-reports` | 按旧证号挂失；重复挂失沿用原记录（`already_reported: true`） |
| 领取新证 | `POST /api/claims` | 有清单仍认旧证 → 返回 `exchange_wait`（最晚到期时间）；无 → 当场发新证 |

关键规则：

1. **清单签名**：Ed25519 签名覆盖清单正文（含 `expires_at`、`items` 与签发公钥）。
   公钥由 `GET /api/signing-key` 分发展位；展位用「本地清单 + 公钥 + 本地时间」即可离线验号。
   服务端复核时发现有效期被改、条目被加都会拒绝（422）。
2. **到期即拒绝**：`checked_at >= expires_at` 返回 410；临界时刻都不再认可。
3. **挂失后新清单去掉旧证**：导出的清单只收录 `status='active'` 的证。挂失与导出共用
   SQLite 写事务（`BEGIN IMMEDIATE`），并发时不会出现「挂了失却仍导出旧证」。
4. **换证等待时间**：只要某张**未到期**清单的条目里仍含旧证（不论它是挂失前还是挂失后导出），
   领取时就不发证，返回 `retry_at`（所有这类清单的最晚到期时间）与 `wait_seconds`。
5. **无等待即可领**：没有任何未到期清单认旧证时，当场生成新证号；新清单只含新证。
6. **重试幂等**：挂失重试返回同一 `loss_report_id` 与原挂失时间；领过证后再领返回同一新证号。
7. **密钥持久化**：首次启动生成 Ed25519 密钥对并写入 SQLite（也可用环境变量预置），重启后旧清单仍能验签。

## 业务二：合购报价（本次新增）

### 接口一览（标签「合购报价」）

| 功能 | 接口 | 请求要点 / 返回 |
| --- | --- | --- |
| 报价单列表 | `GET /api/quotes` | 各单状态、总价、确认进度、收款单号 |
| 创建报价 | `POST /api/quotes` | `{total_amount, items:[{print_no, list_price, reserve_price}]}`，201 返回逐幅分摊 |
| 查看报价 | `GET /api/quotes/{quote_no}` | 当前逐幅金额/折让/触底/确认状态与收款单摘要 |
| 改价（全量） | `PUT /api/quotes/{quote_no}` | 请求体同创建；画号集合不得变；锁已确认金额后重算 |
| 改价（别名） | `POST /api/quotes/{quote_no}/revise` | 同上，便于 `curl`/表单调用 |
| 作者确认 | `POST /api/quotes/{quote_no}/confirm` | 体 `{print_no, amount}`；`amount` 必须等于当前生效金额 |
| 三要素确认 | `POST /api/confirmations` 或 `POST /api/quotes/confirm` | 体 `{quote_no, print_no, amount}` |
| 开收款单 | `POST /api/quotes/{quote_no}/receipt` 或 `POST /api/receipts`（体 `{quote_no}`） | 全数确认后开具；重复调用返回原单 |
| 查收款单 | `GET /api/receipts/{receipt_no}` | 开单时逐幅金额快照 |

所有金额字段都是**整数分**（如 `1000` = 10.00 元），服务端不做任何浮点金额运算；
比例计算使用 `fractions.Fraction` 精确有理运算。

### 分摊规则（与题目逐条对应）

设一幅画的标价为 `L`、保底价为 `R`（`0 ≤ R ≤ L`），买家愿付总价为 `T`，
整组画标价合计 `ΣL`、保底合计 `ΣR`。

1. **可行区间**：`ΣR ≤ T ≤ ΣL`。每幅分摊金额 `A_i` 必须满足 `R_i ≤ A_i ≤ L_i`，
   且 `Σ A_i = T`。`T` 超出区间时 `POST /api/quotes` 返回 **422 `total_out_of_range`**，
   错误体带回 `min_total=ΣR`、`max_total=ΣL` 与 `feasible_range`，且不落任何数据。
2. **按标价比例摊折让**：总折让 `D = ΣL − T`，先按 `d_i = D·L_i / ΣL` 比例分配
   （即每幅按同一折让率从标价往下让）。
3. **触底重分**：每幅最多能让 `C_i = L_i − R_i`。若某幅按比例应摊的折让达到 `C_i`，
   该幅**触底**：折让锁定为 `C_i`、分摊金额正好等于保底价；剩余折让在「还能降价的画」
   之间按各自**新的标价合计**重新比例分摊。迭代直到没有新的触底幅。
4. **折让只记整分 + 最大余数**：精确折让先向下取整；设取整后还差 `r` 分
   （`r` 为各小数部分之和的整数部分，必小于幅数），给小数部分最大的 `r` 幅
   **各多减一分**（即其分摊金额再少一分）；小数部分相同按**画号升序**决胜。
   取整后仍严格满足 `0 ≤ d_i ≤ C_i` 与 `Σ d_i = D`。

**算例**（预置三画，单位分）：

| 画号 | 作者 | 标价 L | 保底 R | 可降 C | 分摊 A | 折让 d | 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| PR-001 | 林之远 | 1000 | 900 | 100 | 900 | 100 | 触底 |
| PR-002 | 沈砚 | 1000 | 500 | 500 | 750 | 250 | 比例重分 |
| PR-003 | 顾青 | 1000 | 500 | 500 | 750 | 250 | 比例重分 |

`T=2400` → `D=600`；首轮每幅比例份额 200，PR-001 只能让 100 先触底；
剩 500 由 PR-002/PR-003 按标价 1:1 重分，各让 250。合计 `900+750+750=2400`。

**平局算例**：两幅同标价 1000、无保底、`T=1333`（`D=667`），精确份额各 333.5；
取整余 1 分且小数相同，按画号升序 PR-001 多减一分 → 折让 `[334,333]`、金额 `[666,667]`。

### 改价与确认语义（核心状态机）

- 报价单状态：`open`（可改价、可确认）→ `receipted`（已开收款单，归档，改价返回 409）。
- **改价** `PUT /api/quotes/{quote_no}` 全量提交新的各幅 `list_price/reserve_price`
  与新 `total_amount`，画号集合必须与原单一致（增减画请新建报价单，否则 422
  `quote_print_set_changed`）。
- 改价时，**已确认行的金额作为锁定值 `K` 原样保留**（`confirmed_amount` 不变）；
  其余未确认行把「新总价 − 锁定金额合计」作为目标总额，用上面同一套
  「比例摊折让 → 触底重分 → 最大余数」规则重算（锁定行若改了标价/保底，其折让按
  `新标价 − K` 记账，但金额 `K` 不动）。
- 若新价格区间装不下某个锁定金额（`K` 不在新 `[R, L]` 内），或未锁定部分的目标
  总额超出其可行区间，返回 **422**（`locked_amount_out_of_range` /
  `total_out_of_range`，带回整单 `feasible_range`）。**所有校验与计算都在写库前
  完成，失败随事务回滚，原报价、原确认与时间戳原样保留**（有测试逐字段核对）。
- **作者确认**携带「所见金额」：服务端在 `BEGIN IMMEDIATE` 事务内读取该幅**当前生效
  金额**并与提交值比较：
  - 一致 → 置 `confirmed=1`、写 `confirmed_amount=金额` 与确认时间；此后改价锁定该金额。
  - 不一致（典型情形：作者看了旧金额后柜台改价重算）→ **409 `amount_changed`**，
    错误体带回 `seen_amount` 与 `current_amount`，不写确认；作者刷新报价单后按新金额再确认。
  - 同一作者对同一金额重复确认 → 幂等返回 `already_confirmed: true`。
- **开收款单**：仅当全部行 `confirmed=1` 时允许；否则 409 `not_all_confirmed` 并带
  `pending_print_nos`。开单时把每幅的画号/作品/作者/标价/保底/金额/折让/触底标记
  序列化为 `receipts.items_json` **快照**，并把报价单置为 `receipted`。
  - `GET /api/receipts/{receipt_no}` 永远返回开单时刻的逐幅金额；
  - 对同一报价重复 `POST .../receipt` 返回同一收款单号（`already_issued: true`）；
  - 收款单开出后改价返回 409 `quote_receipted`，快照不受任何影响。

### 错误码速查

| HTTP | `error` | 触发条件 |
| --- | --- | --- |
| 404 | `print_not_found` | 报价含未在册画号 |
| 404 | `quote_not_found` / `quote_item_not_found` / `receipt_not_found` | 单号/画号不存在 |
| 422 | Pydantic 校验错误 | 金额为负、保底价高于标价、画号重复、列表为空等 |
| 422 | `total_out_of_range` | 总价不在可行区间（响应含 `feasible_range`） |
| 422 | `reserve_above_list` / `duplicate_print_in_quote` 等 | 分摊器输入非法 |
| 422 | `locked_amount_out_of_range` | 改价后新区间装不下已确认金额，改价失败且原单保留 |
| 422 | `quote_print_set_changed` | 改价请求增减了画号 |
| 409 | `amount_changed` | 确认金额与当前生效金额不一致（附 `seen_amount`/`current_amount`） |
| 409 | `not_all_confirmed` | 尚有作者未确认就开收款单（附 `pending_print_nos`） |
| 409 | `quote_receipted` | 已开收款单后仍尝试改价 |

### 预置数据

| 画号 | 作品 | 作者 | 证号 |
| --- | --- | --- | --- |
| PR-001 | 晨雾中的桥 | 林之远 | C-001-A |
| PR-002 | 潮汐图 | 沈砚 | C-002-A |
| PR-003 | 旧城窗影 | 顾青 | C-003-A |
| PR-004 | 雪夜鹿群 | 周牧 | C-004-A |

合购报价不预置价格：每次建单由柜台按实际商谈填写各幅标价与保底价；画号必须来自上表。

## 存储与并发

- 全部状态在 SQLite（WAL 模式、外键开启）。新增表：`quotes`、`quote_items`、
  `receipts`，与原有 `prints/certificates/loss_reports/manifests/settings` 共存；
  `Store` 启动时 `CREATE TABLE IF NOT EXISTS`，已有数据库直接重启即升级。
- 所有报价写操作（建单/改价/确认/开单）都走 `Store.transaction()` 的
  `BEGIN IMMEDIATE` + 进程内串行锁；响应视图在同一事务连接内组装，保证
  「响应即本次写入」，并发改价/确认不会交错出不一致状态。
- 收款单快照以 JSON 落库，重启后 `GET /api/receipts/{no}` 与报价确认状态均一致
  （有重启一致性测试）。

## 测试

`tests/` 共 **50** 个用例全部通过（原有 26 + 新增 `tests/test_quotes.py` 24）：

- 原有：批量清单与有效秒数、到期边界、清单外证号、签名篡改、挂失幂等、等待时间取最晚
  到期、挂失后导出不认旧证、导出/挂失并发、重启一致性。
- 新增分摊纯函数：等额整分、最大余数给小数最大幅多减一分、同分按画号升序、
  余 2 分给前两幅、小数大小优先、单幅边界、多幅连续触底迭代重分、触底后余数平局、
  越界返回区间、保底高于标价、锁定金额越界、锁定后其余重算、3000 组随机不变量。
- 新增 HTTP 全链路：建单分摊与视图/列表、越界不落库、未知画号/坏价格/重复画号、
  确认幂等与三要素端点、**改价锁确认 + 旧金额 409 退回 + 按新金额确认**的完整时间线、
  **改价失败逐字段保留原报价**（含锁定金额被新保底挤出区间、增减画号）、
  未全确认不能开单、收款单快照与重复开单幂等、**同库重启后快照/确认一致**、
  41 线程并发改价的合计与区间不变量、别名端点。

运行：

```bash
.venv/bin/pytest            # 全部 50 个
.venv/bin/pytest tests/test_quotes.py -q
```

另：`demo_quotes.py` 对运行中的服务做 26 项断言的端到端演示，已在本地用
`uvicorn app.asgi:app`（与 Docker CMD 相同的启动方式）实测通过。
