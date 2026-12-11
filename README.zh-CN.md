# AntOmniEvo

**An auto-evolution framework: optimize anything — your 7×24 algorithm engineers.**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Papers](https://img.shields.io/badge/Papers-1-b31b1b.svg)](#papers)

> [English](./README.md) · **中文**

---

**AntOmniEvo 是一个 auto-evolution(自动进化)框架,分工明确:你定义系统的 tunable artifacts 和「什么是好」—— framework 控制循环,AI 干活 —— 最终把优化后的可调产物交付给你。**

你系统中的可调部分被抽象为一份**可调产物(tunable artifacts)** —— 一个真实文件目录:agent 的 `SKILL.md` + 参考资料 + 脚本、workflow 的 `pipeline.json` + 节点脚本、单文件算法 + 它的描述。凡是能这么表示、又能被重复评估的系统,AntOmniEvo 都能优化 —— 优化变成了普通的文件编辑。被优化的系统不需要包含 LLM;但做优化的必须是一个 coding agent。

## 🚀 是什么

AntOmniEvo 是一个面向 AI agent 系统的 auto-evolution(自动进化)框架。它把系统的**可调产物**(skill、prompt、workflow 配置、pipeline 代码)当作基因组,跑一个并发进化循环:由 coding-agent `Proposer` 读失败轨迹、改写这些可调产物 —— 像人改代码一样。

只要系统能表达成一目录可调文件、且评估可重复且成本可控,就能用:

- **AI Agent** —— skill / harness / memory / extension 目录(NL2SQL skill、coding agent 的 skill+harness、agentic-API skill、system prompt + 策略文档)。
- **Workflow / 流水线** —— 配置 + 节点代码(retrieval DAG 的 `pipeline.json` + `nodes/*.py`)。
- **单文件算法** —— 一个 `.py` / `.ts` + 它的描述。

## 🧩 怎么运作

**分工:你定义,framework 控制,AI 干活。**

**你定义** —— 五样东西,一次给出:

| 你提供 | 作用 |
| --- | --- |
| `System` | 如何**运行**你的系统(单条评估样本) |
| `Evaluator` | 如何给输出**打分**(0–1)—— 它的打分标准**就是**优化目标 |
| **数据** | 定义「好」的训练 / 验证样本 |
| `TunableArtifactSchema` | 把系统的 tunable artifacts 映射成一个文件目录:文件树 + 每个文件的用途 |
| **初始可调产物** | 起点 |

**framework 控制** —— 它驱动 evolution loop,以及循环内所有的控制和工程工作:调度、预算、选择 / 淘汰、持久化 —— 都是你不用写的确定性机制,让种群中最强的候选存活;所有候选、运行、分析、changelog 全部落盘到 `CandidateStore`,可中断续跑。

**AI 干活** —— 真正动手改的是 coding agent 扮演的 `Proposer`:读失败轨迹、定位该改哪个文件、把一次结构化的变更落成一个新候选的可调产物 —— 像人改代码一样。

**它交付** —— 最优候选的**可调产物**:一个真实文件目录,可以 diff、review、直接部署;附带变更 lineage,每一处改动都能归因到促成它的失败证据。

## ✨ 快速开始

见 [安装与快速开始](./docs/quickstart.zh-CN.md):安装、最小入口脚本、跑通第一次 `optimize()`。

## 🤖 Skills

[`skills/`](./skills) 沉淀了按场景划分的 [Agent Skill](https://agentskills.io):把它交给你的 coding agent,agent 会主动驱动整个实验 —— 先问你几个只有你知道的事实(repo、数据集、指标),然后自己选组件、写入口脚本、启动运行,并照着内置的踩坑记录排查失败。目前内置 `eddy-antomnievo-experiment`(面向 eddy high-code agent runtime);可以照它做模板,把自己场景趟出来的经验沉淀成新的 skill。

## 📚 文档

| 主题 | 中文 | English |
| --- | --- | --- |
| 如何正确看待和使用 AntOmniEvo | [docs/how-to-view-and-use-antomnievo.zh-CN.md](./docs/how-to-view-and-use-antomnievo.zh-CN.md) | [docs/how-to-view-and-use-antomnievo.md](./docs/how-to-view-and-use-antomnievo.md) |
| 安装与快速开始 | [docs/quickstart.zh-CN.md](./docs/quickstart.zh-CN.md) | [docs/quickstart.md](./docs/quickstart.md) |
| 系统特点 | [docs/features.zh-CN.md](./docs/features.zh-CN.md) | [docs/features.md](./docs/features.md) |
| 可扩展性 | [docs/extensibility.zh-CN.md](./docs/extensibility.zh-CN.md) | [docs/extensibility.md](./docs/extensibility.md) |
| 适合什么场景 | [docs/when-to-use.zh-CN.md](./docs/when-to-use.zh-CN.md) | [docs/when-to-use.md](./docs/when-to-use.md) |
| 系统设计 | [docs/system-design.zh-CN.md](./docs/system-design.zh-CN.md) | [docs/system-design.md](./docs/system-design.md) |
| workspace 产物与归因 | [docs/workspace-artifacts.zh-CN.md](./docs/workspace-artifacts.zh-CN.md) | [docs/workspace-artifacts.md](./docs/workspace-artifacts.md) |
| 断点续跑与崩溃恢复 | [docs/checkpoint-resume.zh-CN.md](./docs/checkpoint-resume.zh-CN.md) | [docs/checkpoint-resume.md](./docs/checkpoint-resume.md) |
| 可视化器 | [docs/visualizer.zh-CN.md](./docs/visualizer.zh-CN.md) | [docs/visualizer.md](./docs/visualizer.md) |

## 🧪 论文资源

论文的实验脚本、进化前后的 artifacts、数据集等已开源至 [ant-research/AntOmniEvoDatasetsAndScripts](https://github.com/ant-research/AntOmniEvoDatasetsAndScripts)。

<a id="papers"></a>

## 📄 Papers

如果这项工作对你有帮助，欢迎引用对应论文：

- **[Mara Chain: Rethinking Failure as a Stepping Stone for AI System Auto-Evolution](https://arxiv.org/abs/2609.35855)**

  ```bibtex
  @misc{lyu2026marachain,
        title={Mara Chain: Rethinking Failure as a Stepping Stone for AI System Auto-Evolution},
        author={Yubin Lyu and Fu Li and Jiawei Fei and Yang Zhao and Weixing Mei and Yinan Wu},
        year={2026},
        eprint={2609.35855},
        archivePrefix={arXiv},
        primaryClass={cs.LG},
        url={https://arxiv.org/abs/2609.35855},
  }
  ```

## 许可

基于 [Apache License 2.0](./LICENSE) 开源。法律免责声明见 [`LEGAL.md`](./LEGAL.md)。
