# 电网调度规程对话检索与区域权限修订失效技术规范（SPEC）

## 1. 系统目标与合规不变量

`grid_rag_sentinel` 面向电力调度多轮倒闸操作问询场景，输入调度员多轮对话、调度员所属区域及权限层级、精确操作时点（`operation_at`）以及 SQLite WAL 持久化存储的规程版本链与区域 ACL 规则，输出具备逐句原文字符跨度核验的合规答复或强制拒答报告。

系统强制满足以下四项合规不变量：

1. **零越权引用（Zero Unauthorized Citation）**：任何检索候选与最终引用条款均须先通过 M2 区域 ACL 前置裁剪；未授权的跨省、跨网或高密级条款不得进入 M4 BM25 统计与向量打分。
2. **零废止与零未生效引用（Zero Revoked / Premature Citation）**：任何状态为 `REVOKED`、`SUPERSEDED`、`DRAFT` 或在 `operation_at` 时刻不满足 `effective_from <= operation_at < effective_to` 的条款均在 M5 被阻断。
3. **逐句原文可还原（Verbatim Character Span Restoration）**：M6 输出的每一条证据句必须携带 `[char_start, char_end)` 偏移量，且满足 `revision.raw_text[char_start:char_end] == quoted_text`。
4. **版本状态强一致（WAL Edition & Config Hash Consistency）**：M3 每次修订提交或废止均在 SQLite WAL 单事务内递增 `edition` 并重算 `config_hash`，M2/M4/M5/M6/M7 报告须携带一致版本标识，过期缓存自动失效。

## 2. 模块依赖拓扑（严格 DAG）

跨模块调用仅允许经由各子包公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止直接导入兄弟子包内部算法实现文件：

