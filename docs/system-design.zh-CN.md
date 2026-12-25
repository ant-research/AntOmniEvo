# 系统设计

> [English](./system-design.md) · **中文**

## 1. 一句话心智模型

```
(trajectory, output) = System(B, x)                          # 你的系统用可调产物 B 在数据 x 上跑
(score, reason)      = Evaluator(output)                     # 打分
B'                   = Proposer(B, runs, scores)             # coding agent 读失败运行 + 分数,改写可调产物
B_{next}             = EvolutionAlgorithm.choose(B, B', …)   # 留下赢的,淘汰输的
```

一次「迭代(slot)」= 选一个 parent → 在其可调产物基础上变异出 child → 在一批训练数据上 rollout parent 与 child → 比较分数 → 若 child 达标则验证集评估并接受。典型「1+1 进化 + Pareto 前沿维护」结构。

```mermaid
flowchart TD
    Start([初始可调产物]) --> Root["create_root(initial_artifacts_dir) → 根候选 baseline (val)"]
    Root --> Loop{Budget 未耗尽 且 候选池非空?}
    Loop -- yes --> Select["EA.select(1) → cid (state: pending → evolving)"]
    Select --> B1
    Pareto --> EndLoop{slot 结束}
    EndLoop --> Loop

    subgraph Evolve["_evolve_one(cid) 单 slot"]
        direction TB
        B1["Rollout Parent (batch) → old_scores"] --> B2["Proposer.propose → 改 child 可调产物"]
        B2 --> B3["Rollout Child (batch) → new_scores"]
        B3 --> Chk{"improvement 达阈值<br/>或全满分?"}
        Chk -- yes --> Acc["接受 child"]
        Chk -- "否 + 开 Mara 链" --> Reflect["reflect v1..v_k → 取最佳超原 parent 者<br/>其余 retire"]
        Chk -- "否 + 关 Mara 链" --> Rej["retire child"]
        Acc --> Val["Validate 接受的 child (val) → 写 summary → child:=pending"]
        Reflect --> Val
        Val --> Pareto["Parent 推进游标 + 翻 pending<br/>→ EA.eliminate() (micro-pareto: Pareto + top-N)"]
        Rej --> Pareto
    end

    Loop -- no --> Best(["get_best_candidate() → 最佳可调产物 + changelog"])
```

## 2. 顶层目录结构

```
antomnievo/
├── interface/           # 抽象契约: System / Evaluator / Proposer / EvolutionAlgorithm / CandidateStore / DataInst
├── optimizer/           # 主循环 Optimizer + 各场景子类
├── proposer/            # Proposer 实现: base + claude_code + pi_coding_agent + 模板/脚本/utils
├── system/              # 被优化系统的参照实现: langgraph / text2sql / appworld / terminalbench
├── evaluator/           # Evaluator 参照实现
├── dataset/             # DataInst 子类与 loader 参照
├── store/               # LocalCandidateStore: 文件系统实现的 candidate 存储
├── evolution_algorithm/ # 进化算法: ParetoFrontierEvolutionAlgorithm、MapElitesEvolutionAlgorithm
├── model/               # pydantic 模型: CandidateMeta / RunAnalysis / ChangeLogEntry / Budget / tunable_artifact_schema …
└── common/              # config / theta_llm / utils / tool(rag)
visualizer/              # 独立的 React + Flask 可视化前端(单独的子包 `ant-omnievo-visualizer`)
tasks/                   # 初始可调产物目录
```

## 3. 一个 slot 内发生了什么

1. **派生 batch**(`_derive_batch`):按 parent 自己的 `(epoch, dataset_index)` 游标取 `batch_size` 条;游标到底做 tail-aligned 对齐并 `epoch+1, index=0`。游标推进是 snapshot 语义:失败也推进。
2. **Rollout parent**(基线)、**Rollout child**(变异后),二者在同一 batch 上跑(`challenge` 可比)。
3. **Challenge**(`_step_challenge_parent`):improvement = sum(new_scores) − sum(old_scores)。达 `min_improvement_per_batch` 或全满分 → 接受;未达标且关 Mara 链(`max_reflection_iterations ≤ 0`)→ `retire`;未达标且开 Mara 链 → 进 Mara 链。
4. **Mara 链**(`_step_reflect`):`root → v0 → v1 → … → v_k`,每层 `proposer.reflect` 出新候选、同 batch rollout,达标或满分早停;取链中 batch-sum 最大且超 original parent 者接受,其余全部 retire。
5. **Validation**(`_step_validate`):接受的 child——无论直接接受还是 Mara 链胜出——在 val 集再评一次,写 `summary.json`,翻 `pending`。
6. **Parent 推进游标 + 翻回 pending**,重新进池竞争;**每个 slot 后调 `eliminate`**,种群一直被裁。
7. **记账**:写 `iteration_records.jsonl`,更新 `statistics`。

