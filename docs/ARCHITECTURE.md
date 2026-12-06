# 架构与核心设计 · 电网调度规程对话检索与区域权限修订失效（grid-rag-sentinel）

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `dispatch_turn_parser` | 调度员多轮倒闸追问上下文指代消解、变电站/电压等级切分、逐站—压台账与换站电压失效重算、当次多站站压分别绑定及原文字符级 Offset 映射 | `src/grid_rag_sentinel/dispatch_turn_parser/contracts.py` `src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py` `src/grid_rag_sentinel/dispatch_turn_parser/service.py` | `tests/test_dispatch_turn_parser.py` `tests/test_station_voltage_guard.py` |
| `region_clearance_gate` | 国调/网调/省调/地调网省区域 ACL 前置裁剪与单条/拼批不变性权限隔离 | `src/grid_rag_sentinel/region_clearance_gate/contracts.py` `src/grid_rag_sentinel/region_clearance_gate/acl_pruner.py` `src/grid_rag_sentinel/region_clearance_gate/service.py` | `tests/test_region_clearance_gate.py` |
| `protocol_chain_store` | SQLite WAL 调度规程修订链乐观锁版本管理、生效期重叠冲突拦截与配置哈希缓存失效 | `src/grid_rag_sentinel/protocol_chain_store/contracts.py` `src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py` `src/grid_rag_sentinel/protocol_chain_store/service.py` | `tests/test_protocol_chain_store.py` |
| `substation_rag_fetch` | 规程条文 BM25 与倒闸术语向量 RRF 秩融合检索、站—压上下文守卫（同站异压 block/downrank、无站名网省统领公平召回、跨站压制）、数值稳定归一与空授权集安全语义 | `src/grid_rag_sentinel/substation_rag_fetch/contracts.py` `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py` `src/grid_rag_sentinel/substation_rag_fetch/station_context.py` `src/grid_rag_sentinel/substation_rag_fetch/service.py` | `tests/test_substation_rag_fetch.py` `tests/test_station_voltage_guard.py` |
| `revoked_clause_drop` | 按查询操作时点剔除已废止、被替代、过期或未生效调度条款，阻断过期倒闸步骤 | `src/grid_rag_sentinel/revoked_clause_drop/contracts.py` `src/grid_rag_sentinel/revoked_clause_drop/lifecycle_guard.py` `src/grid_rag_sentinel/revoked_clause_drop/service.py` | `tests/test_revoked_clause_drop.py` |
| `evidence_span_checker` | 逐句证据跨度原文还原校验与可溯源答复合成，无合法有效依据时强制拒答 | `src/grid_rag_sentinel/evidence_span_checker/contracts.py` `src/grid_rag_sentinel/evidence_span_checker/span_verifier.py` `src/grid_rag_sentinel/evidence_span_checker/service.py` | `tests/test_evidence_span_checker.py` |
| `grid_compliance_log` | 调度问答权限与版本合规台账 WAL 落盘、原子 JSON 导出与零越权零废止核验 | `src/grid_rag_sentinel/grid_compliance_log/contracts.py` `src/grid_rag_sentinel/grid_compliance_log/ledger_auditor.py` `src/grid_rag_sentinel/grid_compliance_log/service.py` | `tests/test_grid_compliance_log.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | SQLite WAL 并发写入锁冲突与规程修订丢更新：启用 `WAL`、`busy_timeout`、`BEGIN IMMEDIATE` 有限重试事务及 `expected_version` 乐观锁校验，配合临时文件 `fsync + os.replace` 原子 JSON 落盘 | `src/grid_rag_sentinel/core/protocol_wal_db.py:234`、`src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:194` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_optimistic_lock_and_wal_concurrent_commit` |
| INV-02 | 同一规程族生效区间重叠与边界误判：采用左闭右开区间 `[effective_from, effective_to)` 检测同族同区 `ACTIVE` 条款重叠，阻断重叠提交并放行首尾紧邻接续修订 | `src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:39`、`src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:169` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_effective_period_overlap_and_adjacent_boundary` |
| INV-03 | 检索打分数值溢出、零方差退化与 `NaN/Inf` 传播：对极值分数采用 `max-shift` 对数和指数稳定 Softmax，对零方差或非有限输入安全回退，保证校准权重恒定有限且归一化 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:53`、`src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:76` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_numerical_stability_extreme_and_constant_scores` |
| INV-04 | BM25 与向量相似度量纲失配导致单路淹没：以可配 `rrf_k` 与确定性排序键执行 Reciprocal Rank Fusion，即使 BM25 原始分放大千倍仍保持融合排序严格不变 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:145` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_rrf_scale_invariance_prevents_bm25_domination` |
| INV-05 | 多轮指代消解与全角/罗马数字 NFKC 归一化导致原文字符 Offset 漂移：构建 `NormalizedTextMap` 逐字符反向投影表，使变电站、电压等级、母线与代词锚点严格切片还原原始话语 | `src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py:50`、`src/grid_rag_sentinel/dispatch_turn_parser/contracts.py:27` | `tests/test_dispatch_turn_parser.py::TestDispatchTurnParser::test_coreference_resolution_and_char_offset_integrity` |
| INV-06 | 空授权集或零召回场景下检索崩溃或回退全库越权：当 M2 裁剪后授权集为空时直接返回 `AUTHORIZED_SET_EMPTY` 零命中结果，禁止回退未过滤索引并由 M6 强制拒答 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:210` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_empty_authorized_set_safe_semantics_no_fallback` |
| INV-07 | 权限后置过滤污染 BM25 统计与拼批跨用户串权：在检索前于 M2 完成国/网/省/地四级区域 ACL 裁剪，且单条与多调度员拼批裁剪结果逐项恒等 | `src/grid_rag_sentinel/region_clearance_gate/acl_pruner.py:179`、`src/grid_rag_sentinel/region_clearance_gate/service.py:51` | `tests/test_region_clearance_gate.py::TestRegionClearanceGate::test_pre_filter_and_batch_single_invariance` |
| INV-08 | 规程废止或 ACL 变更后继续命中过期检索缓存：M3 每次提交同步刷新 `edition` 与 SHA-256 `config_hash`，M4 缓存键绑定 `(edition, config_hash, clearance_key, query)` 并在版本跃迁时即时清空旧缓存 | `src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:122`、`src/grid_rag_sentinel/substation_rag_fetch/service.py:45` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_config_hash_and_edition_cache_invalidation` |
| INV-09 | 换站后旧站电压串入新站检索、多站站压脱钩、同站异压条款词面排头、无站名网省统领规程被错杀：M1 逐站台账 + 当前焦点绑定（旧站行 `active=false` 并告警释放），M4 五分类上下文守卫按 `(context_tier,-rrf)` 排序，同站异压默认拦截至 `suppressed_hits`，无站名统领列 tier-0 公平召回，具名他站强压制；缓存键含上下文指纹 | `src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py`、`src/grid_rag_sentinel/substation_rag_fetch/station_context.py`、`src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py` | `tests/test_station_voltage_guard.py` |
