# ctxopt 调试手册 —— 低代码 Agent 上下文策略优化实验

对应实验入口：`antomnievo/example/ctxopt/ctxopt.py`（`python -m antomnievo.example.ctxopt.ctxopt`）。

外部运行时脚本位于 `~/work/agentbase/evaluation/antomnievo_context/examples/`，通过 subprocess 调用。其中 `evaluate.py` 已为 ctxopt 精简（只判定 accuracy，不再计算成本/加权分，见 §3.3）；其余脚本未改动。

## 1. 可调参数（tunable artifacts）

初始产物：`tasks/ctxopt-base/policy.json`（基线 threshold 0.5——GLM-5.2 上下文 1M 下的起点）。格式 `agentbase-context-policy-v1`，**恰好两个可调键**：

| 参数 | 基线值 | 用途 |
|---|---|---|
| `compress_threshold` | `0.5` | 上下文压缩触发阈值，取值 (0, 1]。越小越早压缩（省 input tokens、多 compaction、丢事实风险高）；越大越晚压缩（贵但保真）。generate.py 会与草稿读回值逐一核对，**必须始终显式声明**。 |
| `compress_instruction` | `"压缩"` | 压缩模型收到的自然语言指令，决定压缩摘要保留什么。按 sha256 与草稿读回值比对，修改时保持普通字符串值即可。有效指令应明确"保留什么"（数字/参数/命名实体/日期/决策/选项字母等**信息类别**），而非泛泛而谈。 |

**通用性约束**（schema 中强制，proposer 必须遵守）：指令将被应用于跨领域（法律/金融/代码/多文档 QA…）的**未见过的 case**。必须提炼失败的底层**类别**，禁止把观察到失败的具体话题/题目写进指令（如"股价"、"法条"、某道基准题）——描述方式要保证对没见过的 case 同样有效。拿不准就删掉具体提法、保留抽象规则。

两者是配对调参：激进的 threshold 需要一条能保住 fact-gate / MCQ 证据的 instruction。proposer 只能改这两个键——其余平台侧配置（`enableContextStrategy`、`contextStrategy.type`、`retainRecentTokens`、model 等）由 Registry 冻结摘要保证不可变，**改了会被 generate.py 拒绝（exit 2）**。schema 见 `antomnievo/model/tunable_artifact_defs/ctxopt_tunable_artifact_def.py`。

## 2. 一次 rollout+evaluate 周期的数据流

```
candidate policy.json
  │ sync_compress_config.py   （lx agent pull → 覆写 instruction+threshold → dry-run → save-draft → 读回校验）
  ▼ ws_draft_<id>（每个 candidate 缓存，见 ContextOptSystem._draft_versions）
generate.py --case-id … --workspace <tmp>/generate
  ▼ <tmp>/generate/<case_id>/rollout.json
evaluate.py --rollout <tmp>/generate
  ▼ <tmp>/generate/<case_id>/evaluation.json
SystemResult / EvaluationResult（读回内存后 tmp 目录自动清理）
```

tmp 目录由 `ContextOptOptimizer._run_and_evaluate` 创建，布局：`sync/<candidate>/`（sync 工作区）、`generate/<case_id>/`（rollout 工作区 + 评分）。

## 3. 外部脚本 CLI 全参

### 3.1 sync_compress_config.py —— 产物写回草稿

```
.venv/bin/python sync_compress_config.py \
  [--agent-code <code>] \             # 默认 agentbase_verify_161486_antomnievo_context_v1
  [--source-version ws_draft_xxx] \  # 基于哪个版本 pull DSL；缺省为 agent 当前默认配置
  --artifact-dir <dir> \             # policy.json 目录（或单文件 bundle）
  --name <draft 名> \                # save 模式必填
  [--api-key-file <0600 文件>] \       # 默认 local/api-key
  [--model Kimi-K3-256K] [--no-thinking] \
  [--lx lx] [--skip-dry-run] [--dry-run-only] \
  [--workspace <run 目录>]           # 缺省 local/manual-demo/sync-<ts>；实验里指到 tmp 下
```

