# 区间列车补票引导实验接口与数据契约

补票入口版本 → 粘性分桶 → 同组实验互斥 → 真实回执错误率熔断。同一查询固定读一个 SQLite 版本。配置表不变时，发布复用之前的模块版本；倒排只复制原有效切片并替换受影响的键。

## 业务请求

- `POST /api/route-ticket` 接受 `query`、`scope`、`limit`、`facts` 及可选 `thread`。`query` 最长 480 个字符，结果量上限 20。样本业务字段为 `trip_code`, `journey_type`, `occupied_namespaces`, `maximum_service_load`, `min_valid_segments`, `expected_trial_band`。
- `POST /api/releases` 接受 `command`、`expected`、`reason`、按模块传递的 `operations`、`withdrawals` 或独立 `restore`。每项变更全量替换同键记录，`{"ref":"物料标识","delete":true}` 删除原记录。相同命令重试返回原回执；以同一标识提交不同内容返回 409。
- `GET /api/status` 返回已提交的版本号、当前模块摘要和最近 15 次发布。每条查询也记录版本、请求者和结果数量。有效期及窗口为 `[starts, ends)`，时间字段按 UTC 秒处理，样本用独立重放时钟。
- 结果信用度与候选筛选属于业务规则。主要文本通道以标题、别名和原文的命中权重结合当前可见集合的逆文档频率打分；另一条按业务字段独立召回。秩融合对每路第 r 位累加 `权重 / (常数 + r)`，同分按记录号。窗口、权限、禁用和版本条件仍能淘汰命中项。

## 发布表字段

| 模块表 | 职责 | 字段 |
|---|---|---|
| `ticket_intents` | 组合词条按业务域和有效期解析，再沿别名展开。 | `form`, `expansions`, `scope`, `priority` |
| `entry_routes` | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `label`, `group`, `field`, `keywords`, `location_code`, `quality`, `journey_types`, `arm`, `train_load`, `channel_steps`, `platform_reach`, `valid_segments`, `fare_delta`, `seat_slack`, `booking_age`, `release_percent`, `trial_band`, `eligible_trips`, `exposure_rate`, `lock_conflicts`, `namespace_weight`, `closed_checkout`, `quiet_duration`, `ping_ms`, `guaranteed_desks`, `recent_failures`, `wait_quantile` |
| `journey_eligibility` | 卧铺或改签渠道无权参与指定补票入口 | `offers`, `requires`, `unknown` |
| `rail_experiment` | 按行程与操作者稳定分配补票实验组 | `experiment`, `salt`, `epoch`, `traffic`, `variant`, `control` |
| `ticket_namespace` | 同一补票会话只能占一个互斥实验位 | `namespace`, `reserved`, `flag` |
| `entry_reliability` | 按真实补票回执滚动切回人工补票 | `minimum`, `error_cap`, `max_elapsed` |
| `ticket_entry` | 按交付门槛生成业务动作，附参考数据和诊断。 | `group_cap`, `min_score` |

- `POST /api/outcomes` 登记一次曝光的真实补票回执，字段为 `exposure`、`actor`、`event`、`success`、`elapsed_ms`、`at`。回执绑定曝光当时生效的配置签名（各模块 profile 版本的校验和，随 `lookups.config_sig` 落库），熔断与恢复按 `(experiment, arm, epoch, config_sig)` 分窗统计：坏配置触发熔断后，其失败记录保留在原配置签名下；配置回滚后这些旧记录（含迟到样本）不计入恢复判断。同一回执重试且仅 `at` 变化时只刷新上报时间、不新增计数，返回 `retimed`；完全相同的重试返回 `replayed`；`event`、`success` 或 `elapsed_ms` 与原回执不一致时返回 409 `feedback_conflict`。

## 熔断与回滚恢复

- 当前配置的自助臂回执达到 `minimum` 且错误率或耗时超过 `entry_reliability` 阈值时熔断，`arm` 切到人工控制臂，原因码 `rail_entry_circuit_open`。
- 回滚后当前配置尚无自身回执，但存在其他配置签名的历史故障时，入口保持人工兜底（`rail_entry_recovery_pending`），同时只放行一次金丝雀探测到自助臂（`rail_entry_recovery_probe`）；探测未回执前后续查询一律转人工。
- 当前配置收到未恶化的有效健康回执后恢复正常自助分流（`health=recovered`）；探测或新回执仍恶化时继续熔断。故障未消除前不会仅因回滚动作本身恢复自助。
- 实验未激活、流量留观或无历史故障的初次投放不受恢复门槛影响，仍按正常分桶分流。

## 异常与恢复

单行时间区间倒置、重复业务键、已删除记录重复删或同一作用域内规则重叠时，发布回执登记原因码，保留同批其他有效变更。
通过 `restore` 指向已提交版本，系统提交一个新的发布号。撤回登记及当前的权限或禁用表继续生效，可由发布者单独调整。
查询降级统一由相同业务路径输出。无匹配时 `result` 为空，`context.decision` 返回带 `no_action` 的结论。
