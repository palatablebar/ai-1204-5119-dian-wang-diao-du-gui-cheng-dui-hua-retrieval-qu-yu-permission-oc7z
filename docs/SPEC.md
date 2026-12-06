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
- `query`：针对指定 WAL 数据库执行单次多轮调度问询，可选 `--export-json` 原子导出合规报告。
- `revoke-protocol`：按乐观锁版本号废止指定规程修订并输出新 `edition` 与 `config_hash`。
