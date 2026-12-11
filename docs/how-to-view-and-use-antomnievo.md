# How to View and Use AntOmniEvo

> **English** · [中文](./how-to-view-and-use-antomnievo.zh-CN.md)

## The Core Takeaway

**AntOmniEvo's suitability should not be judged by whether a particular exploration struck gold, but by whether the goal could be achieved through a purely human workflow. The framework changes the human cost of exploration, not the upper bound on its probability of success—it is a shovel, not an ore detector.**

---

## 1. First, a Correction: A Common Misjudgment of Applicability

A common attribution error is to blame an unsuccessful exploration on the framework being unsuitable. The right way to break down the outcome is:

```
Outcome = feasibility of the direction × quality of exploration
          (independent of the framework)   (where the framework helps)
```

- **An infeasible direction** (such as using LLMs + prompts for **large-scale** cognitive alignment in a specialized domain): if people cannot accomplish it, neither can the framework. This proves that the direction does not work, not that the shovel does not work.
- **A feasible direction with insufficient execution**: this is where the framework adds value—by carrying the execution through to a depth that people cannot sustain.

## 2. What the Framework Is: A Provider of Labor

AntOmniEvo takes over four kinds of work that would otherwise require human effort: **reading materials, reading trajectories, devising methods, and running experiments (including multi-version management)**.

The framework itself introduces no new source of insight; its ceiling for insight is the ceiling of the underlying model. Its contribution is to exhaustively explore the possibilities already present in the model (and the materials you provide), at a bandwidth beyond human reach—compressing these activities from "human effort × months" into "compute × days".

The analogy: a shovel contains no ore, but it lets you sift through an entire deposit.

## 3. Three Types of Problems: Turning Applicability into an Actionable Process

| Type | Characteristic | How to use the framework |
|---|---|---|
| **A: Known to be feasible** | A human workflow can clearly accomplish it | Use it directly. The value is saved labor and coverage of a search space too broad for people to explore fully |
| **B: Known to be infeasible** | A human workflow cannot accomplish it either | Do not use it. The framework cannot rescue an infeasible direction |
| **C: Feasibility unknown** | You only find out by trying (for example, agentic approaches to text-to-SQL, or whether a multi-model labeling system can uncover and leverage the distinct strengths of different models) | **Where the framework delivers the greatest value**: it turns "Should we spend three months of human effort trying this?" into "Let's spend a few days of compute trying it" |

Type C deserves particular emphasis: **finding ore is valuable, and so is finding no ore**—"there is no ore here" is itself useful information. The framework reduces the cost of obtaining that information from three months of human effort to a few days of compute. That trade is worthwhile either way.

## 4. A New Way of Working

```
Old: People set the direction → people execute → people validate
     (exploration bandwidth = human time)
New: People set the direction and scope → AI explores at scale → people validate
     (exploration bandwidth = compute and concurrency)
```

People move from being "executors" to being "direction setters + validators".

## 5. The Three Foundations and Limits of AI Exploration at Scale

The quality of the execution stage depends on:

1. **Model knowledge** — determines the floor from which exploration starts;
2. **Instruction following** — determines whether plans can be executed faithfully;
3. **Autonomous performance without human guidance** — determines the success rate of long-horizon exploration.

It is important to acknowledge explicitly: **AI is not universally better than people at execution**; the advantage varies by scenario. Validation must therefore remain in human hands—not as a rubber stamp, but as a genuine judgment about whether to continue, change direction, or stop based on the exploration results.

## 6. Example: Multiple Cost Tiers for Context Compression Strategies

### Scenario

Optimize context compression strategies on a specific dataset. Empirically, under the same compression instruction, a compression ratio of 0.4 yields lower accuracy and lower cost, while a ratio of 0.9 yields higher accuracy and higher cost. The goal is not to find a single "optimal point", but to produce a **menu of options across multiple cost tiers**: lower tiers save money at the cost of accuracy, higher tiers preserve accuracy at greater expense, and several intermediate tiers let business teams choose according to their budgets.

### Why This Is a Good Fit for an AI Workforce

A human approach would be to manually design a few compression instructions, select several compression ratios, evaluate each combination on the dataset, and rely on personal experience to decide how many points to try. People typically dare to try only a single-digit number of combinations because every trial costs person-days.

Three characteristics of this task align directly with the framework's strengths:

1. **A well-defined, discrete search space**: compression instructions × compression-ratio tiers × tier combinations form a table waiting to be exhaustively explored;
2. **Objective acceptance criteria**: accuracy and token cost at each tier can be measured in a single evaluation run, with no subjective human judgment required;
3. **Cheap individual experiments, large total volume**: this is exactly the kind of work where people balk at the volume but AI does not.

To use the AI workforce, people set the direction (the goal is a multi-tier Pareto frontier rather than a single-point optimum) and the scope (dataset, metrics, compression-ratio range, and the stylistic space for instruction design). The framework then concurrently generates candidate compression strategies, evaluates each one, maintains a repository of candidate versions, and produces densely sampled points along the cost–accuracy curve. People finally select tiers from the curve according to business budgets.

Note that this exploration is not unstructured brute-force enumeration. The framework's search kernel uses quality-diversity algorithms such as MAP-Elites: it divides candidates into niches by cost tier and retains only the best historical compression strategy as the elite in each tier. The resulting archive naturally contains "the best option at every cost tier"—**the archive itself is the deliverable**, rather than a large set of results that people must sift through afterward.

### Classification

This is a **mix of Type A and Type C**:

- The trade-off among compression ratio, accuracy, and cost is known to exist. This is the Type A part: the framework's value is turning a human process that dares to try only 5 points into an AI process that covers 50 points.
- Whether a clever compression instruction could push the entire curve upward is unknown. This is Type C: AI tries dozens of additional instruction variants. A success is a valuable discovery; a failure still establishes that the ceiling of the instruction space for this type of dataset is nearby.

In either case, the exploration produces a deliverable: either an improved curve or a curve with an established upper bound.

---

## Rules for Use

1. When deciding whether to use AntOmniEvo, ask only one question: **"If you had a free, fast, infinitely patient execution team, could people make this direction work?"** If the answer is a definite "no", drop it; if the answer is "yes" or "not sure", run it with the framework.
2. Do not conclude that the framework is unsuitable just because one exploration produced no useful result—first determine whether the cause was the direction or the execution.
3. Type C problems (unknown feasibility) are the framework's primary battleground: spend compute to buy information about whether a direction is feasible.
4. Human responsibility comes down to two things: set the direction and scope; validate the results and decide whether to continue, change direction, or stop.
