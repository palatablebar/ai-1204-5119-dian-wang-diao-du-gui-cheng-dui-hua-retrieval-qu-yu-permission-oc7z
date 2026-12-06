> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 电网调度规程对话检索与区域权限修订失效（grid-rag-sentinel）

纯 Python 3.11 标准库实现的电网调度规程对话检索与合规核验后端系统。系统将调度员多轮倒闸追问、国/网/省/地四级区域 ACL 前置裁剪、SQLite WAL 规程修订链版本传播、BM25 + 倒闸术语向量 RRF 混合检索、操作时点废止条款剔除、逐句原文字符跨度校验与合规台账落盘组织为 7 个物理隔离的功能子包。

## 核心能力

- **多轮倒闸指代消解与原文 Offset 映射（M1 `dispatch_turn_parser`）**：自动归一化全角字符与母线罗马数字，将“该站”“上述母线”“该线路”“上述主变”等追问指代绑定到前序轮次实体，同时保留原话字符级 `[char_start, char_end)` 偏移。
- **换站站压台账与站—压分别绑定（M1+M4 站压守卫）**：逐站保留跨轮电压台账，切换变电站时旧站电压标记失效并从当前检索上下文剔除；当次多站问询为每个站分别保留 `station→voltage_kv` 绑定，杜绝“旧站电压串入新站”“多站电压压成扁平列表串压”。M4 据此对同站异压条款执行 `block`（默认拦截入 `suppressed_hits`）/`downrank`（降级排序）策略并保证其不排头，对无具体站名的国/网/省统领规程按 `STATION_AGNOSTIC_GOVERNANCE` 公平召回、不因缺站名被错杀，跨站具体站级条款仍保持强压制。
- **网省区域 ACL 前置裁剪与拼批不变性（M2 `region_clearance_gate`）**：在检索建索引前按国调/网调/省调/地调层级及区域前缀裁剪语料，保证未授权条款不污染 BM25 统计，且单条与拼批裁剪结果严格一致。
- **SQLite WAL 规程修订链与版本哈希传播（M3 `protocol_chain_store`）**：通过 `WAL` + `BEGIN IMMEDIATE` + 乐观锁 `expected_version` 防止并发修订丢更新；拦截同族左闭右开生效区间重叠；每次修订或 ACL 变更均原子递增 `edition` 并重算 SHA-256 `config_hash`。
- **混合检索 RRF 秩融合与安全语义（M4 `substation_rag_fetch`）**：融合 BM25 与倒闸术语稠密向量，采用量纲无关 RRF 与数值稳定 Softmax 权重校准；授权集为空时返回安全空集语义而不回退全库；缓存键绑定 `(edition, config_hash)` 自动失效。
- **操作时点废止阻断（M5 `revoked_clause_drop`）**：按 `operation_at` 剔除 `REVOKED`、`SUPERSEDED`、`DRAFT`、已过期及尚未生效条款，阻断过期倒闸步骤。
- **逐句证据跨度原文还原与强制拒答（M6 `evidence_span_checker`）**：逐句校验证据引用与条款原文完全一致，无有效合法依据时强制拒答并说明拦截原因。
- **合规台账落盘与原子导出（M7 `grid_compliance_log`）**：独立复核零越权、零废止与版本一致性，落盘至 SQLite WAL 并支持 `fsync + os.replace` 原子 JSON 导出。

## 目录结构

```text
configs/grid_dispatch_rag.json          # 运行时检索、权限、证据与存储参数
docs/SPEC.md                            # 架构契约、权限矩阵与 API 规范
sample_data/grid_protocols_normal.json  # 正常多区域多版本调度规程与问询样例
sample_data/grid_dispatch_degraded.json # 跨区越权、废止条款、未来条款与脏输入样例
src/grid_rag_sentinel/
  core/protocol_wal_db.py               # SQLite WAL 事务封装与原子 JSON 落盘
  dispatch_turn_parser/                 # M1
  region_clearance_gate/                # M2
  protocol_chain_store/                 # M3
  substation_rag_fetch/                 # M4
    contracts.py                        # 命中/结果契约（含 context_status、suppressed_hits）
    hybrid_ranker.py                    # BM25 + 术语向量 RRF 与站压上下文重排/拦截
    station_context.py                  # 站—压绑定分类、无站名统领识别与电压守卫策略
    service.py                          # edition/config_hash 缓存（键含站压上下文指纹）
  revoked_clause_drop/                  # M5
  evidence_span_checker/                # M6
  grid_compliance_log/                  # M7
  cli.py                                # argparse 命令行入口（demo/degraded/guard/query/revoke-protocol）
  server.py                             # ThreadingHTTPServer REST 服务
tests/                                  # 7 个模块独立单测 + 端到端集成测试 + 站压守卫专项测试
```

