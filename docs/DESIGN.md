# 冬季冰瀑攀冰线路精排与冰况打散及融冰时效重排系统设计

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（精排重排与多样性-时效约束）
- 工程定位：纯 Python 3.11 标准库实现的冬季冰瀑攀冰线路候选队列精排、坡度/冰况均衡打散及午后融冰时效窗重排引擎，配合 SQLite WAL 乐观锁策略仓与 SHA-256 链式排单日志。
- 目标场景：攀冰向导在出发前依据队员 `WI2..WI7` 能力等级、纯冰/混合路线偏好及当日零度等温线海拔筛选冰瀑线路，系统先做安全精排与批不变校准，再按坡度与冰况配额滑动打散，并在出发时刻剔除午后向阳融冰危险窗后给出终排单与成冰时效排序。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `alpinist_ctx_prep` | 攀登者 WI 等级、冰况偏好与冻结海拔校验 | `AlpinistCtxPrepService.prepare_context` | `src/ice_climb_rank/alpinist_ctx_prep/service.py` `src/ice_climb_rank/alpinist_ctx_prep/contracts.py` | `tests/test_alpinist_ctx_prep.py` |
| `icethick_welford_norm` | 冰厚与冰温单趟 Welford 在线归一化 | `IceThickWelfordNormService.fit_transform` | `src/ice_climb_rank/icethick_welford_norm/service.py` `src/ice_climb_rank/icethick_welford_norm/contracts.py` | `tests/test_icethick_welford_norm.py` |
| `pitch_safety_ranker` | 批不变安全精排与平移 Softmax 校准 | `PitchSafetyRankerService.rank_batch` | `src/ice_climb_rank/pitch_safety_ranker/service.py` `src/ice_climb_rank/pitch_safety_ranker/contracts.py` | `tests/test_pitch_safety_ranker.py` |
| `icegrade_div_mix` | 坡度/冰况最大余额配额与滑动窗口打散 | `IceGradeDivMixService.diversify` | `src/ice_climb_rank/icegrade_div_mix/service.py` `src/ice_climb_rank/icegrade_div_mix/contracts.py` | `tests/test_icegrade_div_mix.py` |
| `melt_age_rerank` | 午后融冰半开窗剔除与成冰新鲜度衰减重排 | `MeltAgeRerankService.rerank` | `src/ice_climb_rank/melt_age_rerank/service.py` `src/ice_climb_rank/melt_age_rerank/contracts.py` | `tests/test_melt_age_rerank.py` |
| `crag_policy_vault` | SQLite WAL 策略发布/回滚与下游缓存失效 | `POST /api/v1/crag/policy/publish` / `CLI policy` | `src/ice_climb_rank/crag_policy_vault/service.py` `src/ice_climb_rank/crag_policy_vault/contracts.py` | `tests/test_crag_policy_vault.py` |
| `icefall_rank_log` | SHA-256 链式排单台账与原子快照导出 | `GET /api/v1/journal/verify` | `src/ice_climb_rank/icefall_rank_log/service.py` `src/ice_climb_rank/icefall_rank_log/contracts.py` | `tests/test_icefall_rank_log.py` |
| `ice_ndcg_eval` | 空集安全离线 NDCG@k / MRR / Recall@k 评测 | `POST /api/v1/eval/ndcg` / `CLI eval` | `src/ice_climb_rank/ice_ndcg_eval/service.py` `src/ice_climb_rank/ice_ndcg_eval/contracts.py` | `tests/test_ice_ndcg_eval.py` |
| `ice_report_recall` | 冰况报告提交/撤回、旧分溯源裁决与撤回 tombstone 台账（别名包 `ice_report_vault`） | `IceReportRecallService.submit_report/withdraw_report/adjudicate`；经现有精排入口 `IceClimbPipeline.rank_pitches`（`rerank --input` 的 `reports/withdrawals/late_records`）与 `POST /api/v1/ice-reports*` 生效 | `src/ice_climb_rank/ice_report_recall/service.py` `src/ice_climb_rank/ice_report_recall/contracts.py` | `tests/test_ice_report_recall.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 高海拔传感器基准偏移（`1e5`）与常数冰温序列 | 朴素二阶矩方差出现负值 `NaN` 或零方差除零崩溃 | Welford 单趟中心化递推，`eps` 置于开方内并标记零方差常数特征 | `src/ice_climb_rank/icethick_welford_norm/service.py` | `tests/test_icethick_welford_norm.py` |
| 极端安全分值（`±500`）与不等长队列动态填充 | 直接指数计算溢出，或填充位拉偏批内归一化与概率 | 最大值平移 LogSumExp/Softmax 对照 50 位 `Decimal`；冻结统计量并按有效掩码逐样本独立打分 | `src/ice_climb_rank/pitch_safety_ranker/service.py` | `tests/test_pitch_safety_ranker.py` |
| 多坡度桶按比例截断取整 | 各自四舍五入造成推荐总数多于或少于目标 `top_k` | Hamilton 最大余额法分配整数配额，缺额时按可供给桶回补，保证严格守恒 | `src/ice_climb_rank/icegrade_div_mix/service.py` | `tests/test_icegrade_div_mix.py` |
| 午后融冰窗口时区混用与端点边界 | 闭区间双计端点或本地时区与 UTC 偏差导致危险时段漏剔 | 全部窗口归一化 UTC 并严格使用半开区间 `[start_utc, end_utc)` 判定 | `src/ice_climb_rank/melt_age_rerank/service.py` | `tests/test_melt_age_rerank.py` |
| 策略并发发布与配置变更后陈旧缓存复用 | 旧版本覆盖新策略，或下游精排/重排/日志仍命中过期配置 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，变更后更新 `config_hash` 并广播失效下游缓存 | `src/ice_climb_rank/crag_policy_vault/service.py` | `tests/test_crag_policy_vault.py` |
| 离线评测全负分桶、无相关线或空预测输出 | 计算 `NDCG@k` 或 `MRR` 除零报错或虚高平均分 | 显式分离 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 计数 | `src/ice_climb_rank/ice_ndcg_eval/service.py` | `tests/test_ice_ndcg_eval.py` |
| 不可写数据库路径或阻塞文件占坑 | 启动或落盘直接抛出 `OperationalError` 中断服务 | 捕获路径阻塞并自动切换内存降级模式，返回 `degraded=True` 与诊断原因码 | `src/ice_climb_rank/crag_wal_store.py` | `tests/test_crag_policy_vault.py` |
| 冰况报告撤回后整批停排 vs 沿用污染安全分 | 整批停排会耽误已有独立读数的混合陡壁；照常排则污染分可能进入 Softmax | 报告-读数-冰段三级溯源：撤回只吊销该报告名下旧分并写 `(report_id,pitch_id)` tombstone；存在 ACTIVE 独立读数的混合陡壁判 `RANKABLE` 照常排单，仅靠撤回报告供证的冰段掩码剔除 | `src/ice_climb_rank/ice_report_recall/service.py` `src/ice_climb_rank/pipeline.py` | `tests/test_ice_report_recall.py` |
| 撤回后晚到旧记录 / 策略回滚试图复活受影响冰段 | 晚到记录绕过撤回时序；回滚重放旧策略文档可能连带恢复旧判据 | 晚到记录在 `ingest_reading` 入口按 `report_id` tombstone 拒绝并留痕 `ice_report_rejected_records`；报告台账与策略版本表分表独立，回滚只新增策略版本，管线每次排单都重新裁决 | `src/ice_climb_rank/ice_report_recall/service.py` `src/ice_climb_rank/crag_policy_vault/service.py` | `tests/test_ice_report_recall.py` |
| 并发换版导致精排与融冰重排使用不同判据 | 另一线程在精排与融冰之间发布/回滚，共享服务的 `config_hash`/权重被实时切换 | 单次 `rank_pitches` 开头钉扎一个 `PolicyVersionSnapshot`，显式传 `config_hash/temperature` 给精排、传 `config_hash/MeltRerankPolicy` 给融冰；两阶段结果哈希必须等于钉扎哈希并输出 `version_pin.consistent` | `src/ice_climb_rank/pipeline.py` `src/ice_climb_rank/pitch_safety_ranker/service.py` `src/ice_climb_rank/melt_age_rerank/service.py` | `tests/test_ice_report_recall.py::test_concurrent_policy_switch_...` |
| 同批候选混入故障读数污染其余冰段概率 | 故障值进入批内 Softmax 分母或 Welford 基线，拉偏健康冰段 | 故障/撤回冰段在归约前掩码（不进 LSE），自定义 Welford 只拟合未隔离候选；掩码隔离使其余冰段概率与混入前一致 | `src/ice_climb_rank/pipeline.py` `src/ice_climb_rank/pitch_safety_ranker/service.py` | `tests/test_ice_report_recall.py::test_faulty_reading_mixed_in_batch_...` |

## 4. 核心一致性与工程不变式
- **批不变性与数值精度**：同一候选冰段在 `batch=1` 与填充至 `batch=8` 时，安全分数与校准概率偏差 `< 1e-6`；`±500` Logits 下对数配分函数与 50 位 `Decimal` 参考误差 `< 1e-6`。故障/撤回冰段被掩码后，同批其余冰段的安全概率与故障混入前一致（`places=12`）。
- **配额守恒与哈希链完整性**：打散阶段输出配额总和恒等于 `min(top_k, eligible_count)`；排单日志满足 `prev_hash[i] == entry_hash[i-1]`；策略版本号 `version` 严格单调递增。
- **报告撤回台账单调且与策略版本解耦**：撤回后 `ice_report_tombstones` 只增不改；晚到记录一律拒绝留痕；策略发布/回滚不修改报告台账，`REVOKED` 冰段在任意后续策略版本下都不会重新入选，除非出现新的 ACTIVE 独立报告读数。
- **单次排单判据版本钉扎**：一次 `rank_pitches` 内精排与融冰重排使用同一 `config_hash` 与同一版权重/窗口判据，`version_pin.consistent == true`。
- **有向无环依赖**：9 个业务子包仅通过 `contracts.py` 与 `service.py` 衔接，无反向或环形依赖（`ice_report_recall` 仅依赖 `crag_wal_store` 与自身契约）。

## 5. 当前范围与运行边界
- 本项目仅使用 Python 3.11 标准库运行，不依赖第三方科学计算包或外部网络接口。
- 单机 SQLite WAL 模式服务单节点进程，不包含跨机房分布式共识协调；报告撤回台账与策略仓共用同一 WAL 库，文件不可写时随 `CragWalStore` 降级为进程内内存态（降级期间撤回状态不跨进程持久）。