单 slot 内部时序(并发时多 slot 互不干扰):

```mermaid
sequenceDiagram
    autonumber
    participant S as Scheduler
    participant EA as EA
    participant Slot as Optimizer
    participant P as Proposer
    participant Sys as System
    participant Eval as Evaluator

    S->>EA: select one candidate
    EA-->>S: return cid evolving
    S->>Slot: evolve_one cid

    Slot->>Sys: run_batch parent batch
    Sys-->>Slot: SystemResult
    Slot->>Eval: evaluate_batch
    Eval-->>Slot: old_scores then save run

    Slot->>P: propose parent new_id
    Note over P: phase1 analyze agents in parallel<br/>phase2 mutate agent 改可调产物再 append changelog
    P-->>Slot: success

    Slot->>Sys: run_batch child batch
    Sys-->>Slot: SystemResult
    Slot->>Eval: evaluate_batch
    Eval-->>Slot: new_scores

    alt clears threshold
        Slot->>Sys: run_batch child val
        Slot->>Eval: evaluate_batch
        Eval-->>Slot: val_scores
        Note over Slot: write summary.json then child to pending
    else mara chain on
        loop for each v_k up to max
            Slot->>P: mara chain v_k
            P-->>Slot: success
            Slot->>Sys: run_batch v_k batch
        end
        opt chain winner accepted
            Slot->>Sys: run_batch winner val
            Slot->>Eval: evaluate_batch
            Eval-->>Slot: val_scores
            Note over Slot: write summary.json then winner to pending
        end
    end

    Note over Slot: parent advance cursor then parent to pending
    Slot->>EA: eliminate
    Slot-->>S: iteration record done
```

> rollout 计数:`_run_and_evaluate_wrapper` 每次 `len(data_list)` 累计两个量 —— `current_rollouts` 只计 train split(parent / child / 每个 Mara 链子候选),验证 run 与根 baseline(val split)不计,受 `Budget.max_rollouts` 约束;`current_system_runs` 计全 split(含 val/baseline),受 `Budget.max_system_runs` 约束。基类入口统一计数,子类重写的是它下面的钩子 `_run_and_evaluate`,不会绕过计数。

## 4. 候选存储:磁盘布局与状态机

```
{workspace_dir}/
├── candidates/{candidate_id}/           # 12-hex id (uuid4().hex[:12])
│   ├── artifact/                             # 可被变异的可调产物树(Phase-2 agent 的 cwd)
│   └── data/
│       ├── meta.json                     # CandidateMeta
│       ├── summary.json                  # CandidateSummary (val 分数)
│       ├── changelog.jsonl               # append-only lineage,每条一个 ChangeLogEntry
│       ├── system_run/{data_id}/run_{YYYYMMDD_HHMMSS}.json    # 训练 RunRecord
│       ├── val_system_run/{data_id}/run_{timestamp}.json      # 验证 RunRecord(proposer 禁区)
│       └── proposer_run/
│           ├── analysis/
│           │   ├── trajectory/{child_id}.json  # Phase-1 合并 Trajectory
│           │   └── result/{data_id}.json       # 一个 data_id 一份 RunAnalysis
│           └── mutation/{child_id}.json        # Phase-2 Trajectory
└── logs/
    ├── statistics.json                   # OptimizationStatistics(整体覆写)
    ├── iteration_records.jsonl           # 每个 slot 一行(append-only)
    └── parameters.jsonl                  # 每次 optimizer launch 一行(append-only)
```

`CandidateMeta` 关键字段:`candidate_id` / `artifact_dir` / `data_dir` / `parent_id` / `children_ids` / `created_at` / `state` / `epoch` / `dataset_index` / `generation` / `reflection_depth`。

状态机:`pending`(可被选)↔ `evolving`(占槽中)↔ `unavailable`(刚创建/已淘汰)。changelog append-only、child 继承 parent,所以 lineage 沿继承链累积;断点续跑靠状态机 + 启动恢复(`reset_evolving_to_pending` + 按 `cleanup_unavailable` 决定是否清理 unavailable)。无强制转换守卫,转换由主循环驱动。

## 5. Proposer:两阶段流程(让 Agent 优化系统)

