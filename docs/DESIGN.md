# 系统设计文档 · 电网调度规程对话检索与区域权限修订失效（`grid_rag_sentinel`）

## 1. 系统定位与架构概览

- 项目名称：电网调度规程对话检索与区域权限修订失效（`grid_rag_sentinel`）
- 所属方向：`AI/ML - 搜索与推荐`
- 交付形态：纯 Python 3.11 标准库后端（CLI + ThreadingHTTPServer + SQLite WAL）
- 规模档位：精简（`compact`）
- 核心业务主线：电网调度员多轮倒闸问询与规程版本链及网省 ACL → 严禁跨区越权与废止规程引用的逐句证据核验报告
- **业务对象与输出**：对象：电网调度员多轮倒闸问询与规程版本链及网省 ACL；结果：严禁跨区越权与废止规程引用的逐句证据核验报告
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `dispatch_turn_parser` | 调度员多轮倒闸追问上下文指代消解、变电站/电压等级切分、逐站—压台账与切换失效重算及原文字符级 Offset 映射 | 模块门面 `service.py` | `src/grid_rag_sentinel/dispatch_turn_parser/contracts.py`、`src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py`、`src/grid_rag_sentinel/dispatch_turn_parser/service.py` | `tests/test_dispatch_turn_parser.py`、`tests/test_station_voltage_guard.py` |
| `region_clearance_gate` | 国调/网调/省调/地调网省区域 ACL 前置裁剪与单条/拼批不变性权限隔离 | 模块门面 `service.py` | `src/grid_rag_sentinel/region_clearance_gate/contracts.py`、`src/grid_rag_sentinel/region_clearance_gate/acl_pruner.py`、`src/grid_rag_sentinel/region_clearance_gate/service.py` | `tests/test_region_clearance_gate.py` |
| `protocol_chain_store` | SQLite WAL 调度规程修订链乐观锁版本管理、生效期重叠冲突拦截与配置哈希缓存失效 | 模块门面 `service.py` | `src/grid_rag_sentinel/protocol_chain_store/contracts.py`、`src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py`、`src/grid_rag_sentinel/protocol_chain_store/service.py` | `tests/test_protocol_chain_store.py` |
| `substation_rag_fetch` | 规程条文 BM25 与倒闸术语向量 RRF 秩融合检索、站—压上下文守卫（同站异压拦截/降级、无站名网省统领公平召回、跨站强压制）、数值稳定归一与空授权集安全语义 | 模块门面 `service.py` | `src/grid_rag_sentinel/substation_rag_fetch/contracts.py`、`src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py`、`src/grid_rag_sentinel/substation_rag_fetch/station_context.py`、`src/grid_rag_sentinel/substation_rag_fetch/service.py` | `tests/test_substation_rag_fetch.py`、`tests/test_station_voltage_guard.py` |
| `revoked_clause_drop` | 按查询操作时点剔除已废止、被替代、过期或未生效调度条款，阻断过期倒闸步骤 | 模块门面 `service.py` | `src/grid_rag_sentinel/revoked_clause_drop/contracts.py`、`src/grid_rag_sentinel/revoked_clause_drop/lifecycle_guard.py`、`src/grid_rag_sentinel/revoked_clause_drop/service.py` | `tests/test_revoked_clause_drop.py` |
| `evidence_span_checker` | 逐句证据跨度原文还原校验与可溯源答复合成，无合法有效依据时强制拒答 | 模块门面 `service.py` | `src/grid_rag_sentinel/evidence_span_checker/contracts.py`、`src/grid_rag_sentinel/evidence_span_checker/span_verifier.py`、`src/grid_rag_sentinel/evidence_span_checker/service.py` | `tests/test_evidence_span_checker.py` |
| `grid_compliance_log` | 调度问答权限与版本合规台账 WAL 落盘、原子 JSON 导出与零越权零废止核验 | 模块门面 `service.py` | `src/grid_rag_sentinel/grid_compliance_log/contracts.py`、`src/grid_rag_sentinel/grid_compliance_log/ledger_auditor.py`、`src/grid_rag_sentinel/grid_compliance_log/service.py` | `tests/test_grid_compliance_log.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 边界输入与退化状态处理（版本生效时间窗重叠控制） | SQLite WAL 并发写入锁冲突与规程修订丢更新：启用 `WAL`、`busy_timeout`、`BEGIN IMMEDIATE` 有限重试事务及 `expected_version` 乐观锁校验，配合临时文件 `fsync + os.replace` 原子 JSON 落盘 | `src/grid_rag_sentinel/core/protocol_wal_db.py:234`、`src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:194` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_optimistic_lock_and_wal_concurrent_commit` |
| 并发更新乐观锁冲突拦截 | 同一规程族生效区间重叠与边界误判：采用左闭右开区间 `[effective_from | effective_to)` 检测同族同区 `ACTIVE` 条款重叠，阻断重叠提交并放行首尾紧邻接续修订 | `src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:39`、`src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:169` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_effective_period_overlap_and_adjacent_boundary` |
| 极端得分数值溢出稳定性 | 边界输入与退化状态处理（极端得分数值溢出稳定性） | 检索打分数值溢出、零方差退化与 `NaN/Inf` 传播：对极值分数采用 `max-shift` 对数和指数稳定 Softmax，对零方差或非有限输入安全回退，保证校准权重恒定有限且归一化 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:53`、`src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:76` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_numerical_stability_extreme_and_constant_scores` |
| 空集与零正样本安全评测 | 边界输入与退化状态处理（空集与零正样本安全评测） | BM25 与向量相似度量纲失配导致单路淹没：以可配 `rrf_k` 与确定性排序键执行 Reciprocal Rank Fusion，即使 BM25 原始分放大千倍仍保持融合排序严格不变 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:145` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_rrf_scale_invariance_prevents_bm25_domination` |
| 多字节混排与偏移映射保真 | 边界输入与退化状态处理（多字节混排与偏移映射保真） | 多轮指代消解与全角/罗马数字 NFKC 归一化导致原文字符 Offset 漂移：构建 `NormalizedTextMap` 逐字符反向投影表，使变电站、电压等级、母线与代词锚点严格切片还原原始话语 | `src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py:50`、`src/grid_rag_sentinel/dispatch_turn_parser/contracts.py:27` | `tests/test_dispatch_turn_parser.py::TestDispatchTurnParser::test_coreference_resolution_and_char_offset_integrity` |
| 多路异构分数融合与位置纠偏 | 边界输入与退化状态处理（多路异构分数融合与位置纠偏） | 空授权集或零召回场景下检索崩溃或回退全库越权：当 M2 裁剪后授权集为空时直接返回 `AUTHORIZED_SET_EMPTY` 零命中结果，禁止回退未过滤索引并由 M6 强制拒答 | `src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py:210` | `tests/test_substation_rag_fetch.py::TestSubstationRagFetch::test_empty_authorized_set_safe_semantics_no_fallback` |
| 单条与拼批推理结果一致性 | 权限后置过滤污染 BM25 统计与拼批跨用户串权：在检索前于 M2 完成国/网/省/地四级区域 ACL 裁剪 | 且单条与多调度员拼批裁剪结果逐项恒等 | `src/grid_rag_sentinel/region_clearance_gate/acl_pruner.py:179`、`src/grid_rag_sentinel/region_clearance_gate/service.py:51` | `tests/test_region_clearance_gate.py::TestRegionClearanceGate::test_pre_filter_and_batch_single_invariance` |
| 版本与参数变更缓存自动失效 | 边界输入与退化状态处理（版本与参数变更缓存自动失效） | 规程废止或 ACL 变更后继续命中过期检索缓存：M3 每次提交同步刷新 `edition` 与 SHA-256 `config_hash`，M4 缓存键绑定 `(edition, config_hash, clearance_key, query)` 并在版本跃迁时即时清空旧缓存 | `src/grid_rag_sentinel/protocol_chain_store/revision_ledger.py:122`、`src/grid_rag_sentinel/substation_rag_fetch/service.py:45` | `tests/test_protocol_chain_store.py::TestProtocolChainStore::test_config_hash_and_edition_cache_invalidation` |
| 换站串压与无站名统领漏召回 | 多轮换站把历史站压收成末项、旧站电压随扁平电压列表带入新站检索；同站异压近似条款凭词面排头；无站名网省统领规程被站名惩罚错杀；放宽跨站又怕串站 | M1 建立逐站电压台账与当前焦点绑定，换站即释放旧站电压并对当次多站分别保留 `station→voltage`；M4 以 `station_context` 五分类做通道惩罚与 `(context_tier,-rrf)` 重排，同站异压默认 `block` 进 `suppressed_hits`（可选 `downrank/off`），无站名统领列为 tier-0 永不因缺名受压，具名他站维持强压制；缓存键追加上下文指纹 | `src/grid_rag_sentinel/dispatch_turn_parser/turn_resolver.py`、`src/grid_rag_sentinel/substation_rag_fetch/station_context.py`、`src/grid_rag_sentinel/substation_rag_fetch/hybrid_ranker.py` | `tests/test_station_voltage_guard.py`、`tests/test_dispatch_turn_parser.py` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