- **save 模式**：产出 `sync.json`，末行 stdout 也是同一 JSON；`version`（`ws_draft_<id>`）与 `verified` 是装配入口关心的字段。exit 2 = 读回不匹配。
- **verify-only**（`--verify-version ws_draft_<id>`，无需 `--name`）：只读回核对，写 `verify.json`，不动平台。
- 已知坑（2026-11-24）：`lx save-draft` 曾静默丢弃 spec 级 compress 字段（冒烟 ws_draft_47913/47916）；依赖脚本内的读回校验兜底，若 verified=false 先查这里。
- **模型保持草稿源配置（GLM-5.1，202752 窗口）**：sync 默认不动 models.id；想换模型时显式传 `--model`（注意 Kimi-K3-256K 已验证可过 dry-run，但当前服务器通路未授权该模型）。

### 3.2 generate.py —— 真实 SSE rollout

```
--api-key-file    # 默认 local/api-key
--agent-code      # 默认 agentbase_verify_161486_antomnievo_context_v1
--user-id         # 默认 antomnievo_optimizer（SSE 发起会话的 userId）
--version         # 精确草稿 ws_draft_<id>（必填）
--artifact-dir    # policy.json 目录（或单文件 bundle；bundle 会物化到 workspace/artifact/）
--cases           # 默认 local/longbench-demo/cases.d（目录或单文件，惰性加载）
--case-id <id>    # 可重复 → batch 模式，每 case 一个 <workspace>/<case_id>/ 子工作区
--all             # 跑 --cases 里全部 case（--case-id 优先）
--resume          # batch 模式：复用 workspace 根，跳过已完成的子工作区
--event-log       # 默认 logs/agentbase/event-digest.log
--server-url      # 默认 http://127.0.0.1:18959
--workspace       # 缺省 local/manual-demo/generate-<ts>
--budget-requests # 默认每 turn 一个请求
--window-seconds  # 默认 max(480, 60×请求数)
--request-timeout # 默认 600s SSE 超时
--concurrency     # batch 并发 worker 数，默认 1
```

同一 case 传入多个 `--case-id` 即 batch 模式；输出 `workspace/batch.json` 索引 + 每 case `rollout.json`。策略不匹配或任一 case 失败 → exit 2（策略不匹配在花费请求预算前就退出）。

**rollout.json 关键字段**（装配 SystemResult 依据）：

| 字段 | 用途 |
|---|---|
| `case_id`, `session_id` | 对齐与 trace_id |
| `content` | 最终回答文本 → `RolloutResult.content` |
| `input_tokens/output_tokens/cache_read_input_tokens` | 顶层可能为 null（SSE usage 不全时） |
| `input_tokens/output_tokens/cache_read_input_tokens` | SSE usage 统计（fresh rollout 即非 null）→ UsageStats |
| `evidence/<hash>/trajectory.json` | **agent 完整 wire 轨迹**：每个 `agenthub_request` span 含完整请求体（chatInput）与流式响应帧 → SystemResult.trajectory（proposer 可见每次模型调用的输入/输出） |
| `evidence/<hash>/costs.json` | 按 trace 的调用统计；`purpose_calls.compact` 有值时 → `system.compact_calls` 指标 |
| 服务器 `event-digest.log` | `MessagesCompactResultEvent`（按 session 过滤）→ `context_compaction` span：token/消息 前后对比 |
| 服务器 `agentbase-diagnostic.log` | `event=should_compact_decision`（含被拒记录）→ `compaction_decision` span：decision/reason/threshold/token 数 |
| generate 子进程退出码 | 非 0 时 → `generate_failure` span（exit + stderr 尾部），基建失败与答错可区分 |
| ws_draft_<id> | 写进 `rollout_summary` span 的 `draft_version`——candidate↔平台草稿映射随 run record 持久化 |
| `elapsed_seconds` | → `system.latency` 指标 |
| `policy` | `{declared: [...], compress_threshold, instruction_sha256, instruction_source}` |