- **Phase 1 分析**(`_analyze`):`find_unanalyzed_runs` 按 `data_id` 分组,找出比该 `data_id` 自己的 analysis 新的 run;**每个 data_id 并发起一个 coding agent**(cwd = parent `data_dir`),读可调产物(只读)+ run 文件,产出一份 `RunAnalysis`(`trajectory_analysis` 观察 + `actions` 处方),跑 `validate-analysis` 自检。所有 per-data_id trajectory 合并落盘到 `analysis/trajectory/{new_id}.json`。
- **Phase 2 变异**(`_mutate`):起一个 coding agent(cwd = child `artifact_dir`),读多份 analysis、去重 / 消解矛盾、原地改文件,前后各对全部文件的路径、mtime、大小做一次快照(新增、修改、删除都算改动);跑完先落盘 Phase-2 trajectory 再判错(`trajectory.errors` 非空 → 失败;无文件改动 → 失败),然后**必须**跑 `append-changelog` 把 diff 追加到 `{new_data_dir}/changelog.jsonl`。
- **`RunAnalysis`**:`data_id` + `trajectory_analysis: list[str]` + `actions: list[ArtifactAction]` + `data_quality_issues: list[str]`(与上面互斥)。`ArtifactAction` = `file`(相对 artifact 根的具体路径)+ `operation`(add/delete/modify)+ `artifact_issue`(诊断)+ `change`(modify 用 BEFORE/AFTER)+ `resolves[]`(回指 `trajectory_analysis` 下标,必须非空且在范围内)。
- **反思流程**(`reflect`):Phase 1 改用 `REFLECTION_ANALYSIS_PROMPT_TEMPLATE`,把整条链上下文(chain_id_path、逐题分数表带 Δ 列、归属化 changelog、每个链节对该 data_id 已有 analysis、链节 run 文件)**预加载进 prompt**,强制五法诊断 + A–I 诊断表,偏好 REMOVE/REPLACE、要求点名责任链节、找「丢失的赢点」。Phase 2 机制完全不变,链路学习只体现在 analysis JSON 一层。
- **两个内置后端** 共用阶段编排。Pi 使用 extension；Claude 使用失败时阻止工具调用的 PreToolUse hook（Claude Code ≥2.1.295）。Claude 每次尝试都使用独立的产物和变更日志副本。分析阶段还会复制本轮指定的训练记录和该样本已有的分析结果。中断的事件流可以恢复用量，但发布修改需要唯一且成功的终态结果。分析文件须通过 CLI 校验并匹配目标 data_id。修改产物时须保留原有变更日志，追加有效记录，并确保最后一条记录的文件列表和差异与候选一致。CLI 截断差异时只能核对可见内容和文件列表。这不是操作系统沙箱，任意 shell 访问仍需文件系统/容器隔离。系统会累计各次尝试能恢复的 token 用量。如果终态 result 没有报告用量，则按 API message ID 对 assistant 消息的用量去重；终态已报告的总量优先。CLI 未报告的用量不作估算。

Claude 各次重试共用初始版本。在发布前，写入者取得候选目录下的 `.claude-publish.lock` 目录锁，并复核产物、日志、本轮训练输入与目标分析文件。锁仅协调遵守协议的写入者。进程异常终止后，如有遗留锁，须先确认没有活跃写入并核对候选状态，再手动移除空锁目录。超出 64 MiB 的 stdout 即使伴随非零退出也不会重试。超时仍报告超时。超限时仅尝试从开头和末尾各 1 MiB 的完整事件恢复用量，若缺少终态汇总，中间的用量可能遗漏。

## 6. 进化算法

### 6.1 `ParetoFrontierEvolutionAlgorithm`

- **`select(num)`**:只在 `pending` 里选;算每个候选的 `max_score_count`(在多少个维度/`data_id` 上拿到全种群最高分)作权重加权随机采样(不放回);无分数时均匀随机;空返回 = 「没活」,调度器等在飞 slot 完成再重试。直观:多维度领导者优先,保护多面手。
- **`eliminate()`**:`pending`+`evolving` 都参与比较,只 retire `pending`。Phase 1 Pareto 弱支配剪枝(A 支配 B iff A 每维 ≥ B),Phase 2 超过 `max_candidate_num` 时按 `(avg_score, generation, created_at)` 降序保留前 N。这套组合策略称为 **micro-pareto**。

### 6.2 `MapElitesEvolutionAlgorithm`(质量-多样性)

MAP-Elites 不是保留全局 Pareto 前沿,而是**每个行为 niche 保留一个 elite**,让“分数略低但成本档位不同”的策略也能活下来。

