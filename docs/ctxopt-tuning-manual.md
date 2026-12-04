# ctxopt 调试手册 —— 低代码 Agent 上下文策略优化实验

对应实验入口：`antomnievo/example/ctxopt/ctxopt.py`（`python -m antomnievo.example.ctxopt.ctxopt`）。

外部运行时脚本位于 `~/work/agentbase/evaluation/antomnievo_context/examples/`，通过 subprocess 调用。`evaluate.py` 已为 ctxopt 精简（只判定 accuracy，不再计算成本/加权分，见 §3.3）；`generate.py` 新增 `--metadata-endpoint`；`metadata_stub.py` / `snapshot_config.py` 为注入链新增（见 §3.1）。云端 sync 已退役。

## 1. 可调参数（tunable artifacts）

初始产物：`tasks/ctxopt-base/policy.json`（与 agentbase 侧 `examples/baseline/policy.json` 逐字节一致）。格式 `agentbase-context-policy-v1`，**恰好五个可调键**：

| # | 参数 | 基线值 | 用途 |
|---|---|---|---|
| 1 | `strategy` | `"compact"` | 压缩策略类型：`compact`（模型生成摘要替换旧轮，要跑一次摘要模型调用）⇄ `slide_window`（滑窗只保最新消息原文，零模型调用、最便宜但钝）。二者切换是最顶层的设计选择 |
| 2 | `compress_threshold` | `0.4` | 触发阈值，(0,1]。越小越早压（省 token、丢事实风险高）；必须始终显式声明 |
| 3 | `keep_max_turn` | `1` | 压缩执行时保留最近 N 轮**原文**不进摘要 |
| 4 | `enable_history_turns` | `true` | init 阶段历史整轮裁剪：`false`=全保留；`true`=按冻结配置裁；非负 int=保最近 N 轮 |
| 5 | `compress_instruction` | `"压缩"` | 摘要模型收到的自然语言保留指令（仅 compact 策略生效）。按 sha256 与草稿读回值比对 |

**已下沉为冻结面**：`max_history`（历史轮上限，快照 `maxHistory=20`）——本数据集 case 历史最多 8 轮，20 上限永远不触发，调它无行为差异且轨迹无专门事件可观测，退出可调面、留在快照冻结配置里。

**五键是一个系统**：strategy 选机制、threshold 定时机、keep/init 两键决定机制能看见什么、instruction 塑造产出。候选可能只改子集——proposer 需把它们当作组合调整来判断。

调参提示：激进的 threshold 需要 keep_max_turn/instruction 保住 fact-gate / MCQ 证据。schema 见 `antomnievo/model/tunable_artifact_defs/ctxopt_tunable_artifact_def.py`。

## 2. 一次 rollout+evaluate 周期的数据流

```
candidate policy.json
  │ ContextOptSystem 按 candidate_id 派生合成版本 ws_draft_<哈希>
  │   并把 {artifact_dir} 原子写进 local/stub-candidates/<版本>.json
  │ metadata_stub.py（常驻一个进程）按 ?version= 路由：快照 + 该候选五键外科 patch
  │   + runtime.version 对齐请求版本，内存态 serve ant_get_meta，端口 18958
  ▼ 本地 server（platform.metadata_api.endpoint → 127.0.0.1:18958）按请求自带的 ?version= 取各候选元数据构建压缩策略
generate.py --metadata-endpoint http://127.0.0.1:18958 --version ws_draft_<哈希> --case-id … --workspace <tmp>/generate
  ▼ <tmp>/generate/<case_id>/rollout.json
evaluate.py --rollout <tmp>/generate
  ▼ <tmp>/generate/<case_id>/evaluation.json
SystemResult / EvaluationResult（读回内存后 tmp 目录自动清理）
```

tmp 目录由 `ContextOptOptimizer._run_and_evaluate` 创建，布局：`generate/`（generate.py **批模式**根工作区，`batch.json` + `<case_id>/` 每 case 子工作区）。框架对每个候选批次**只起一个** generate 子进程（`--concurrency N` 内部 asyncio 并发跑 case，元数据/registry 只拉取校验一次——避免 N 个进程冷启动齐发撞 stub/server 的 accept backlog）；批内失败 case 在批末**串行**补跑一次（无启动竞态）。**多个候选的批次之间完全并行**：每个候选带自己的合成版本打到同一个常驻 stub，stub 按 `?version=` 各回各的配置，不存在候选间的 rollout 锁。stub 进程是常驻共享的（`ContextOptSystem._ensure_metadata_stub`），不再随批次起停；上一个 run 残留的 stub 被 `/health` 探测复用（stub 无候选状态，manifest 目录是唯一事实源）。