专项样例：

- `sample_data/grid_protocols_normal.json`：正常多区域多版本规程与问询样例（含无站名省调统领规程 `GD-EC-JS-GOV-UMBRELLA-01` 与梅里同站 220kV 异压条款 `GD-EC-JS-MEILI-220-01`）。
- `sample_data/grid_station_voltage_guard.json`：换站旧压失效、同站异压诱饵、当次多站站压分别保留、无站名统领召回、网调跨站统领 5 个守卫情景及期望不变量。

## 快速运行（零第三方依赖）

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与异常场景自检

```bash
# 正常多轮倒闸问询 + 在线废止条款缓存失效演示
PYTHONPATH=src python3 -m grid_rag_sentinel.cli demo

# 跨区越权、废止条款、未来条款、脏输入与重叠生效期冲突拦截演示
PYTHONPATH=src python3 -m grid_rag_sentinel.cli degraded

# 站压守卫专项自检：换站旧压失效、同站异压拦截、多站站压分别保留、无站名统领召回
# 输出每个情景的逐项不变量检查；全部通过时退出码为 0，否则为 1
PYTHONPATH=src python3 -m grid_rag_sentinel.cli guard
```

也可以直接用既有 `query` 问答入口加载守卫样例（`--seed` 指向专项数据集，`--turn` 可重复）：

```bash
PYTHONPATH=src python3 -m grid_rag_sentinel.cli --db /tmp/guard.db query \
  --dispatcher-id OP-JS-042 --region CN-EC-JS --tier PROVINCIAL \
  --operation-at 2026-10-15T09:30:00+08:00 \
  --seed sample_data/grid_station_voltage_guard.json \
  --turn "梅里500kV变电站Ⅰ母冷备用转检修，需要先了解保护压板和二次空开的操作要求。" \
  --turn "现在切换到车坊220kV变电站，车梅2431线准备合环倒负荷。" \
  --turn "该线路合环倒负荷时对电压差和相角差有哪些限额要求？"
```

### 3. 启动本地 HTTP API 服务

```bash
PYTHONPATH=src python3 -m grid_rag_sentinel.server --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/healthz
curl http://127.0.0.1:8000/routes
```

默认种子为 `sample_data/grid_protocols_normal.json`（已含站压守卫语料）。也可用专项样例启动：

```bash
PYTHONPATH=src python3 -m grid_rag_sentinel.server --host 127.0.0.1 --port 8000 \
  --db /tmp/grid_guard.db --seed sample_data/grid_station_voltage_guard.json

# M1：查看换站后的站—压绑定（旧站梅里500kV 保留在 station_ledger 且 active=false）
curl -s -X POST http://127.0.0.1:8000/api/turns/parse -H 'Content-Type: application/json' -d '{
  "session_id":"guard-demo",
  "turns":["梅里500kV变电站Ⅰ母冷备用转检修。",
           "现在切换到车坊220kV变电站，车梅2431线准备合环倒负荷。",
           "该线路合环倒负荷时对电压差和相角差有哪些限额要求？"]
}'

# M1-M7 现网问答入口：同站异压条款进入 suppressed_hits，正确站压条款与无站名统领规程被引用
curl -s -X POST http://127.0.0.1:8000/api/compliance/query -H 'Content-Type: application/json' -d '{
  "session_id":"guard-query",
  "dispatcher_id":"OP-JS-042","dispatcher_region":"CN-EC-JS","dispatcher_tier":"PROVINCIAL",
  "operation_at":"2026-10-15T09:30:00+08:00",
  "turns":["梅里500kV变电站Ⅰ母冷备用转检修合接地刀闸前，需要退出哪些保护压板、断开哪些电压互感器二次空开？"]
}'
```

### 4. 容器运行（Docker Compose）

```bash
docker compose up --build -d
curl http://127.0.0.1:18319/healthz
```