- **网格**:每个候选按 `FeatureSpec` 维度分箱。默认 `eval.accuracy × system.latency`(3 × 3),两者都是行为描述符(决定落在哪个 cell);fitness 始终是 `avg_score`——任务定义的分数,可能是多个指标的融合——决定同一 cell 内谁当 elite。描述符刻意用原始指标而不是融合 score,否则与 latency 维度共线。accuracy 用线性分箱,cost 维度用 `log1p`。自适应范围**跟随当前种群**:新极值出现时扩张,每次调用向观测 min/max ±10% margin 收缩——死去的 outlier(如 381s 的候选)不会再把边界钉死、把整个网格压塌进一个格子。需要时通过 `FeatureSpec` 增加 `system.tokens` 或任意自定义指标。
- **指标来源**:`CandidateSummary.metrics`,通用 `<source>.<name>` 注册表。`system.tokens` / `system.latency` 自动采集;System / Evaluator 可写入自定义数值指标,无需改 EA。
- **`select(num)`**:**种群即 archive**——只有 archive elite 可被选中,三种模式都在 elite 上采样(探索:cell 间均匀;利用:elite 全局均匀;照亮:偏向访问次数少的 cell)。elite 全部在 `evolving` 时返回 `[]`,slot 等待——空闲是纯 archive 语义的代价。archive 成员资格按 `pending + evolving` 一起算,避免“elite 在跑、同格平民临时冒名”。
- **`eliminate()`**:每个 cell 保留 top-`elite_per_cell`(默认 2——同一 niche 的第二名也入 archive,让 select 能从“次优但不同”的个体出发变异),外加全局 best;其余 pending 全部 retire,没有平民填充层。`pareto_filter_elites=True`(默认)时,先对 cell elite 按 `score + 配置维度` 做 Pareto 过滤,去掉“高延迟 + 低分”这类无用角落。不动 evolving。
- **`accept_candidate(ctx)`**:只用于硬约束(如 `system.latency <= N`):child 突破了 parent 原本满足的预算时,在跑 val 之前直接拒绝。它不放宽 score 门槛——质量-多样性来自 `select`/`eliminate` 的每格保 elite,而不是接受分数更低的 child。
- **reflection**:仍然只优化 score。MAP-Elites 自己不加成本守卫——mara chain 继续做“分数修复”。需要硬预算就用 `constraints`;需要自定义 niche 守卫,在自己的 EA 里覆写 `is_reflection_result_acceptable`。

**什么时候适合用 MAP-Elites**

- 你关心的不只是分数:例如希望同时保留“高分但贵”和“分数略低但 token 很省”的策略。
- 分数噪声大或很快 plateau,而不同变异之间的成本/耗时差异明显。
- 你希望搜索覆盖不同做法,而不是收敛到单一 lineage。

**什么时候不适合**

- 只关心最高分、成本无所谓:直接用 Pareto/top-N EA 更简单,每个 slot 都花在前沿上。
- 几个成本档位很快就被填满、之后不再产生新 niche:QD 只增加记账成本,没有额外收益。

**什么时候覆写两个钩子**

- `accept_candidate`:当“值不值得 validate”不等于“batch 分数是否赢过 parent”时覆写——QD 新档位、硬预算、任务特有规则。
- `is_reflection_result_acceptable`:当分数提升可能不可取(跨出目标 niche、超预算)时覆写。纯分数/Pareto 搜索不要覆写。

## 7. 预算与停止

`Budget(max_iterations, max_rollouts, max_system_runs, max_tokens, max_elapsed_seconds)`:任一上限达到不再开新 slot,在飞 slot 跑完(drain)。`is_exhausted` 按 iteration → rollouts → system_runs → tokens → elapsed 顺序短路;`current_rollouts` 在 `_run_and_evaluate_wrapper` 开头按 `len(data_list)` 累计、只计 train split(根候选 baseline 跑在 val 上,不计入 rollouts,但计入 `current_system_runs`)。

## 8. 设计要点小结

1. **可调产物是被优化对象,就是一目录文件** —— 让「优化」用成熟 coding agent 直接改文件,而非受限 DSL 搜参。
2. **不限于 Agent** —— 凡「可调文件目录 + 可重复评估」的系统皆可(workflow / 单文件算法同理)。
3. **两阶段分离 + 质量门** —— 分析结构化、变异去重消解矛盾,各自独立 prompt 与校验。
4. **changelog 是 lineage 真相源** —— append-only、child 继承 parent,在不可靠 LLM 变异里维持可追溯。
5. **val 集对 proposer 硬隔离** —— 防过拟合验证集。
6. **断点续跑** —— 状态机 + 盘上完整产物 + 启动恢复。
7. **并发 + 单线程 asyncio** —— 多候选同时进化,同步操作天然原子,无需锁。
8. **务实的 micro-pareto** —— 承认概率评分下纯 Pareto 失效,top-N 兜底 + 多维领先加权保护多面手。
9. **可接云端存储** —— `CandidateStore` ABC 抽象,实现一个「本地 + 透明同步」子类即可在本地跑的同时把产物同步到对象存储 / DB,供下游消费。
