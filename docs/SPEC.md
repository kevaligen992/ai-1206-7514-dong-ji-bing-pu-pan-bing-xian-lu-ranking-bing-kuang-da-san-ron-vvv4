# `ice_climb_rank` 技术契约与算法规格 (`SPEC`)

## 1. 输入数据结构与业务域契约

### 1.1 攀登者上下文 (`ClimberContext`)
- `guide_id`: 非空字符串（向导/领队编号）。
- `max_wi_grade`: 规范化等级 `WI2..WI7`（对应整数 `2..7`），兼容全角数字、大小写及 `+` 后缀归一化。
- `style_preference`: 枚举 `PURE_ICE` | `MIXED_ROCK_ICE` | `ALPINE_ANY`。
- `freezing_level_m`: 零度等温线海拔（米），合法范围 `(0.0, 8849.0]`，拒绝 `NaN`/`Inf`/非正数。
- `climb_time_utc`: ISO-8601 时间戳（支持 `Z`、`+08:00` 等偏置），统一转为 UTC `datetime`。
- `top_k`: 期望返回终排数量，`>= 1`。

### 1.2 候选冰瀑分段 (`IcePitchCandidate`)
- `pitch_id`: 唯一线路段标识。
- `crag_sector`: 所属沟谷/冰壁分区。
- `wi_grade`: `WI2..WI7`。
- `ice_style`: `PURE_ICE` | `MIXED_ROCK_ICE`。
- `slope_bucket`: `GENTLE_45_60` | `STEEP_60_75` | `VERTICAL_75_85` | `OVERHANG_MIXED_85P`。
- `ice_condition`: `SOLID_BLUE` | `BRITTLE_COLD` | `CANDLE_SHELL` | `MIXED_DRY`。
- `ice_thickness_cm`: 冰层厚度（cm）。
- `ice_surface_temp_c`: 冰面温度（°C）。
- `slope_angle_deg`: 实测坡度（度）。
- `elevation_m`: 冰壁海拔（米）。
- `candlestick_ratio`: 冰柱空心化比例 `[0.0, 1.0]`。
- `delamination_risk`: 冰岩剥离风险 `[0.0, 1.0]`。
- `ice_age_hours`: 最近一次稳定冻结距今小时数 `>= 0.0`。
- `solar_melt_windows`: 融冰危险时间窗列表 `[{"start": ISO8601, "end": ISO8601, "severity": str}]`。

### 1.3 冰况报告与读数溯源 (`ice_report_recall`)
- `IceConditionReport`：`report_id` 非空唯一；`status ∈ {ACTIVE, WITHDRAWN}`；含 `author/source/submitted_at_utc` 与 `readings[]`。
- `ReportReading`：`reading_id` 唯一，归属一个 `report_id` 与一个 `pitch_id`；`source_id` 标识独立读数来源（观测站/向导人工记录）；`quality ∈ {OK, SUSPECT, FAULTY}`，`faulty` 为显式故障标记；可携带 `features` 与旧安全分 `safety_logit/safety_prob`  attestation；`received_at_utc` 为记录到达时间（允许晚于报告撤回时间）。
- **裁决规则（`adjudicate`）**：对每个候选冰段聚合其全部读数与所属报告状态：
  - 存在 ≥1 条来自 `ACTIVE` 报告且非故障的读数 → `RANKABLE / USABLE_INDEPENDENT_READING`，列出 `usable_reading_ids` 与 `independent_source_ids`；
  - 仅存在故障读数（含 ACTIVE 报告内 `quality=FAULTY`）→ `QUARANTINED / FAULTY_READING_QUARANTINED`；
  - 读数全部来自 `WITHDRAWN` 报告 → `REVOKED / ALL_OLD_SCORES_REVOKED_BY_REPORT_WITHDRAWAL`，其 `reading_id` 全部进入撤回回执与 `ice_report_tombstones` 台账；
  - 该冰段在报告台账中无任何读数 → `UNTRACKED / NO_REPORT_READING`，目录/候选自带遥测仍作为基线证据，治理层不拦截。
