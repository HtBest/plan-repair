<p align="center">
  <h1 align="center">BRIEF</h1>
  <p align="center">
    <strong>An Evidence-Assessed Repair-Intent Interface for LLM-Based Program Repair</strong>
  </p>
</p>


---

## 当前形式化规范版本

本分支按 [PROJECT_PLAN.md](PROJECT_PLAN.md) 将自然语言规范组件替换为公共 JML 管线。当前仍在开发验收阶段：最新本地组件检查 64 项通过。CleanAI 上的 Csv-11 开发对照已经运行：基线、自然语言、自然语言＋依赖三个条件的补丁均通过独立触发测试和完整原有测试；形式化条件在三轮检查后被拒绝，尚无接受的真实模型契约。跨文件符号解析及数组克隆纯度误判已修复，历史候选重检仍缺少关键行为覆盖。补丁独立正确性标签、二十缺陷试验集和正式实验未完成。下方原项目历史修复数量不是本分支的实验结果。

开发、验证、实验命令和本轮逐项改动见 [DEVELOPMENT_MANUAL.md](DEVELOPMENT_MANUAL.md)。

公共实现位于 `formal_spec/`，Java 分析桥位于 `java-analysis/`。它使用 Java AST 整理代码、文档和失败测试，将 WALA 1.6.10 的标量/参数/返回/完整控制依赖与显式堆 def/use、调用完成依赖结合，做跨过程反向切片，再用单个失败测试的 JaCoCo 方法覆盖裁剪。默认采用类型/字段合并、忽略执行顺序及上下文的保守抽象；它不是原版 WALA FULL。动态覆盖可补足遗漏的方法入口和兼容派发，所选路径未解析调用仍阻止契约接受。JML 经过子集解析、保留声明的去方法体源码上的 OpenJML `--check`、JavaParser SymbolSolver、沿调用链的纯度检查、独立 LLM 证据评审和测试期望检查。`UNKNOWN` 会阻止完整管线接受规范；OpenJML 的语法/类型检查不构成程序正确性证明。

目前已实现三个消融模式以及同一已接受契约的 JML/自然语言双呈现。双呈现读取同一份规范和验证记录，并检查源码与证据指纹；正式使用前还需要人工抽查等义性。默认后端模式仍为 `natural`，通过 `FORMAL_SPEC_MODE` 显式选择模式。

| 模式 | 行为 |
| --- | --- |
| `baseline` | 原有修复流程，无新增规范 |
| `natural` | 共享的原有自然语言生成与评审 |
| `natural_dependencies` | 自然语言规范加新增切片证据 |
| `formal` | JML 契约与完整验证 |
| `formal_no_dependencies` | 显式取消依赖输入和依赖验收，原始分析记录和费用仍保存 |
| `formal_no_review` / `formal_no_expectations` | 分别省略独立证据评审或测试期望检查 |
| `presentation_jml` / `presentation_natural` | 重用同一已接受契约，以不同形式提供给后端 |

### 本地环境与检查

本地已验证环境为 macOS ARM64，核心 Python 3.14.2，两个后端分别使用 Python 3.11 环境。RepairAgent 使用 OpenAI 0.27.8，ReInFix 使用 OpenAI 1.109.1，避免其依赖冲突。Defects4J 使用 JDK 11；OpenJML 21.0.28 和 Joern 4.0.651 使用独立工具环境。锁定包及下载校验值保存在 `environment/`，当前隔离 Linux 验证 57 个不同公共组件检查通过（另 7 项原生环境检查未覆盖）；完整 Linux 后端/Defects4J 复现仍待验证。Linux 还需 `procps` 提供 `ps`，用于进程树内存采样与超时清理。

在仓库根目录执行。工具、缓存、检出与日志均可放在外层 `project/tmp/`；仓库源码保留在 `project/plan-repair/`。

```bash
python3 scripts/setup_analysis_tools.py --joern
bash scripts/bootstrap.sh
.venv/bin/python -m formal_spec.cli doctor
.venv/bin/python -m pytest -q
```

Defects4J 需要另行安装项目仓库、Major、构建依赖及 Perl 模块。当前工具目录为 `../tmp/defects4j`，版本为 `8c16da8230843cdc918eaf4ddb449637f02b83c6`。可通过 `FORMAL_SPEC_DEFECTS4J` 指定其可执行文件，通过 `FORMAL_SPEC_D4J_JAVA_HOME` 指定 JDK 11。其他工具路径可用 `FORMAL_SPEC_ANALYSIS_JAR`、`FORMAL_SPEC_OPENJML`、`FORMAL_SPEC_JACOCO_AGENT`、`FORMAL_SPEC_JACOCO_CLI` 和 `FORMAL_SPEC_JOERN` 覆盖。

