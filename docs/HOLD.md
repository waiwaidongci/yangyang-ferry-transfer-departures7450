# 留船（Vessel Hold）操作说明

首船晚到、柜台预计赶不上原接驳时，系统把**可留船的接驳**作为联程方案一起召回；
柜台确认后，留船时刻同时驱动联程接口（`find-journeys`）与离港查询（`departures`）。
实现位于 `service/domain/holds.py`，动作注册在 `service/domain/workflow.py`。

## 业务规则

1. **最小等待**：设首船在换乘码头的实际到达为 `first.arr`，码头当前规则下的最短
   换乘为 `minimum`（含无障碍、跨承运人附加），接驳船当前开船为 `second.dep`，
   则留船等待 `wait = max(0, first.arr + minimum - second.dep)`，
   确认开船 `held_dep = second.dep + wait`。
2. **等量顺延到港**：`held_arr = second.arr + wait`，航段历时不变；风险仍由
   `transfers.estimate` 按剩余缓冲计算，排序仍用 `cost = 时长 + 75 * missed_risk`
   与 `(cost, arrival, key)`。
3. **最晚开船上限**：`held_dep <= latest_departure`（边界等值放行）。上限来源取最紧者：
   - `set-transfer-rule` 的 `latest_departure`（码头规则版本，推荐）；
   - 班表行的 `latest_departure`（上传 `upload-schedule` 时随船次给出）；
   - `set-hold-policy` 写入的码头留船上限；
   - 查询/确认请求里的 `latest_departure`（本次调度临时上限）。

   没有任何上限时，`find-journeys` 不生成留船方案，保持既有召回结果不变。
4. **后续换乘保护**：若留船后的到达会使已确认的后续换乘失接
   （在到达港已有 `confirmed` 留船，或请求带 `confirmed_next` 引用），
   该留船方案被抑制，`suppressed` 记 `downstream_transfer_missed`，
   结果中保留其他可衔接班（别班）。
5. **并发确认**：所有动作经 `Application.dispatch` 在 `BEGIN IMMEDIATE` 写事务内
   执行；确认时重新读取班表版本与最新船况（`notices` 快照）。同一船至多一条
   `confirmed` 留船（部分唯一索引 `hold_active_boat` 兜底）；并发重复确认返回
   已存在的留船（`created: false`），不会产生第二条。
6. **撤班与复航**：`ingest-notices` 写入 `cancelled` 后，`notices.put` 立即调用
   `holds.revoke_for_boat`，只把该船的有效留船置为 `revoked`（`reason=cancelled`），
   其他船留船不动。更高序列的 `restored` 不恢复留船；需要再次调用确认动作，
   系统生成新的留船记录（历史保留在 `hold` 表与 `hold-history`）。

## 动作一览

| 动作（含别名） | 入参要点 | 响应要点 |
| --- | --- | --- |
| `confirm-hold`（`hold`、`hold-connection`、`create-hold`、`place-hold`、`request-hold`、`hold-sailing`、`vessel-hold`、`schedule-hold`、`reserve-hold`、`confirm-connection`、`confirm-connection-hold`、`create-vessel-hold`、`confirm-vessel-hold`） | `now`、`first`/`first_boat`、`second`/`boat`，可选 `origin`/`via`、`accessible`、`notice_max_age`、`latest_departure`、`confirmed_next` | `created`、`hold`（含 `hold_id`、`wait`、`departure/arrival`、`latest_departure`、`missed_risk` 等）、`connection`、`alternatives` |
| `list-holds`（`holds`、`hold-list`、`hold-orders`） | 可选 `status=confirmed|revoked|all`、`boat`、`limit` | `holds`、`count`、`active_count` |
| `hold-history` | `boat`、可选 `limit` | 该船全部留船记录（新→旧） |
| `revoke-hold`（`cancel-hold`、`release-hold`） | `hold_id`（如 `H2` 或 `2`）或 `boat`，可选 `reason` | `revoked`、`hold` 或 `holds` |
| `set-hold-policy`（`set-hold-rule`） | `port`、`latest_departure`（可 null） | `port`、`latest_departure` |
| `hold-options`（`hold-proposals`、`find-holds`、`plan-holds`） | 与 `find-journeys` 相同，另支持 `latest_departure`、`confirmed_next` | `proposals`、`journeys`、`keys`、`suppressed` |

`confirm-hold`、`revoke-hold`、`set-hold-policy` 系列已声明为可重放动作
（`workflow.REPLAY_ACTIONS`），CLI/HTTP 可使用 `Idempotency-Key`。

`find-journeys` 结果中，留船方案的行程带 `"held": true` 与 `"hold"` 方案对象；
已确认留船覆盖时间后的行程，其 `hold.status` 为 `"confirmed"`，接驳段
`timing_reasons` 含 `hold_confirmed`（方案阶段为 `hold_proposed`）。
`departures` 离港板对已确认留船的船返回确认后的 `departure/arrival` 与 `hold` 块。

## 最小示例

`fixtures/holds-contract-demo.json` 是可逐步播放的完整演示（建表→班表→码头上限→
晚到电报→联程出现留船→确认→离港板→撤班撤销→重排→复航→重新确认）。

```sh
python3 -m service --db state/holds.sqlite3 demo --scenario fixtures/holds-contract-demo.json
```

手工调用：

```sh
python3 -m service --db state/holds.sqlite3 confirm-hold --json \
  '{"now":420,"origin":"West","via":"Pier","first":"W01","second":"P21"}'
python3 -m service --db state/holds.sqlite3 find-journeys --json \
  '{"origin":"West","destination":"Reef","now":420}'
python3 -m service --db state/holds.sqlite3 departures --json \
  '{"origin":"Pier","now":420,"window":180}'
```

对应示例数据：W01（West→Pier 430/460，Coastal）到港因电报顺延 35 分钟至 495；
Pier 规则最短换乘（跨承运人）20 分钟，码头最晚开船 520；P21（Pier→Reef
490/520，Harbor）留船 25 分钟，确认时刻为 515/545，缓冲恰为 0、风险 0.5。