### 3.3 evaluate.py —— 离线打分

```
--rollout        # 单个 rollout.json 或其父目录（batch 评分所有 */rollout.json）
--cases          # 与 rollout 相同的 case JSON/目录
--output         # 单模式输出路径，缺省 rollout.json 旁 evaluation.json
--workers        # batch 并行数，默认 4（纯文件读）
```

**评分公式**：

- `accuracy`：MCQ 取输出中最后一个独立 A–D 字母对 golden；非 MCQ 走 fact-gate（required_facts 全在、forbidden 无、无执行错误）。——accuracy 由 evaluate.py 判定。
- 成本按**实际计费价折算成钱**：`cost ¥ = (input×10 + cache_hit×1 + output×50) / 1M`（元/每百万 tokens：输入 10、缓存命中 1、输出 50），再除以基准锚点 `cost_budget = token_budget × 10 / 1M` 得到 `cost_ratio`。输出比输入贵 5 倍、缓存命中便宜 10 倍，分数反映真实账单。`cost_penalty(r)`：连续分段线性 ∈[0,1]——
  - r ≤ 1（低于预算）：`penalty = cost_weight × r`，每省一个 token 线性奖励；
  - r = 1（刚好花满预算）：`penalty = cost_weight`；
  - 1 < r ≤ over_budget_ratio（超支）：线性升到 1.0（超支惩罚）；默认 3.0，即超 3× 预算答对也是 0 分。
  - r > over_budget_ratio：饱和于 1.0，不再加重。
- `weighted_score = 0`（答错时）；否则 `max(0, 1 - penalty)` ∈ [0,1]，永不为负。
  示意（cost_weight=0.5, over_budget_ratio=3.0）：花费为锚点一半→0.75；持平→0.50；2×→0.25；≥3×→0.00（元口径同比例）。
- reason 落档完整成本构成：`cost ¥X.XX = in N x¥10 + cache_hit N x¥1 + out N x¥50 (per 1M), xR of budget, penalty=P`，超 3× 追加 `overspend limit hit (>=x3 budget) -> score 0`。
- **脚本只判定 accuracy；cost/weighted 分全部在 `ContextOptEvaluator._read_evaluation` 里用本框架常量计算**：调整参数无需重跑 rollout 或脚本，重新读取即重新评分。
- `eval.cost_ratio`（相对同 case 基线的比值）仅作为 **MAP-Elites 档位指标**产出（任务复杂度归一），不进分数。
- 汇总：batch 模式另写 `batch-evaluation.json`（accuracy_mean、per-kind、token 汇总等）。

**evaluation.json 关键字段**：`case_kind`（mcq/fact_gate）、`accuracy`、`input/output/cache_read/total_tokens`、`reason`（如 `mcq_letter_match: pred=D golden=D`）、`mcq{golden,pred}`、`longbench{length,domain,...}`、`compaction_repaired`、`policy`。cost_score/weighted_score 由框架侧读取时计算，不在 evaluation.json 中。

## 4. 数据集与切分

- case 文件：`~/work/agentbase/local/longbench-demo/cases.d/<case_id>.json`，字段 `id, history, query, golden_answer, required_facts, forbidden_facts`（proxy 校验：seed/history 互斥、必须有评测准则）。**`history` 不载入 DataInst**——case 体量大，历史轮留在文件里，由 generate.py/evaluate.py 通过 `--cases` 按需读取。
- 切分：`~/work/agentbase/local/docs/longbench-splits-sorted/{train,val,test}.json`，是**含指标的记录数组**：`case_id, elapsed_seconds, context_tokens, compact_calls, input_tokens, accuracy`（60/20/20，按 domain×difficulty 分层）。loader 只把 `id/query/golden_answer/required_facts/forbidden_facts` 装进 DataInst；**`history` 与 split 指标不载入**，避免大体量 case 内文进入实验框架（外部脚本通过 `--cases` 按需读取）。
- 参考全量结果：`~/work/agentbase/local/outputs/lb307-full-20261201`（调试时拿真实 rollout/evaluation 文件对照字段）。
- 实验用 train 训练、val 做验证（`load_ctxopt_split`），test 留作最终评测。