Maven 构建必须结束后再运行 Java 集成测试，避免读到正在替换的 JAR。JaCoCo 覆盖、Java 分析请求、标准输出、超时和验证失败均保留独立记录。

以下准备流程不调用模型 API。输出目录须为新目录；任何缺陷未通过或执行中源码发生变化，脚本以状态码 2 退出。

```bash
.venv/bin/python scripts/validate_real.py --output ../tmp/development-check
```

### 实验与正确性审查

`experiments/manifests/defects4j-v1.json` 是候选清单：679 个共同兼容候选中，预选开发集 10、试验集 20、正式集 100，三个集合互不重叠。它尚未配合真实试验冻结。准备失败和规范失败保留在结果分母中。

当前已授权 CleanAI 和总费用上限 1000 美元；本地实际配置为 `experiments/configs/cleanai-development-final.json`，主模型推定为 `gpt-6.1-sol`。所有批次共用 SQLite 费用总账，崩溃/未知用量保留完整预留。开发批次另限 10 美元。已验证新旧 SDK 真实兼容性。新环境可从 `experiments/configs/main.example.json` 配置提供商、共享账本、价格及任务上限。试验和正式任务还需将 `development_gate_file` 指向同一源码版本上完整开发集通过的 `preparation-results.json`；门槛只确认图构建、完整分母及源码/JAR 未变，不代表契约已接受；本地最新凭据为 `../tmp/development-validation-v11/preparation-results.json`，正式配置仍未冻结。真实开发修复可使用 `--split development`。当前十缺陷图构建 10/10 通过并核对了源码/JAR；Csv-11 没有所选未解析调用，其余 9 个缺陷仍有语义未知。ReInFix 还需要原始检索语料的 `rag_corpus`、匹配的 `embedding_model` 及单独的 `embedding` 价格。原始语料已下载并全量核验，路径为 `../tmp/reinfix-official/embedded_cause_97k.csv`，模型为 `text-embedding-3-large`；CleanAI 嵌入请求返回 503 `provider_authentication_required`，还需服务维护者修复认证并提供费率。通过本地网关汇总规范生成、评审、修复和检索嵌入的用量；支持 ReInFix 原有的一次五个补丁候选，并为全部输出预留额度。

```bash
.venv/bin/python -m formal_spec.cli run experiments/manifests/defects4j-v1.json experiments/configs/main.json experiments/runs/pilot --split pilot
.venv/bin/python -m formal_spec.cli freeze experiments/manifests/defects4j-v1.json experiments/configs/main.json experiments/runs/pilot/results.jsonl experiments/frozen-main.json
```

正式运行还需将 `freeze_file` 指向该冻结文件；配置或源码改变会阻止正式运行。各对照组按缺陷和重复次数交错运行，输出目录独立且不覆盖旧任务。机制实验可在冻结前用 `bug_ids` 指定预选子集；双呈现还需提供 `replay_index`（缺陷 ID 到已接受 `result.json` 的映射）。RepairAgent 已修复成功后继续循环、轮数上限自动重置和失败退出码；所有对照组统一使用最多 40 轮、首次完整测试通过即停止。该修正不声称复现历史停止规则。两个后端的 plausible 补丁都会在新的 buggy 检出上通过统一评估器重新编译、运行触发测试和全部原有测试。通过这些测试仍不会自动标记为正确。

```bash
.venv/bin/python -m formal_spec.cli collect-patches experiments/runs/formal/results.jsonl experiments/runs/formal/patches.json
.venv/bin/python -m formal_spec.cli review-packet experiments/runs/formal/patches.json experiments/review-packets/main
.venv/bin/python -m formal_spec.cli attach-labels experiments/runs/formal/results.jsonl experiments/review-packets/main-mapping.json experiments/review-packets/main/labels.csv experiments/runs/formal/labeled.jsonl
.venv/bin/python -m formal_spec.cli analyze experiments/runs/formal/labeled.jsonl experiments/runs/formal/analysis-repairagent.json --backend repairagent --manifest experiments/manifests/defects4j-v1.json --config experiments/configs/main.json
```