- **撤回不可复活**：报告撤回后，任何携带该 `report_id` 的晚到记录在入口处被拒绝，写入 `ice_report_rejected_records`，原因码 `LATE_RECORD_AFTER_WITHDRAWAL`，且永不插入读数表；撤回台账与策略版本表相互独立，`crag_policy_vault` 的发布/回滚只追加策略版本，不触碰报告台账，因此策略回滚不能让 `REVOKED` 冰段重新入选。
- **候选行内故障标记**：候选 dict 携带 `faulty_reading=true`（或 `reading_quality/telemetry_quality/data_quality == "FAULTY"`）时，管线直接按 `FAULTY_READING_QUARANTINED` 掩码，并将其排除出自定义 Welford 基线拟合，避免故障值污染其他冰段的标准化统计。

### 1.4 单次排单的版本钉扎 (`version_pin`)
- `IceClimbPipeline.rank_pitches` 在请求开始时读取一次 `PolicyVersionSnapshot`，随后将同一 `config_hash` 与同一版 `CragPolicyDocument`（温度权重 + `MeltRerankPolicy` 半衰期权重/全局黑天窗）显式传入 `PitchSafetyRankerService.rank_queue(config_hash=..., temperature=...)` 与 `MeltAgeRerankService.rerank(config_hash=..., policy=...)`。
- 两个阶段的结果 `config_hash` 必须都等于钉扎快照哈希；返回体 `version_pin.consistent` 为真。并发发布/回滚只切换共享服务的当前可变状态与缓存，不影响已钉扎请求的判据。

## 2. 核心数学公式与数值容限

### 2.1 Welford 在线标准化 (`icethick_welford_norm`)
对每个数值特征列按序递推：
$$\mu_n = \mu_{n-1} + \frac{x_n - \mu_{n-1}}{n}, \quad M_{2,n} = M_{2,n-1} + (x_n - \mu_{n-1})(x_n - \mu_n)$$
样本方差 $\sigma^2 = \frac{M_{2,N}}{N}$（当 $N \ge 1$），标准化输出：
$$z_n = \begin{cases} 0.0, & \sigma^2 \le \epsilon_{\text{const}} \\ \frac{x_n - \mu_N}{\sqrt{\sigma^2 + \epsilon}}, & \text{otherwise} \end{cases}$$
其中 $\epsilon = 10^{-8}$。在均值偏移 $10^5$ 且微扰为 $10^{-3}$ 量级时，与 50 位 `Decimal` 计算方差相对误差 $< 10^{-8}$。

### 2.2 批不变平移 Softmax 与 LogSumExp (`pitch_safety_ranker`)
对任意单条请求的候选安全得分向量 $s \in \mathbb{R}^M$ 与布尔有效掩码 $m \in \{0, 1\}^M$：
- 掩码位 $m_i = 0$ 在归约前强制置为 $-\infty$。
- 若存在至少一个 $m_i = 1$，记 $s_{\max} = \max_{m_i=1} s_i$：
$$\text{LogSumExp}(s, m) = s_{\max} + \ln \sum_{m_i=1} \exp(s_i - s_{\max})$$
$$p_i = \begin{cases} \exp(s_i - \text{LogSumExp}(s, m)), & m_i = 1 \\ 0.0, & m_i = 0 \end{cases}$$
- 若整行全掩码（$\sum m_i = 0$），则所有 $p_i = 0.0$，返回 `ALL_MASKED_QUEUE`，不产生 `NaN`。
- `±500` 极端 Logits 下与 50 位 `Decimal` 参考实现绝对误差 `< 1e-6`；`batch=1` 与填充 `batch=8` 同下标误差 `< 1e-6`。
- **故障混入不变式**：同一批候选中混入故障/被撤回污染的冰段时，该段在归约前被掩码（`valid=False`，Logit 置 `-∞` 且不进入 LSE 求和），其余冰段的 `raw_logit` 与 `safety_prob` 与混入前逐位一致（`assertAlmostEqual(places=12)`）；自定义 Welford 基线仅在未被治理隔离的候选上拟合，故障读数不改变其余冰段的 `z` 值。