```text
M1 dispatch_turn_parser  ──┐
                           ├──► M4 substation_rag_fetch ──► M5 revoked_clause_drop ──► M6 evidence_span_checker ──┐
M3 protocol_chain_store  ──┼──► M2 region_clearance_gate ──┘          ▲                                           ├──► M7 grid_compliance_log
      │                    └──────────────────────────────────────────┘                                           │
      └───────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## 3. 网省区域 ACL 权限矩阵（M2）

| 调度层级 | 枚举值 | 等级权重 | 区域可见规则 |
| --- | --- | --- | --- |
| 国调 | `NATIONAL` | 4 | 自身 `CN` 及下属网/省/地调条款（受显式 `denied_regions` 约束） |
| 网调 | `REGIONAL` | 3 | 自身区域前缀（如 `CN-EC`）及下属省/地调条款，禁止跨网（如 `CN-NC`）与越级查看国调条款 |
| 省调 | `PROVINCIAL` | 2 | 自身省调前缀（如 `CN-EC-JS`）及下属地调条款，禁止跨省（如 `CN-EC-ZJ`）与越级查看网/国调条款 |
| 地调 | `PREFECTURAL` | 1 | 仅限自身地调区域（如 `CN-EC-JS-SZ`）同级条款，禁止向上或跨区访问 |

## 4. SQLite WAL 数据契约（M3 & M7）

- `system_edition(singleton_id, edition, config_hash, updated_at, last_event)`：全局单调版本号与 SHA-256 配置哈希。
- `protocol_revisions(clause_id, revision_id, clause_family_id, protocol_code, title, region_code, clearance_tier, substation, voltage_kv, equipment_tags_json, effective_from, effective_to, status, revoked_at, superseded_by, raw_text, version, updated_at)`：复合主键 `(clause_id, revision_id)`，写操作强制校验 `expected_version`（乐观锁）与同族左闭右开生效区间 `[effective_from, effective_to)` 无重叠。
- `acl_rules(rule_id, region_code, min_tier, allowed_prefixes_json, denied_regions_json, restricted_tags_json, version, updated_at)`：区域 ACL 策略表。
- `compliance_audit_log(audit_id, session_id, dispatcher_id, dispatcher_region, dispatcher_tier, edition, config_hash, operation_at, decision_status, cited_clause_ids_json, dropped_revoked_count, unauthorized_blocked_count, zero_breach_verified, report_json, created_at)`：合规审计台账表。

## 5. HTTP API 与 CLI 接口契约

### 5.1 HTTP 接口（`grid_rag_sentinel.server`）

- `GET /healthz`：服务健康检查，返回 `wal_journal_mode`、`edition`、`config_hash` 与 `revision_count`。
- `GET /routes`：列出全部已注册路由及所属模块。
- `POST /api/turns/parse`（M1）：多轮指代消解与字符级实体偏移提取。
- `POST /api/clearance/prune`（M2）：执行指定调度员的网省 ACL 前置裁剪。
- `GET /api/protocols/snapshot`（M3）：查询当前 WAL 版本快照、规程链与 ACL 策略。
- `POST /api/protocols/revisions`（M3）：提交规程修订；乐观锁冲突或生效期重叠返回 HTTP `409 Conflict`。
- `POST /api/protocols/revoke`（M3）：按 `expected_version` 废止规程并刷新 `edition` 与 `config_hash`。
- `POST /api/protocols/acl`（M3）：更新区域 ACL 策略并触发缓存失效。
- `GET /api/retrieval/cache-stats`（M4）：查看检索缓存命中、未命中与版本失效计数。
- `POST /api/compliance/query`（M1-M7）：执行完整合规检索、废止阻断、逐句跨度核验与台账落盘。
- `GET /api/compliance/audits`（M7）：查询最近合规台账列表或按 `audit_id` 读取完整报告。

### 5.2 CLI 子命令（`grid_rag_sentinel.cli`）

- `demo`：运行标准多轮倒闸问询及在线规程废止缓存失效演示，输出合法 JSON。
- `degraded`：运行跨区越权拦截、废止条款阻断、未来未生效条款拦截、脏输入拒答及重叠生效期冲突拦截，输出合法 JSON。
- `guard`：运行换站旧压失效重算、当次多站站压分别保留、同站异压拦截/降级与无站名网省统领规程召回的专项情景，逐项输出不变量检查，全部通过退出码 0。
- `query`：针对指定 WAL 数据库执行单次多轮调度问询，可选 `--export-json` 原子导出合规报告。
- `revoke-protocol`：按乐观锁版本号废止指定规程修订并输出新 `edition` 与 `config_hash`。

## 6. 站—压上下文与跨站召回守卫契约（M1 ↔ M4）

针对多轮换站与多站问询中的“旧站电压串入”“多站电压脱钩扁平”“无站名统领规程被误压”三类风险，M1 输出结构化站压台账，M4 据此执行确定性上下文守卫；该机制不改变 M2 ACL 前置裁剪与 M5/M6 合规链路。

### 6.1 M1 新增契约字段（`ResolvedDispatchQuery`）

- `station_voltage_bindings: tuple[StationVoltageBinding, ...]`：当前问询焦点的活跃站—压绑定，每个活跃变电站一条；当次单轮多站问询保留多条独立绑定。
  - `StationVoltageBinding(station, voltage_kv|None, turn_index, basis, active)`；`basis` 取值 `same_turn_span`（电压文本落在站名匹配区间内，如“梅里500kV变电站”）、`same_turn_proximity`（同轮邻近）、`coref_antecedent`（代词回溯到站且继承该站自有电压）、`context_carry`/`station_history`（省略式追问继承最近前序站及其台账电压）。
- `station_ledger: tuple[StationVoltageBinding, ...]`：跨全部历史轮次、按首次出现排序的逐站台账；换站后旧站行保留且 `active=false`，其电压不再进入 `substations`/`voltage_levels_kv`/`rewritten_query`。
- `station_voltage_map`（`to_dict` 派生）：`{活跃规范站名: 操作电压kV}`，仅含已知正电压。
- 告警码：`STALE_STATION_VOLTAGE_RELEASED:<站>:<kV>kV`（旧站电压随换站释放）、`MULTI_STATION_VOLTAGE_BINDINGS_PRESERVED`（当次多站绑定）。
- 站名规范化增强：剥离“现在/先问/以及/再切换到/切换至/转到/换到/…”等动作、切换与连接前缀，使“现在切换到车坊220kV变电站”规范为 `车坊变电站` 且字符偏移仍可逐片还原。

### 6.2 M4 上下文分类与策略（`substation_rag_fetch/station_context.py`）

每个授权候选按当前上下文分为：

| `context_status` | 判定 | 排序层 `context_tier` | 通道分数处理 |
| --- | --- | --- | --- |
| `STATION_VOLTAGE_MATCH` | 站名匹配活跃站且电压一致（或条款电压为 0/空=电压无关） | 0 | 不调整 |
| `STATION_AGNOSTIC_GOVERNANCE` | `substation` 为空或属于全网/全省/各站/电网等统领范围标记 | 0 | 永不因缺站名施加站惩罚 |
| `UNCONSTRAINED` | 问询无活跃站上下文 | 0 | 不施加站/压约束 |
| `SAME_STATION_VOLTAGE_MISMATCH` | 站名匹配活跃站但双方正电压不一致 | 1 | BM25×`voltage_mismatch_lexical_penalty`(默认0.15)、向量×`voltage_mismatch_semantic_penalty`(默认0.30) |
| `OTHER_STATION` | 具名站不属于当前活跃站集合 | 2 | BM25×`cross_station_lexical_penalty`(默认0.15)、向量×`cross_station_semantic_penalty`(默认0.25) |

策略配置 `retrieval.voltage_mismatch_policy`：

- `block`（默认）：同站异压候选不进入 `hits`，转入 `RetrievalResult.suppressed_hits` 与 `diagnostics.voltage_guard.blocked`（含 `query_voltage_kv`/`clause_voltage_kv`），保证其不可能排头或被 M6 引用；若全部相关候选均被拦截则返回 `NO_RELEVANT_AUTHORIZED_MATCH`，由 M6 强制拒答。
- `downrank`：保留在 `hits` 中，经 `(context_tier, -rrf)` 确定性重排置于所有 tier-0 候选之后，并携带 `context_status/context_tier`。
- `off`：关闭电压守卫与上下文重排，恢复纯 RRF 融合（仅供对照/评测，复现排序失真）。

无站名网省统领规程的召回平衡：统领条款仅因“无具体站名”被归入 tier-0 并保持原始 BM25/向量信号参与 RRF；跨站放宽只作用于这类上级统领条款与 M2 已授权的上级区域条款，具名他站的站级条款仍受 `OTHER_STATION` 强压制，避免“串压串站”。

### 6.3 缓存与可观测

- M4 缓存键在 `(edition, config_hash, clearance_key, rewritten_query, top_k)` 之外追加 M1 站压绑定指纹与 `voltage_mismatch_policy`，上下文不同不会命中同一缓存。
- `RetrievedClauseHit.to_dict()` 新增 `context_status`、`context_tier`；`RetrievalResult.to_dict()` 新增 `suppressed_hits`/`suppressed_hit_count`；`diagnostics.station_context` 输出活跃站、站压映射与语料推断电压。
- 上述字段经 `POST /api/turns/parse` 与 `POST /api/compliance/query` 的 JSON 报告直接交付，无需新增路由。