**不再 sync 到云端**：候选策略不产生任何平台草稿 `ws_draft_<新id>`，`lx agent save-draft` 完全退出链路。快照 `local/config-snapshots/snap-glm51-0.4.json`（一次性取证自平台，`agent_version ws_draft_51108`）是冻结基座；每个候选在这之上 patch（含生成自己身份的合成版本 —— `ws_draft_<sha256(candidate_id)数字>`，见 `derive_metadata_version`）。附带收益：`keep_max_turn` 平台 DSL 没有可写字段，以前不可调；注入链 patch 的是 server 实际读取的 extInfo/contextStrategy 层，五键全部真实生效。**版本即配置标识**：`ws_draft_51108` 只是基座备案号，rollout 记录里的 `draft_version` 是候选合成版本，可反查唯一候选与其 policy.json；generate.py 的读回校验（`runtime.version == draft_<同数字>`）按版本一一通过，并行候选之间的配置不可能互串。

## 3. 外部脚本 CLI 全参

### 3.1 本地元数据注入链 —— snapshot + metadata_stub.py

**sync_compress_config.py 已退役**（不再写平台草稿）。替代链路：

1. **快照** `snapshot_config.py` 一次性取证平台配置 → `local/config-snapshots/snap-glm51-0.4.json`（`agent_code`、`agent_version ws_draft_51108`、`runtime` 全量 extInfo）。快照是冻结基座，正常迭代不需要重拍。
2. **stub**（常驻**一个**进程服务所有候选，多版本路由；由 `ContextOptSystem._ensure_metadata_stub` 惰性启动或复用）：

   ```
   PYTHONPATH=evaluation/antomnievo_context .venv/bin/python \
     evaluation/antomnievo_context/examples/metadata_stub.py \
     --snapshot local/config-snapshots/snap-glm51-0.4.json \
     --candidates-dir local/stub-candidates --port 18958
   ```

   请求到来的 `?version=<ws_draft_N>` 对应 `local/stub-candidates/<N 同名>.json`（内容 `{"artifact_dir": ...}`，优化器原子写入）→ 惰性加载候选 policy.json → **五个**可调键 + `runtime.version` 在内存里做外科 patch（只改命中的字节，基线产物下与真实平台响应逐字节一致；每次应答前自检防漂移）→ serve `POST /api/v1/meta/agent/ant_get_meta`。未注册版本 → 404 `VERSION_NOT_REGISTERED`。patch 落点：
   - `compress_threshold` → `extInfo.compressThreshold`（字符串风格）
   - `enable_history_turns` → `extInfo.enableHistoryTurns`（字符串风格）
   - `compress_instruction`/`keep_max_turn`/`strategy` → `extInfo.contextStrategy` 字符串内（`compressInstruction`/`keepMaxTurn`/`type`）
   - `runtime.version` → `draft_<请求版本的数字>`（读回校验按版本配对通过）
   - `max_history` 无 patch（键不存在即不触碰，快照 `maxHistory=20` 为冻结面）
3. **消费方**：本地 server 的 `platform.metadata_api.endpoint` 指向 `http://127.0.0.1:18958`（`local/server-stub-sse.yaml`/`server-daily-sse.yaml` 已改好），server 每个请求按自身携带的 `?version=` 从 stub 取对应候选的元数据——不同候选的会话可并发、互不串配置；generate.py 再用 `--metadata-endpoint` 显式指向 stub，读回候选 policy 五键做匹配校验。

### 3.2 generate.py —— 真实 SSE rollout

```
--api-key-file    # 默认 local/api-key
--agent-code      # 默认 agentbase_verify_161486_antomnievo_context_v1
--user-id         # 默认 antomnievo_optimizer（SSE 发起会话的 userId）
--version         # 本候选的合成版本 ws_draft_<sha256(candidate_id) 数字>（ContextOptSystem 派生；读回校验要求 serve 回的 runtime.version 与之配对）
--metadata-endpoint # http://127.0.0.1:18958（本地 stub；缺省回退平台 URL）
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
| 服务器 `event-digest.log`（+轮转 `.1~.20`，过期卷 gzip 归档不改名不需要读） | `MessagesCompactResultEvent`（按 session 过滤）→ `context_compaction` span：token/消息 前后对比 |
| 服务器 `agentbase-diagnostic.log` | `event=should_compact_decision`（含被拒记录）→ `compaction_decision` span：decision/reason/threshold/token 数 |
| generate 子进程退出码 | 非 0 时 → `generate_failure` span（exit + stderr 尾部），基建失败与答错可区分 |
| ws_draft_<候选合成版本> | 写进 `rollout_summary` span 的 `draft_version`（每候选唯一、可反查其 policy.json；基座快照版本 `ws_draft_51108` 仅备案于 stub 启动日志） |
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

`api_keys`、`base_url` 之外，`ctxopt:` 段只剩流量控制。**平台身份（api key 文件、agent code、userId、event 日志、cases 数据集、快照）全部走外部脚本自身的 CLI 默认值**（见 §3.1/§3.2），框架侧不再配置：

```yaml
ctxopt:
  compact_smoke: true  # 只取 split 里 compact_calls>0 的 case。split 按体量升序排，
                       # 头部 case 远低于压缩阈值（0.4×202752≈81k tokens）根本不触发
                       # 压缩——冒烟必须开着，否则验的是一条不压缩的空链路
  generate_concurrency: 1
  train_limit: 8       # 控制 rollout 成本：取前 N 个 train case
  val_limit: 4
  batch_size: 2
