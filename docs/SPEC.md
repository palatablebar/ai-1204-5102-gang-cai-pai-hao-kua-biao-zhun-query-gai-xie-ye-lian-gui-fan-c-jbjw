# 技术规格与数据契约 (SPEC)

## 1. 系统边界与架构分层

本项目实现钢贸采购场景下的跨标准牌号查询改写与冶炼规范词典生效后端服务，运行环境限定为 **Python 3.11 纯标准库**（无第三方依赖、无前端构建、兼容 `linux/arm64` 与 `linux/amd64`）。

### 模块依赖有向无环图 (DAG)

所有跨模块调用均严格经由公开契约（`contracts.py`）、服务门面（`service.py`）或包入口（`__init__.py`），禁止跨子包直接导入内部算法引擎文件：

```text
core.edition_sqlite (SQLite WAL + CAS + 原子 JSON 落盘)
  ├── smelt_dict_store (M3)
  │     ├── standard_crosswalk (M2)
  │     ├── yield_floor_guard (M4) ──▶ alloy_lexer (M1)
  │     ├── beam_rewrite_engine (M5) ──▶ M1, M2, M3, M4
  │     └── rollout_window_mgr (M6)
  └── grade_replay_ledger (M7) ──▶ M3, M5, M6
```

## 2. 核心数据契约

### 2.1 词法输出 (`LexerResult`, M1)
- `tokens`: 有序非重叠 `AlloyToken` 元组，强制满足不变式 `raw_query[tok.start:tok.end] == tok.raw_text`。
- `thickness_specs`: `ParsedThickness`，以 `effective_thickness_mm()` 给出用于屈服折减的控制厚度（含正公差或范围上限）。
- `chemistry_limits`: `ParsedChemistry`，负值或超过 100% 的化学元素上限标记 `is_valid=False` 并记入 `warnings`。
- `impact_specs`: `ParsedImpact`，提取低温冲击温度（℃）与最小冲击功（J）。

### 2.2 词典快照 (`EditionSnapshot`, M3)
- `edition_id`: 冶炼标准版本标识（例如 `GB1591-2008`、`GB1591-2018`、`GB1591-2024-TIGHT`）。
- `edition_hash`: 对规范化 JSON 载荷计算的 SHA-256 摘要，作为缓存键 `(edition_id, edition_hash)` 的组成部分。
- `grades`: 只读 `MappingProxyType[str, GradeSpec]`，包含分厚度屈服强度折减曲线 `thickness_derating`、冲击温度/冲击功与化学元素上限。

### 2.3 低屈服禁代拦截单 (`DowngradeInterceptTicket`, M4)
- `rule_priority`: 严格词典序优先级 `P0_YIELD_FLOOR` > `P1_IMPACT_TOUGHNESS` > `P2_ALLOY_AND_CHEMISTRY` > `P3_SOFT_PREFERENCE`。
- `rule_code`: 包括 `YIELD_FLOOR_VIOLATION`、`EXCESSIVE_OVERGRADE_YIELD`、`IMPACT_TEMP_DOWNGRADE`、`IMPACT_ENERGY_FLOOR_VIOLATION`、`ALLOY_FAMILY_MISMATCH`、`CARBON_CEILING_EXCEEDED`、`SULFUR_CEILING_EXCEEDED`、`CEQ_WELDABILITY_EXCEEDED`。
- `soft_similarity_ignored`: 显式记录被硬门禁忽略的词面/共现相似度，用于防绕过审计。

### 2.4 束搜索改写结果 (`RewriteResult`, M5)
- `best_expression`: 跨标准逻辑改写表达式，例如 `(GB:Q355B OR EN:S355JR OR ASTM:A572Gr50 OR JIS:SM490B) AND (t<=16.5mm) AND (ReH>=345MPa) AND (C<=0.2%)`。
- `beam_candidates`: 经条件 `<EOS>` 概率与 Wu 长度归一化排序后的 Top-K 候选，任意路径内无重复牌号且全局状态集合去重。
- `intercepted_tickets`: 当前版本下被安全门禁拦截的全部低标/跨族替代候选。
- `source_grades`: 查询中出现的全部牌号提及（按原文顺序去重）；顶层 `canonical_grade`/`best_expression`/`accepted_grades`/`intercepted_tickets` 始终对应**首号主源**，保持单源契约向后兼容。
- `source_results`: 分源结果元组，每个并列源牌号对应一个 `SourceRewriteResult`（见 2.4.1）。单牌号查询长度为 1 且与顶层投影逐字段一致；并列采购（`Q355B、Q345B 各100吨`，分隔符 `、，,；;/` 或连词 `和/与/及`，`各` 为分发量词信号）长度等于并列源数。
- 并列源之间互不为替代候选：跨源牌号不会在彼此的候选池中被裁决，也不会产生 `source=A,candidate=B` 的降级单；显式替换/混配标记（`替换`/`替代`/`混配` 等）之后的牌号仍走主源候选拦截路径。

