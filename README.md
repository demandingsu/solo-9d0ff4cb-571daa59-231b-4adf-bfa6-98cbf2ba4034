# 青训换人表核对 API

FastAPI + SQLite 服务：录入比赛名单、首发、总秒数、换人与本队进球，
核对某名球员是否踢够指定秒数。名字看不清的换人可填两对候选，
服务会枚举全部**可行记录**：结论一致就直接判定，否则一次给出
**最少需要回看的换人片段**及判定表。

## 启动（Docker Compose，两个共用数据库的实例）

```bash
docker compose up --build -d
```

* 实例 1：<http://localhost:8000/docs>
* 实例 2：<http://localhost:8001/docs>

两个容器挂载同一个 `check-data` 卷、共用 `/data/check.db`，
可分别打开两个 `/docs` 页面同时补记同一张换人表（见下节交错补记）。
数据持久化在卷中，容器重建不丢记录。默认数据库路径 `/data/check.db`，
可用环境变量 `CHECK_DB_PATH` 覆盖。

## 演示流程

```bash
bash examples/demo.sh            # 单实例演示，需要本机 curl + python3
bash examples/demo_two_instances.sh  # 两实例交错补记演示
```

用 `/docs` 手工操作：

1. 在实例 1 的 `/docs` 里 `POST /submissions` 提交 `examples/sheet.json`
   （含两笔双候选换人），记下返回的 `id`。
2. 响应 `status = needs_confirmation`，`result.clips` 给出最少回看片段，
   `result.decision_table` 给出“核实出哪组结果 → 判定如何”。
3. 在两个实例的 `/docs` 里分别对**不同事件**调用
   `POST /submissions/{id}/confirmations` 补记（例如实例 1 补事件 0、
   实例 2 补事件 2），两笔都会保存，`revision` 逐次加一。
4. 对**同一事件**再次补记返回 409；任何无可行记录的补记返回 422，
   记录、结果与 `revision` 均不变。

## 规则与语义

* 比赛从第 0 秒到 `total_seconds` 秒（含端点），时间按**整秒**计。
* 事件按时刻排序回放；**同秒事件按提交顺序处理**（进球与换人一起排序）。
* 某球员上场时间是他在场区间的长度之和。
* 每笔换人填 1 对 `(下场, 上场)`，或 2 对候选（二选一）。
  下场者换人前必须在场，上场者必须在场下；进球者进球时必须在场。
* 约束：最多 12 名球员、16 笔换人、8 笔双候选换人、单笔至多 2 对候选。
* 可行记录 = 为每笔双候选换人选定一对、并满足全部换人与进球约束的完整记录。
  * 全部可行记录都达标 → `passed`；都不达标 → `failed`；
  * 混合 → `needs_confirmation`，`min_confirmations` 与 `clips` 给出
    **最小**核实集合（碰集：任一“达标记录 vs 未达标记录”的差异都至少
    覆盖集合中一笔），`alternative_sets` 列出其他同样最小的方案；
  * `decision_table` 固定最小片段中的候选组合，报告其余模糊项任意取值时
    的一致结论；不可行的组合标记为 `infeasible`。
* 补记冲突：事件不存在/不是换人/只有一对候选 → 422；重复补记 → 409；
  补记后无可行记录 → 422，**原记录与结果保持不变**（含 `revision`）。
* 每次成功补记只把 `revision` 加一，响应体是**这一次事务落库的版本**。

### 多实例并发语义

多个 API 实例共用同一个 SQLite 文件（Compose 中两个实例共用一个卷）：

* 补记在 `BEGIN IMMEDIATE` 写事务内完成“读事件 → 求解 → 写回”，写锁跨进程
  串行化。实例 A、B 同时补记**不同**事件时，后到者会等前者提交后再基于其
  已保存的选项求解，两笔都保留（不会出现一笔覆盖另一笔）。
* 后一笔与已保存选项合起来无解 → 422；该事件已被补记（任何实例）→ 409。
  这两种情况整笔回滚，记录、结果与 `revision` 都保持原样。
* 详情查询使用独立的只读连接和单个读事务（WAL 快照隔离）：换人记录、
  达标结果与 `revision` 来自同一个已提交版本。别的实例正在重算时，
  `/submissions/{id}` 仍可立即读到上一个已提交版本，不会读到“新选项 +
  旧结果”的混合状态。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/submissions` | 提交换人表并核对（201） |
| GET | `/submissions` | 列出提交记录 |
| GET | `/submissions/{id}` | 查看记录与结果 |
| POST | `/submissions/{id}/confirmations` | 补记某笔换人并重算 |

错误约定：请求校验失败 422（FastAPI 默认结构）；无可行记录 422，
`detail.code = "infeasible"` 并附可行记录失败原因；不存在 404；重复补记 409。

## 本地开发与测试

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

测试覆盖：时间轴回放、同秒顺序、进球约束、双候选枚举、
最小碰集正确性与最小性（随机穷举对照）、补记重算、无解拒绝不落库、
SQLite 重启持久化、上限与边界（0 秒、总时长端点、正好达标）、
以及 `tests/test_concurrency.py` 中两个独立进程共用数据库的交错补记：
不同事件两笔都保存、同一事件 409、无解组合 422 且记录不变、
重算期间详情读取可用且不混合版本、两实例同时启动。

## 文件结构

```
app/main.py      FastAPI 路由与错误映射
app/schemas.py   Pydantic 校验（上限、名单、事件形状）
app/service.py   记录/事件转换与结果渲染
app/solver.py    时间轴模拟、可行记录枚举、最小核实集合
app/store.py     SQLite 持久化（提交与事件两张表，跨进程事务）
tests/           求解器、API 与多实例并发测试
examples/        演示请求、demo.sh 与双实例演示脚本
```