```

## 6. 并行运行的日志容量注意

- digest/diagnostic 为 100MB×保留 20 代滚动（本机已由 5 调至 20，约 4GB 峰值占用；过期轮转卷已 gzip 归档）。
- 压缩事件在 case 结束即被读取，正常并行（优化器间限 2 个以内）安全；**多实验全并行 + 特重 case（40min+）** 时仍建议关注磁盘（`df -h`）与 `.2x` 代是否将被滚出。
- 释放空间可再 gzip 当下 `.N` 卷（框架读取器只匹配数字后缀，`.gz` 自动跳过）。

## 6.1 排障速查

| 症状 | 排查 |
|---|---|
| stub 起不来 / generate 连不上 18958 | metadata_stub.py 首行 stdout 是 JSON `listening…`；端口 18958 被别的进程占用（如另一个实验的 stub）会在启动时退出——`curl http://127.0.0.1:18958/health` 看占用者（snapshot_id/candidates_dir 是否与本次实验一致；一致同样可复用） |
| generate exit 2 策略不匹配 | ① `VERSION_NOT_REGISTERED`（404）：候选 manifest 未写进 `local/stub-candidates/`——检查 `ContextOptSystem.stub_candidates_dir` 与 stub 启动参数是否同一目录；② 真·不匹配：该候选 policy.json 与读回五键对照，此时**不会有候选间串配置**（版本路由隔离，同版本只会映射到同一候选） |
| evidence 缺失（轨迹只有 rollout_summary） | generate 的 wire evidence 未产出（event log 不可达/被禁）；先查 server log 可达性 |
| evaluation.json 缺失 | generate 该 case 失败；看 `generate/<case_id>/` 与 batch.json 的 `errors` |
| subprocess 找不到脚本 | 确认 `agentbase_root` 与 `agentbase-python`（agentbase .venv）配置正确 |
| server 连不上 | 本地 AgentBase SSE server 未启动（默认 127.0.0.1:18959） |

## 7. MAP-Elites 变体

入口：`antomnievo/example/ctxopt/ctxopt_map_elites.py`（`python -m antomnievo.example.ctxopt.ctxopt_map_elites`）。

与 Pareto 入口（`ctxopt.py`）共用全部组件，唯一差别是 EA 换成 `MapElitesEvolutionAlgorithm`，按**成本公式的产出**归档：

| 角色 | 指标 | 说明 |
|---|---|---|
| 档位（唯一维度） | `eval.cost_yuan`（3 档） | 价格公式的直接产出——`(input×¥10 + cache_hit×¥1 + output×¥50) / 1M` 的实际花费金额。格子即"这次 rollout 花了多少钱"的档位；计费价差内嵌（同 token 量下 cache 命中重的进便宜档）。三档为**线性等宽价格带**（单 rollout 花费集中 O(¥1~3) 窄区间，log 无增益） |
| fitness | `weighted_score` | `accuracy × cost_penalty(cost_yuan)`，格内排名、全局最优、score gate |

便宜档的策略即使分数暂时不如贵档，也占格存活——这正是 archive 保住 accuracy–cost 折衷面多样性的机制。档位与打分的分工：**格子按花费金额（价格公式），分数按金额过分段曲线（惩罚公式）**。正确率不进网格坐标（已由 fitness 承担），但以 `grid=False` 维度固定参与 Pareto 精英支配比较（`higher_is_better=True`）——同花费下更准者淘汰更差者，格子仍只按花费分档。

## 8. 组件清单

| 组件 | 路径 |
|---|---|
| DataInst / loader | `antomnievo/dataset/ctxopt/longbench_data_inst.py`、`ctxopt_dataset_loader.py` |
| tunable schema | `antomnievo/model/tunable_artifact_defs/ctxopt_tunable_artifact_def.py` |
| 初始产物 | `tasks/ctxopt-base/policy.json` |
| System | `antomnievo/system/ctxopt/ctxopt_system.py`（stub 起停 → generate → 读回装配） |
| Evaluator | `antomnievo/evaluator/ctxopt/ctxopt_evaluator.py`（evaluate.py → 读回评分） |
| Optimizer | `antomnievo/optimizer/ctxopt/ctxopt_optimizer.py`（tmp 目录生命周期） |
| 入口 | `antomnievo/example/ctxopt/ctxopt.py`（Pareto）、`ctxopt_map_elites.py`（MAP-Elites 归一化性价比） |