### 2.4.1 分源改写结果 (`SourceRewriteResult`, M5)
- 每个源牌号独立执行完整管线：M2 等价类展开 → M4 以**该源自己的**分厚度屈服折减曲线、冲击温/功额定与化学上限合并查询约束裁决 → M5 束搜索生成该源表达式。
- 字段包含 `source_grade`、`canonical_grade`、`best_expression`、`accepted_grades`、`beam_candidates`、`intercepted_tickets`（该源专属拦截单）、`warnings`、`thickness_mm`、`impact_temp_c`、`impact_joules`、`chemistry_limits`、`candidate_grades`。
- 查询级厚度/冲击/化学约束对每个源分别套用：同一候选在源 A 下通过、在源 B 下被硬门禁拦截时，候选保留在 A 的 `accepted_grades`/表达式中，并在 B 的 `intercepted_tickets` 中留单（票的 `source_grade` 为 B，含按 B 厚度折减后的两侧屈服值）。
- 某源牌号在当前词典版本缺失时，该源返回空表达式与 `grade_absent_in_edition:<grade>:<edition>` 警告，不影响其他源；`RewriteResult.to_dict()` 额外提供 `per_source_results` 别名与 `all_intercepted_tickets` 展平拦截单。
- M7 审计台账 `replay_ledger.source_results_json` 列持久化全部分源结果（含拦截单），旧库经 `ALTER TABLE` 轻量迁移。

### 2.5 版本切流与评估报告 (`RolloutStateView` / `RolloutEvalReport`, M6)
- `lock_version`: 每次 CAS 切换严格单调自增，并发陈旧写入触发 `OptimisticLockConflictError`（HTTP 409 / CLI 退出码 2）。
- `RolloutEvalReport`: 汇总 `precision_at_k`、`recall_at_k`、`mrr`、`ndcg_at_k`、`zero_hit_rate`、`intercept_rate`、`downgrade_leak_rate`；所有指标经 `safe_div` 保护，保证有限浮点输出（`allow_nan=False`）。

### 2.6 审计台账与原子快照 (`ReplayAuditEntry` / `LedgerExportReceipt`, M7)
- `replay_ledger` 表在 SQLite WAL 中持久化每条改写的版本哈希、锁版本、最终改写表达式及拦截单。
- `export_snapshot()` 通过同目录临时文件 + `fsync` + `os.replace` 原子写入 JSON，返回 `sha256_digest` 校验回执。

## 3. HTTP JSON API 端点

| 方法 | 路径 | 用途 | 状态码 |
| --- | --- | --- | --- |
| GET | `/healthz` | 服务健康检查、SQLite WAL 状态与当前生效版本 | 200 |
| GET | `/routes` | 路由清单 | 200 |
| GET | `/api/v1/editions` | 查询词典版本清单、生效状态与缓存失效统计 | 200 |
| GET | `/api/v1/crosswalk` | 查询全量等价类或 `?grade=<code>` 的规范代表元与候选 | 200 / 400 |
| GET | `/api/v1/ledger` | 查询已持久化审计台账（支持 `?edition=&limit=`） | 200 |
| POST | `/api/v1/lexer/analyze` | 词法切分并返回原文精确 Offset 高亮区间 | 200 / 400 |
| POST | `/api/v1/guard/check` | 单对牌号替代屈服下限与安全门禁裁决 | 200 / 400 |
| POST | `/api/v1/rewrite` | 端到端查询改写并写入 WAL 审计台账；并列钢号返回 `rewrite.source_results` 分源结果与各源拦截单 | 200 / 400 |
| POST | `/api/v1/rollout/switch` | 基于 `expected_version` 的 CAS 词典版本切流 | 200 / 409 / 400 |
| POST | `/api/v1/rollout/evaluate` | 空查询/零命中安全的离线指标评估与门禁裁决 | 200 / 400 |
| POST | `/api/v1/replay/diff` | 同一采购查询在两个标准版本下的确定性差异复核 | 200 / 400 |
