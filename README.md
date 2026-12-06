> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 电网调度规程对话检索与区域权限修订失效（grid-rag-sentinel）

纯 Python 3.11 标准库实现的电网调度规程对话检索与合规核验后端系统。系统将调度员多轮倒闸追问、国/网/省/地四级区域 ACL 前置裁剪、SQLite WAL 规程修订链版本传播、BM25 + 倒闸术语向量 RRF 混合检索、操作时点废止条款剔除、逐句原文字符跨度校验与合规台账落盘组织为 7 个物理隔离的功能子包。

## 核心能力

- **多轮倒闸指代消解与原文 Offset 映射（M1 `dispatch_turn_parser`）**：自动归一化全角字符与母线罗马数字，将“该站”“上述母线”“该线路”“上述主变”等追问指代绑定到前序轮次实体，同时保留原话字符级 `[char_start, char_end)` 偏移。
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
  revoked_clause_drop/                  # M5
  evidence_span_checker/                # M6
  grid_compliance_log/                  # M7
  cli.py                                # argparse 命令行入口
  server.py                             # ThreadingHTTPServer REST 服务
tests/                                  # 7 个模块独立单测 + 端到端集成测试
```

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
```

### 3. 启动本地 HTTP API 服务

```bash
PYTHONPATH=src python3 -m grid_rag_sentinel.server --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/healthz
curl http://127.0.0.1:8000/routes
```

### 4. 容器运行（Docker Compose）

```bash
docker compose up --build -d
curl http://127.0.0.1:18319/healthz
```
