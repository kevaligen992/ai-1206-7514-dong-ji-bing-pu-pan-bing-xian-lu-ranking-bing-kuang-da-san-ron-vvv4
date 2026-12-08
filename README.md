> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 冬季冰瀑攀冰线路精排与冰况打散及融冰时效重排 (`ice_climb_rank`)

纯 Python 3.11 标准库实现的冬季冰瀑攀冰线路精排、冰壁坡度/冰况多样性打散与午后融冰时效窗重排引擎（CLI + `ThreadingHTTPServer` JSON API）。

## 核心功能

- **攀冰向导上下文校验 (`alpinist_ctx_prep`)**：规范化攀登者 `WI2..WI7` 能力等级、纯冰/混合风格偏好及零度等温线海拔（`freezing_level_m`）校验。
- **冰厚与冰温稳健归一化 (`icethick_welford_norm`)**：单趟 Welford 在线均值与方差归约，在高基准偏移（如 `1e5`）与零方差常数特征下保持数值稳定，不出现除零或负方差。
- **批不变冰段安全精排 (`pitch_safety_ranker`)**：单条与填充批次推理结果逐项对齐，配合平移 LogSumExp/Softmax 极端分值防溢出与 `config_hash` 缓存。
- **坡度与冰况打散 (`icegrade_div_mix`)**：基于 Hamilton 最大余额法保证名额总和严格守恒，并在滑动窗口内打散连续同坡度/同冰况冰段。
- **午后融冰半开窗剔除与冰龄衰减重排 (`melt_age_rerank`)**：将多时区融冰危险窗统一为 UTC 半开区间 `[start_utc, end_utc)` 剔除高风险向阳冰瀑，并按成冰新鲜度指数衰减重排。
- **岩壁策略库与下游缓存联动 (`crag_policy_vault`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观版本锁发布或回滚坡度配额与融冰窗口策略，实时更新 `config_hash` 并使下游缓存失效；不可写路径时降级至内存态运行。
- **冰况报告撤回与旧分裁决 (`ice_report_recall`)**：报告/读数溯源台账（SQLite WAL tombstone）在报告撤回时逐冰段判定旧分是否仍可用于当次排单——有 ACTIVE 独立读数的混合陡壁照常入选，仅靠撤回报告供证的冰段掩码剔除；撤回后晚到旧记录一律拒绝留痕，策略回滚不能复活受影响冰段。单次排单对精排与融冰重排钉扎同一版 `config_hash`/判据；故障读数混入同批时其余冰段安全概率保持不变。
- **防篡改排单日志 (`icefall_rank_log`)**：SHA-256 哈希链式台账与临时文件 `fsync` + `os.replace` 原子快照导出。
- **离线评测 (`ice_ndcg_eval`)**：计算 `NDCG@k`、`MRR`、`Recall@k`，显式区分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET`。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示与子命令
PYTHONPATH=src python3 -m ice_climb_rank.cli demo
PYTHONPATH=src python3 -m ice_climb_rank.cli degraded
PYTHONPATH=src python3 -m ice_climb_rank.cli rerank --climber-grade WI5 --preference PURE_ICE --freezing-level-m 3800 --climb-time-utc 2026-01-18T06:45:00Z
PYTHONPATH=src python3 -m ice_climb_rank.cli policy show
PYTHONPATH=src python3 -m ice_climb_rank.cli eval

# 冰况报告撤回场景：用现有精排入口输出当次向导推荐名单
# （场景文件内含 reports -> withdrawals -> late_records 完整时序）
PYTHONPATH=src python3 -m ice_climb_rank.cli --db /tmp/ice_vault.sqlite \
  rerank --input sample_data/report_recall_scenario.json

# 报告台账运维子命令
PYTHONPATH=src python3 -m ice_climb_rank.cli --db /tmp/ice_vault.sqlite report list
PYTHONPATH=src python3 -m ice_climb_rank.cli --db /tmp/ice_vault.sqlite report withdraw \
  --report-id RPT-CONTAM-ST07-20260118 --reason sensor_calibration_fault
PYTHONPATH=src python3 -m ice_climb_rank.cli --db /tmp/ice_vault.sqlite report adjudicate \
  --pitch-ids SQG-MIXED-FANG,SQG-ONLY-CONTAM

# 启动 HTTP 服务（默认 0.0.0.0:8000，容器映射 20014:8000）
PYTHONPATH=src python3 -m ice_climb_rank.server --host 0.0.0.0 --port 8000
```

报告治理 HTTP 入口：`GET /api/v1/ice-reports`、`POST /api/v1/ice-reports`（提交）、
`POST /api/v1/ice-reports/withdraw`、`POST /api/v1/ice-reports/adjudicate`；
`POST /api/v1/pitches/rank` 请求体亦可直接携带 `reports` / `withdrawals` / `late_records`，
排单返回新增 `report_governance`、`governance_decisions` 与 `version_pin` 字段。

## 目录结构

- `configs/`：默认岩壁策略配置与种子冰瀑线路库
- `sample_data/`：含多时区、脏数据、常数冰温、空集评测样例与 `report_recall_scenario.json` 报告撤回完整时序场景
- `docs/`：`DESIGN.md` 与 `SPEC.md`
- `src/ice_climb_rank/`：9 个独立业务子包（含 `ice_report_recall` 报告撤回裁决，`ice_report_vault` 为兼容别名包）与编排层（`crag_wal_store.py`、`pipeline.py`、`cli.py`、`server.py`）
- `tests/`：各子包独立单元测试与端到端集成测试（含 `test_ice_report_recall.py`）