### 2.3 Hamilton 最大余额配额分配 (`icegrade_div_mix`)
给定有效候选总数 $N_{\text{avail}}$、目标长度 $K = \min(\text{top\_k}, N_{\text{avail}})$ 与桶权重 $w_b$：
1. 计算理论配额 $q_b = K \cdot \frac{w_b}{\sum_j w_j}$，先取下界 $a_b = \lfloor q_b \rfloor$。
2. 剩余名额 $R = K - \sum_b a_b$ 按小数余数 $q_b - a_b$ 降序（同余数按桶名字母序）逐一加 1。
3. 若桶 $b$ 实际可用候选数 $c_b < a_b$，将超额 $a_b - c_b$ 按可用余量与权重确定性回补至其他桶，确保 $\sum_b a_b = K$ 严格守恒。

### 2.4 融冰半开区间与新鲜度衰减 (`melt_age_rerank`)
- 危险窗判定：`start_utc <= climb_time_utc < end_utc`（半开区间 `[start_utc, end_utc)`）。
- 成冰新鲜度衰减系数：
$$f(\text{age}) = 2^{-\text{age\_hours} / H_{1/2}}$$
其中 $H_{1/2}$ 由策略配置 `freshness_half_life_hours` 指定（默认 `36.0` 小时）。重排得分：
$$S_{\text{final}} = w_{\text{safety}} \cdot p_{\text{safety}} + w_{\text{fresh}} \cdot f(\text{age}) - w_{\text{delam}} \cdot \text{delamination\_risk}$$

### 2.5 离线评测与退化状态码 (`ice_ndcg_eval`)
- `OK`：正常计算 `NDCG@k`、`MRR`、`Recall@k`。
- `EMPTY_RELEVANT_SET`：真实相关集合为空（`IDCG = 0`），不触发除零，单独计入 `empty_relevant_count`。
- `EMPTY_PREDICTIONS`：预测序列为空，指标记 `0.0` 并计入 `empty_predictions_count`。
- `ALL_NEGATIVE_BUCKET`：预测与相关集均非空但命中数为 `0`，计入 `all_negative_bucket_count`。

## 3. 错误码表
| 错误码 | 触发条件 | 对应模块 |
|---|---|---|
| `INVALID_WI_GRADE` | 攀登等级不在 `WI2..WI7` | `alpinist_ctx_prep` |
| `INVALID_FREEZING_ALTITUDE` | 冻结线海拔非有限数或越界 | `alpinist_ctx_prep` |
| `ZERO_VARIANCE_CONSTANT` | 特征列所有样本值相同 | `icethick_welford_norm` |
| `ALL_MASKED_QUEUE` | 批次内某行候选全部被掩码 | `pitch_safety_ranker` |
| `MELT_HAZARD_WINDOW_EXCLUDED` | 攀登时刻落入午后融冰半开窗 | `melt_age_rerank` |
| `STALE_VERSION_CONFLICT` | 发布/回滚携带过期版本号 | `crag_policy_vault` |
| `DB_PATH_UNWRITABLE` | 存储路径被普通文件阻断，切入内存降级 | `crag_wal_store` / `crag_policy_vault` |
| `JOURNAL_CHAIN_BROKEN` | 哈希链校验发现篡改或断链 | `icefall_rank_log` |
| `INVALID_ICE_REPORT` | 冰况报告/读数缺少 `report_id`、`pitch_id` 或结构非法 | `ice_report_recall` |
| `ICE_REPORT_NOT_FOUND` | 撤回/读数引用了不存在的报告 | `ice_report_recall` |
| `ICE_REPORT_DUPLICATE` | 同一 `report_id` 重复提交且未指定 `on_duplicate=skip` | `ice_report_recall` |
| `LATE_RECORD_AFTER_WITHDRAWAL` | 报告撤回后到达的旧记录被 tombstone 闸门拒绝（回执 `accepted=false`，严格模式抛错） | `ice_report_recall` |
| `FAULTY_READING_QUARANTINED` | 故障读数/候选被隔离掩码，不进入安全 Softmax 归约与 Welford 基线 | `ice_report_recall` / `pipeline` |
| `ALL_OLD_SCORES_REVOKED_BY_REPORT_WITHDRAWAL` | 冰段全部旧分仅来自已撤回报告，当次排单不予入选 | `ice_report_recall` |