两个后端分别分析，重复任务按缺陷聚类进行配对 Bootstrap。只有带清单和配置的分析才检查完整计划分母；未审查或存在争议的 plausible 补丁作为未确认结果单列。`quality-packet` / `quality-score` 支持逐条规范、逐类检查的独立标注与误接受、误拒绝、未知率统计；尚无真实人工标签和 RQ3 结果。

当前主要限制是所选路径上的未解析库/反射调用、复杂对象状态和测试期望映射。旧 FULL 堆扩展性障碍已通过明确的保守依赖实现解决；图构建通过不等于契约接受。Csv-11 原生参考修复与预算耗尽路径均已验证，四个真实开发条件结果在 `../tmp/cleanai/development-comparison.json`；完整测试通过不自动等于补丁正确。官方 ReInFix 语料已通过 AdsPower macOS profile 取得，来源和指纹见 `experiments/artifacts/reinfix-official-input.json`；当前外部阻碍为 CleanAI 嵌入服务认证。完整进度和验收缺口见 [PROJECT_PLAN.md](PROJECT_PLAN.md)。

---

## 原项目背景与历史使用说明

BRIEF is an evidence-guided repair harness that externalizes repair intent as an explicit, evidence-assessed interface between project evidence and patch generation. It collects NL documentation, failing tests, and code context, and synthesizes them into a structured Repair Plan that captures intended behavior, observed violations, repair requirements, target locations, and repair direction. A Plan Assessor checks the plan against its source evidence for grounding, target consistency, coverage, and concreteness, and rejected plans are refined before use. Only an accepted plan is supplied to the repair backend as structured context; the backend retains its native tools, patch generation, validation, and refinement loop. Specification-enabled tasks stop when no plan is accepted.

The source README reports experiments on all 835 bugs of [Defects4J](https://github.com/rjust/defects4j) with GPT-6-Luna, increasing correctly fixed bugs from 59 to **256** with RepairAgent and from 203 to **327** with ReinFix. These inherited figures have not been reproduced here and are not results for the new JML pipeline. In this checkout, specification rejection stops the repair task; baseline mode explicitly selects the original procedure.


## How It Works

![image](data/image.png)

Given a repair task, BRIEF works in four stages: evidence collection, plan synthesis, plan assessment and refinement, and integration with an existing repair backend.

## Environment Setup

1. **Prerequisites:**

- Ubuntu 22.04+ (devcontainer or native)
- Python 3.10+
- Java 11
- Perl with modules: `String::Interpolate`, `DBI`
- OpenAI API key

2. **Clone and prepare:**

```bash
cd RepairAgent/repair_agent
rm -rf defects4j
git clone https://github.com/rjust/defects4j.git
cp -r ../data/buggy-lines defects4j
cp -r ../data/buggy-methods defects4j
cd ..
```

3. **Quick Setup:**

```bash
# Clone repo
git clone <repo-url>
cd RepairAgent

# Install Java + Perl deps (system-wide, critical for subprocesses)
sudo apt-get update
sudo apt-get install -y openjdk-11-jdk subversion dos2unix cpanminus libdbi-perl procps
sudo cpanm String::Interpolate DBI

# Setup defects4j
cd repair_agent/defects4j
./init.sh
cd ..

# Install Python deps
pip install -r requirements.txt

# Set API key
export OPENAI_API_KEY="sk-..."
```

---

## Running Experiments
### 1.Run a Single Bug

```bash
cd repair_agent
export PATH=$PATH:$(pwd)/defects4j/framework/bin
python3 checkout_py.py Math 98
./run.sh --ai-settings ai_settings.yaml --model gpt-6-luna -c -l 40
```

### 2.Run a Batch of Bugs

```bash
cd repair_agent
./run_on_defects4j.sh experimental_setups/test_e35_bugs_list hyperparams.json gpt-6-luna
```

The bug list file format is: `Project BugNumber` per line with blank lines between.

### 3.Output Locations

After running, results are in `experimental_setups/experiment_N/`:
- `logs/prompt_history_{Bug}/` — full conversation transcripts
- `responses/model_responses_{Bug}` — raw model responses
- `plausible_patches/plausible_patches_{Bug}.json` — successful patches
- `spec_logs/` — generated specs (parsed JSON + injected prompt text)
- `saved_contexts/` — agent state snapshots
- `mutations_history/` — fix attempt history

---