## 5. 配置（config/config.yaml，gitignored）

`api_keys`、`base_url` 之外，`ctxopt:` 段只剩流量控制。**平台身份（api key 文件、agent code、userId、event 日志、cases 数据集、草稿 DSL 源）全部走外部脚本自身的 CLI 默认值**（见 §3.1/§3.2），框架侧不再配置：

```yaml
ctxopt:
  generate_concurrency: 1
  train_limit: 8       # 控制 rollout 成本：取前 N 个 train case
  val_limit: 4
  batch_size: 2
```

## 6. 排障速查

| 症状 | 排查 |
|---|---|
| sync exit 2, `mismatches.compressInstruction` | 草稿里 instruction sha 与 policy.json 不一致：确认 sync 用的是同一 `--artifact-dir`；检查 lx save-draft 丢字段 bug 是否复现（见 §3.1） |
| sync `draft_id_missing` | lx 输出没解析出 `ws_draft_<id>`：直接看 `sync/<candidate>/lx-*.json` 归档 |
| generate exit 2 策略不匹配 | candidate 的 policy.json 含被冻结的键/未声明 threshold；对照 §1 只保留两个键 |
| evidence 缺失（轨迹只有 rollout_summary） | generate 的 wire evidence 未产出（event log 不可达/被禁）；先查 server log 可达性 |
| evaluation.json 缺失 | generate 该 case 失败；看 `generate/<case_id>/` 与 batch.json 的 `errors` |
| subprocess 找不到脚本 | 确认 `agentbase_root` 与 `agentbase-python`（agentbase .venv）配置正确 |
| server 连不上 | 本地 AgentBase SSE server 未启动（默认 127.0.0.1:18959） |

## 7. MAP-Elites 变体

入口：`antomnievo/example/ctxopt/ctxopt_map_elites.py`（`python -m antomnievo.example.ctxopt.ctxopt_map_elites`）。

与 Pareto 入口（`ctxopt.py`）共用全部组件，唯一差别是 EA 换成 `MapElitesEvolutionAlgorithm`，按**成本公式的产出**归档：

| 角色 | 指标 | 说明 |
|---|---|---|
| 档位（唯一维度） | `eval.cost_yuan`（log 3 档） | 价格公式的直接产出——`(input×¥10 + cache_hit×¥1 + output×¥50) / 1M` 的实际花费金额。格子即"这次 rollout 花了多少钱"的档位；计费价差内嵌（同 token 量下 cache 命中重的进便宜档） |
| fitness | `weighted_score` | `accuracy × cost_penalty(cost_yuan)`，格内排名、全局最优、score gate |

便宜档的策略即使分数暂时不如贵档，也占格存活——这正是 archive 保住 accuracy–cost 折衷面多样性的机制。档位与打分的分工：**格子按花费金额（价格公式），分数按金额过分段曲线（惩罚公式）**。

## 8. 组件清单

| 组件 | 路径 |
|---|---|
| DataInst / loader | `antomnievo/dataset/ctxopt/longbench_data_inst.py`、`ctxopt_dataset_loader.py`（含 `load_baseline_tokens`） |
| tunable schema | `antomnievo/model/tunable_artifact_defs/ctxopt_tunable_artifact_def.py` |
| 初始产物 | `tasks/ctxopt-base/policy.json` |
| System | `antomnievo/system/ctxopt/ctxopt_system.py`（sync → generate → 读回装配） |
| Evaluator | `antomnievo/evaluator/ctxopt/ctxopt_evaluator.py`（evaluate.py → 读回评分） |
| Optimizer | `antomnievo/optimizer/ctxopt/ctxopt_optimizer.py`（tmp 目录生命周期） |
| 入口 | `antomnievo/example/ctxopt/ctxopt.py`（Pareto）、`ctxopt_map_elites.py`（MAP-Elites 归一化性价比） |
