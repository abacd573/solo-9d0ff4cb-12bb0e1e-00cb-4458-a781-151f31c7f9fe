# Shared Deployment Release Rehearsal

一个用 FastAPI + SQLite 实现的发版前归属演练服务，模拟“应用发布器”和“平台发布器”修改同一个 Kubernetes Deployment 时的字段共管、退出、冲突退回和显式接管；并提供一个**只读的“单节点故障 → 预留空槽”试算 API**，回答“小集群要留多少空槽，才能在任一节点故障后补齐副本”。

- 归属演练配置范围严格限定为 `replicas`（副本数）和 `images.<容器名>`（按容器名区分的镜像）。
- 空槽试算最多选 8 个 Deployment、6 台节点、每台最多留 3 槽，目标副本数从**同一个已提交的 SQLite 快照事务**读取；详见下文[「单节点故障空槽试算（只读 API）」](#单节点故障空槽试算只读-api)。

## 核心规则

1. **同值共管**：当前字段已有管理方时，如果新管理方提交完全相同的值，则把该管理方加入归属列表。
2. **省略即退出**：每份声明是该管理方“当前仍管理字段”的完整集合。新声明省略（或显式传 `null`）其当前管理的字段时，该管理方退出此字段。
3. **最后一方退出才删除**：共管字段的一方退出后，只要还有其他管理方，合并配置和当前值保留；最后一个管理方退出时，才从合并配置中删除字段。
4. **他方改值整份退回**：如果提交值与最新已生效值不同，且字段还有提交方之外的管理方，则返回 `409 Conflict`。响应列出每个冲突字段、当前值、提交值以及管理方；整份声明不产生任何配置或归属变更。
5. **显式接管**：请求中设置 `"takeover": true` 后，可以修改这些冲突字段；成功后，本次发生冲突并改值的字段只归提交方。同值字段不会被独占，仍保持共管。
6. **并发按最新状态判断**：每个声明在 SQLite 上使用 `BEGIN IMMEDIATE` 先取写锁，再读取最新已提交状态，随后在同一个事务中写入配置、归属和版本号。即使使用多个 Uvicorn 进程，也由 SQLite 写事务串行化。

## 单节点故障空槽试算（只读 API）

### 它回答什么问题

> 小集群要在每台节点留多少个空槽（预留可调度位），才能在**任意一台节点故障**后，把丢失的副本补齐？

- 一次最多选 **8 个 Deployment**、登记 **1–6 台节点**，每台节点的留槽上限为 **0–3**（省略上限按 3）。
- 每个 Deployment 提交：现有 Pod 落点、允许补位的节点。**目标副本数不接受请求传入**，而是在一个 SQLite 事务中从**同一个已提交快照**读取这些 Deployment 的 `replicas`。
- 提交的现有 Pod 数必须等于快照目标数；同一 Deployment 的现有 Pod 必须分居不同节点，否则 `422`。
- 每次只假设**一台**节点故障：幸存 Pod 原地保留；丢失副本只能补到该 Deployment 允许的**幸存**节点；每补一个副本占用目标节点的一个预留槽。
- 默认 `preserve_spread=true`：补位目标不能已有同一 Deployment 的幸存 Pod，保证补齐后仍分居不同节点（传 `false` 可允许临时同节点堆叠）。
- 故障是互斥场景，因此**不同故障可以共用同一批预留槽**：节点 `j` 的预留数只需等于它在各故障安排中的**峰值用量**，而不是各故障用量之和。
- 求解器枚举全部预留向量（最多 `4^6=4096` 个），按总槽数从小到大，用精确二分匹配（丢失 Pod → 槽位）判断每个故障是否可补，因此返回的是**总槽数严格最少**的方案。
- 若所有节点都留到上限仍有故障补不齐，接口仍返回 `200` 的试算结果（不是请求错误），用 `feasible=false` 和 `unrecoverable_nodes` 指出无法恢复的故障，并在对应 `scenarios` 中给出满容量诊断性试排、未补副本和原因码：
  - `no_eligible_surviving_node`：允许节点中没有合法幸存目标（例如只允许故障节点，或允许节点都被同 Deployment 幸存 Pod 占用）；
  - `insufficient_slot_capacity`：存在合法目标，但上限槽位被其他丢失副本占满。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/reservation-trials` | 空槽试算主入口，Swagger `slot-trial` 分组，内置 3 个可直接 Try-it-out 的示例 |
| `POST` | `/slot-trial`、`/reservation-trials`、`/api/reservation-trials`、`/trials/slot-reservation` | 同义别名（不在 `/docs` 重复展示） |

接口**只读**：只执行 `BEGIN` + 一条覆盖全部选中 Deployment 的快照查询 + `ROLLBACK`，不写任何业务数据；实测试算前后 Deployment 版本号不变。

请求字段还接受常见别名：顶层 `workloads`/`selected_deployments`、`nodes`/`cluster_nodes`，Deployment 的 `placements`/`pod_placements`/`existing_pods`，节点上限 `max_slots`/`slot_cap`/`capacity`，开关 `strict_spread`/`enforce_distinct_nodes` 等。

### 在 `/docs` 一键试算（示例数据已自动播种）

服务启动时会幂等地通过正式的 `POST /claims` 事务提交 7 个演示 Deployment 的副本目标（可用环境变量 `SLOT_TRIAL_SEED=0` 关闭）：`slot-demo-a/b/c`（各 2 副本）和 `slot-cap-1..4`（各 2 副本）。因此 `docker compose up --build` 后打开 <http://localhost:8000/docs> → `slot-trial` → `POST /api/v1/reservation-trials` → **Try it out**，在 **Examples** 下拉选择：

1. **跨故障共用槽位**（`shared_slots_triangle`）
2. **留满也补不齐**（`unrecoverable_capacity`）
3. **单个槽被两种故障共用**（`single_shared_slot`）

直接 **Execute** 即可看到结果。

也可以先自行 `POST /claims` 提交任意 Deployment 的 `replicas`，再用自己的落点试算（目标必须已提交，否则返回 `422 snapshot_targets_unavailable` 并附带补数据的 hint）。

### 示例一：跨故障共用槽位（实测响应摘要）

三个双副本 Deployment 呈三角形落点：`a={n1,n2}`、`b={n2,n3}`、`c={n1,n3}`，都允许 `n1/n2/n3`。

```json
{
  "nodes": [{"name": "n1"}, {"name": "n2"}, {"name": "n3"}],
  "deployments": [
    {"name": "slot-demo-a", "pods": [{"node": "n1"}, {"node": "n2"}], "allowed_nodes": ["n1","n2","n3"]},
    {"name": "slot-demo-b", "pods": ["n2", "n3"],                         "allowed_nodes": ["n1","n2","n3"]},
    {"name": "slot-demo-c", "pods": ["n1", "n3"],                         "allowed_nodes": ["n1","n2","n3"]}
  ]
}
```

实测结果：`feasible=true`、`total_reserved_slots=3`，方案为每台节点各留 1 槽；`shared_slot_nodes=["n1","n2","n3"]`，每个槽都被另外两种故障场景共用：

```text
fail n1 -> slot-demo-a:a-1 -> n3, slot-demo-c:c-1 -> n2 ; slots_used n2=1 n3=1
fail n2 -> slot-demo-a:a-2 -> n3, slot-demo-b:b-1 -> n1 ; slots_used n1=1 n3=1
fail n3 -> slot-demo-b:b-2 -> n1, slot-demo-c:c-2 -> n2 ; slots_used n1=1 n2=1
```

若错误地把各故障所需槽数相加会得到 6；按“互斥场景取峰值”只需 3。更简单的情形：单个双副本 Deployment 落在 `n1,n2`、只允许补到 `n3` 时，最优为 `n3=1`（总 1 槽），这一个槽同时服务 `n1`、`n2` 两种故障。

### 示例二：各节点留满也补不齐（实测响应摘要）

4 个双副本 Deployment 都在 `n1` 放一个 Pod、另一个在 `n3`，且只允许补到 `n2`，每台上限 3：

```text
feasible=false
unrecoverable_nodes=["n1","n3"] ; recoverable_nodes=["n2"]
max_capacity_plan 总槽数 = 9（三台都留满 3）
fail n1: recoverable=false, reason_code=insufficient_slot_capacity,
         slots_used={"n1":0,"n2":3,"n3":0}, 仍有 1 个副本 unplaced
fail n3: 同上
```

`n1`（或 `n3`）故障会同时丢失 4 个副本，但唯一允许的 `n2` 即使留满也只有 3 槽，因此无法恢复；响应的 `unplaced_pods` 给出未补上的 Deployment、合法候选节点和中文原因。此时 `reservation_plan/total_reserved_slots` 给出的是**覆盖其余可恢复场景**的最少方案（本例中只剩 `n2` 自身故障，不丢 Pod，故为 0 槽），不可恢复场景始终用 `basis="max_capacity"` 的满容量诊断安排单独说明。

### 响应结构要点

- `reservation_plan[]`：总槽数最少方案（每节点 `reserved_slots` 与请求上限）。
- `total_reserved_slots`：方案总槽数；存在不可恢复场景时仅代表可恢复子集。
- `scenarios[]`：每个故障节点一份，含 `lost_pods`、可直接执行的 `replacements`（deployment/pod/from→target）、`slots_used`、`basis`、`unplaced_pods`、原因码与中文说明。
- `slot_sharing[]` / `shared_slot_nodes`：逐节点列出预留槽被哪些故障场景使用、峰值用量和共用场景数。
- `max_capacity_plan[]`：每节点留满上限的方案，用于不可恢复诊断。
- `snapshot`：`source=committed_sqlite_snapshot`、`consistent_transaction=true`、读取时间和各 Deployment 的已提交 `version`。

## Docker Compose 启动

```bash
docker compose up --build
```

打开：

- Swagger UI：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health>

SQLite 数据库保存在 Compose 命名卷 `rehearsal-sqlite` 中，容器内路径为 `/data/rehearsal.db`。

## 在 `/docs` 中演练共管后退出

进入 `POST /claims` → **Try it out**。可以给每次演练使用不同的 `deployment` 名称以获得干净状态。

### 1. 应用发布器创建字段

```json
{
  "manager": "app-publisher",
  "deployment": "demo",
  "replicas": 3,
  "images": {
    "web": "registry.example/web:1.27.0"
  }
}
```

成功响应中的关键字段：

```json
{
  "version": 1,
  "config": {
    "replicas": 3,
    "images": { "web": "registry.example/web:1.27.0" }
  },
  "ownership": {
    "replicas": ["app-publisher"],
    "images": { "web": ["app-publisher"] }
  }
}
```

### 2. 平台发布器提交同值声明，形成共管

```json
{
  "manager": "platform-publisher",
  "deployment": "demo",
  "replicas": 3,
  "images": {
    "web": "registry.example/web:1.27.0"
  }
}
```

此时 `ownership` 中两个字段都会包含：

```json
["app-publisher", "platform-publisher"]
```

### 3. 平台发布器提交空声明，退出其管理的全部字段

```json
{
  "manager": "platform-publisher",
  "deployment": "demo"
}
```

因为应用发布器仍是最后管理方，所以配置不会被删除；响应中可以看到 `changes.released` 包含 `images.web` 和 `replicas`，归属只剩 `app-publisher`。

随后可在 `GET /state?deployment=demo` 中查看合并配置和归属。

### 4. 冲突和显式接管

应用发布器仍管理 `replicas: 3` 时，其他管理方直接改副本数：

```json
{
  "manager": "infra-publisher",
  "deployment": "demo",
  "replicas": 9
}
```

会得到 `409`，响应体包含：

```json
{
  "code": "ownership_conflict",
  "conflicts": [
    {
      "field": "replicas",
      "submitted": 9,
      "current": 3,
      "managers": ["app-publisher"],
      "other_managers": ["app-publisher"]
    }
  ]
}
```

整份请求不会生效。显式接管：

```json
{
  "manager": "platform-publisher",
  "deployment": "demo",
  "replicas": 5,
  "takeover": true
}
```

成功后 `replicas` 的归属变为 `["platform-publisher"]`。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/reservation-trials` | **空槽试算（只读）**：最少共用预留槽方案 + 每种单节点故障的补位安排 + 不可恢复场景 |
| `POST` | `/claims` | 提交声明；请求体中用 `deployment` 指定演练对象，默认 `default` |
| `GET` | `/state?deployment=default` | 查看合并配置、归属和版本号 |
| `POST` | `/deployments/{deployment}/claims` | 路径指定 Deployment 的提交入口 |
| `GET` | `/deployments/{deployment}/state` | 路径指定 Deployment 的状态入口 |
| `DELETE` | `/state?deployment=...` | 清空某个演练对象，仅删除本服务的 SQLite 演练状态 |
| `GET` | `/health` | 健康检查 |

为了兼容常见调用方式，也保留了 `/claim`、`/api/claims`、`/api/v1/claims` 等别名。请求还接受：

- `manager` / `owner` / `publisher` / `manager_id` 等管理方字段；
- 嵌套 `declaration`、`claim`、`payload`；
- `container_images` 或 Kubernetes 风格 `containers: [{"name": "...", "image": "..."}]`；
- `spec.replicas` 与 `spec.template.spec.containers` 的简化提取；
- `takeover` / `take_over` / `force` / `override`。

标准响应同时提供 `config` 和同义字段 `merged_config`。

## 本地开发运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# SQLite 默认写入当前目录 rehearsal.db；可用 DB_PATH 覆盖
DB_PATH=./rehearsal.db uvicorn app.main:app --reload --port 8000
```

## 自动化实测脚本

`scripts/verify_flow.py` 只使用 Python 标准库，可直接对运行中的服务执行：

```bash
python scripts/verify_flow.py http://127.0.0.1:8000
```

脚本使用每次随机的 Deployment 标识，覆盖：

- 创建、同值共管；
- 部分省略退出、一方退出不删除、最后一方退出删除；
- 单字段和多字段冲突、冲突管理方列表、整份不生效；
- 显式接管及接管后的最新归属；
- 8 个管理方并发提交同值声明，确认没有丢失归属；
- 并发执行“显式接管改值”和“非接管改值”，确认恰好一个成功、一个按最新状态返回 `409`，最终值和独占归属正确。

最后一次针对交付代码的完整运行结果为 **35 项检查全部通过**；事务实现稳定后，也曾分别在单 Uvicorn 进程和 `uvicorn --workers 2` 下完整复测通过。

### 空槽试算的实测脚本与单元测试

```bash
# 对运行中的服务（先 python -m uvicorn app.main:app --port 8000）
python scripts/verify_slot_trial.py http://127.0.0.1:8000

# 纯求解器 + 临时 SQLite + TestClient 的单元/接口测试
python -m unittest discover -s tests
```

`scripts/verify_slot_trial.py` 先用随机名经 `POST /claims` 提交目标副本数，再独立复核每条补位安排（目标节点幸存、在允许集合内、不与同 Deployment 幸存 Pod 同点、用槽不超过方案、`slots_used` 与安排一致），覆盖：

- 三角形 3 Deployment：最少 3 槽、每槽被恰好两个故障场景共用；
- 单槽被 `n1/n2` 两种故障共用（总 1 槽）；
- 4 副本争抢 3 槽：`n1/n3` 不可恢复、原因码与未补副本正确、满容量方案为 9 槽；
- Pod 数不符、同 Deployment 同节点、快照无目标、>6 节点、>3 槽、>8 Deployment 等 `422`；
- 试算前后已提交版本号不变（只读）、`/docs` 与 `openapi.json` 含该路径。

`tests/test_slot_trial.py` 另含 120 组随机小拓扑与**独立暴力枚举**的最优值对照，以及 `preserve_spread` 开关在纯求解器和 HTTP 两层的测试。

## 数据与并发设计

SQLite 中有三张核心表：

- `deployment_state`：每个演练 Deployment 的单调版本号；
- `config_field`：扁平字段键和 JSON 值，例如 `replicas`、`images.web`；
- `field_owner`：字段管理方及共管顺序。

提交事务的关键顺序是：

```sql
BEGIN IMMEDIATE;
-- 读取最新 version/config_field/field_owner
-- 纯函数计算冲突、退出、共管、接管和最终状态
-- 写入新的 deployment_state/config_field/field_owner
COMMIT;
```

`BEGIN IMMEDIATE` 在读取前获取写锁，因此等待中的并发提交会在前一个事务提交后读取最新状态，不会基于旧归属误判。

## 交付核对

### 本次增量：单节点故障空槽试算

完成内容：

- 新增 `app/slots.py`：无框架依赖的精确求解器（预留向量枚举 + 增广路二分匹配），含 8/6/3 上限常量、严格分居规则、满容量诊断和原因码；
- 新增 `app/slot_schemas.py`：请求/响应 Pydantic 模型、边界校验（1–8 Deployment、1–6 节点、0–3 槽、落点节点/允许节点必须登记、Pod 同节点拒绝等）、字段别名和 3 个 `/docs` 命名示例；
- 新增 `app/slot_trial.py`：单事务一致快照读取全部目标 `replicas`、Pod 数核对、拓扑归一化、结果与“跨故障共用”报告序列化；
- 新增 `app/demo_seed.py`：启动时幂等播种 `/docs` 示例所需的 7 个已提交副本目标（`SLOT_TRIAL_SEED=0` 可关）；
- 在 `app/main.py` 挂载 `POST /api/v1/reservation-trials` 及 4 个同义别名、`slot-trial` 文档分组和 `SnapshotTargetsError -> 422` 处理；
- 新增 `scripts/verify_slot_trial.py`（纯标准库，98 项实时检查）和 `tests/test_slot_trial.py`（17 个测试，含 120 组暴力对照）；
- Dockerfile / docker-compose.yml / requirements.txt / .dockerignore 经核对与基线**完全一致**：新模块都在 `COPY app ./app` 范围内，无需改镜像定义；Compose 仍映射 `8000:8000`、使用命名卷。

实测结果（交付前在本工作区真实执行）：

- `python -m compileall -q app scripts tests`：通过；
- `python -m unittest discover -s tests`：**21/21 通过**（基线归属 4 + 空槽试算 17），其中 120 组随机拓扑的最优总槽数/可恢复集合与独立暴力枚举完全一致；
- 真实 Uvicorn + 临时 SQLite 上运行 `scripts/verify_slot_trial.py`：**98/98 检查通过**，明确实测了：
  - 跨故障共用槽位（三角形最少 3 槽、3 个节点槽各被 2 个故障共用；单 Deployment 时 1 个 `n3` 槽被 `n1/n2` 共用）；
  - 无法补齐（4 副本抢 `n2` 的 3 槽，`n1/n3` 标记不可恢复并给出原因码/未补副本，满容量 9 槽仍不足）；
  - 只读性（试算前后 `version` 不变）和全部 `422` 边界；
- 基线 `scripts/verify_flow.py` 对最终代码复跑：**35/35 通过**，无回归；
- `GET /docs` 返回 `200` 且含 Swagger UI，`/openapi.json` 含新路径与 3 个 requestBody 命名示例；
- 用真实 **Docker Compose v2.32.4** 插件执行 `docker compose -f docker-compose.yml config`：**校验通过**（此沙箱无 docker CLI/daemon，compose 插件为本地解包获取）。

启动方式（在装有 Docker 的环境）：

```bash
docker compose up --build
# 打开 http://localhost:8000/docs -> slot-trial -> POST /api/v1/reservation-trials
```

本地等价运行（本次实测方式）：

```bash
pip install -r requirements.txt
DB_PATH=./trial.db python -m uvicorn app.main:app --port 8000
python scripts/verify_slot_trial.py http://127.0.0.1:8000
```

### 基线能力（保持不变）

已实现并复核：

- FastAPI + Swagger `/docs`；
- 副本数和按容器名镜像的合并配置；
- 同值共管、省略退出、最后一方退出删除；
- 冲突字段、当前值、提交值和管理方列表；
- 整份原子退回；
- 显式接管及冲突字段独占；
- SQLite 配置与归属同事务提交；
- 基于最新已生效状态的并发冲突判断；
- Dockerfile、Docker Compose、健康检查和命名卷；
- 端到端验证脚本。

基线最后一次完整运行结果为 `scripts/verify_flow.py` **35/35 通过**；此前也曾分别在单 Uvicorn 进程和 `uvicorn --workers 2` 下完整复测通过。

### 余项 / 环境限制（如实说明）

- **本沙箱没有 Docker daemon**：`docker` 命令不存在、`/var/run/docker.sock` 缺失、非 root（uid 1001）无法用 apt 安装守护进程，且用户命名空间创建被拒绝（`unshare -Ur` 返回 `Operation not permitted`），因此**没有实际执行 `docker compose up --build` 启动容器**。已完成的替代验证是：真实 Uvicorn 跑最终代码并通过 98 项新检查 + 35 项基线检查，以及用 Docker Compose v2.32.4 真实二进制通过 `config` 校验；镜像构建步骤（`pip install -r requirements.txt`、`COPY app`）未在此环境实跑。
- “补位后仍保持同一 Deployment 分居不同节点”按需求中“须分居不同节点”的硬约束作为默认行为；如业务允许临时同节点堆叠，可传 `preserve_spread=false`，该分支同样有测试，但没有真实调度器验证。
- 未实现真实 Kubernetes API apply/调度；本服务按需求定位为只读试算与归属演练状态服务，补位安排是建议方案而非已执行的调度。
- 未加入鉴权和多用户权限控制；当前面向本地/受信演练环境。
- 求解器为给定 8/6/3 上限做了穷举优化；若未来放宽规模，需要换成流/整数规划等可扩展算法。
