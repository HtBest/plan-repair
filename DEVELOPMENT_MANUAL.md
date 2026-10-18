# 形式化规范项目开发手册

更新时间：2026-10-09

本手册说明当前分支如何开发、验证和运行，并记录本轮已经完成的代码改动。项目的总体目标是把 BRIEF/RepairAgent 原来的自然语言规范组件替换为可追溯、可检查的 JML 形式化规范，同时让 RepairAgent 和 ReInFix 使用同一份规范结果进行修复实验。

当前工作树基于源仓库提交 `549e689df93040fe1ec1702dbd7aef46f4c148e6`。本地远程配置为：`source` 指向原始仓库，`upstream` 指向 `HtBest/plan-repair` 私有仓库。当前修改尚未自动提交或推送。

## 当前完成状态

公共形式化规范管线、Java 分析桥、两个后端的适配层、实验记录与评估工具已经实现。最新完整本地检查为 **78 项通过**（`../tmp/final-tests.xml`）。当前源码的十个开发缺陷准备为 **10/10 通过**（`../tmp/development-validation-v14/preparation-results.json`），源码与分析 JAR 全程未变。历史隔离 Linux 检查为 57 项通过、7 项因原生依赖未安装而跳过；该历史记录不代表当前源码的完整 Linux 后端复现。

整体项目仍处于开发验收阶段。CleanAI 已生成通过配置中全部检查的 Csv-11 形式化契约，RepairAgent 的形式化条件已实际使用该契约产生通过统一完整测试的补丁（`../tmp/cleanai/llm-only-both-smoke-v5/`）；独立重复生成仍可能因需求覆盖不足被拒绝。二十缺陷、80 任务的 RepairAgent pilot 已按预注册配置启动，但在完成前中断：`results.jsonl` 记录 36 个任务，另有一个 Time-27 后端产物未写入结果文件；正式实验尚未开始。两位 subagent 已完成独立 AI 辅助标注，第三位 subagent 已仲裁契约分歧，但 `human_labels_completed=0`，这些标签不能称为人类金标准或盲审结果。

用户已确认 CleanAI API 只提供 LLM，不支持 embedding。当前采用独立的本地 BM25 检索配置，使用相同官方语料和所有对照组相同的检索方法，不再等待嵌入服务开通。官方 embedding 配置保留用于区分历史配置，当前结果不能视为官方向量检索复现。

详细里程碑和缺口见 [PROJECT_PLAN.md](PROJECT_PLAN.md)。

## 代码结构

```text
formal_spec/                 公共规范、依赖和实验管线
java-analysis/               WALA/JavaParser/堆依赖分析 Java 桥
repair_agent/                RepairAgent 后端及其适配
ReInFix/                     ReInFix 后端、RAG 和补丁验证
experiments/                 清单、配置和输入来源指纹
environment/                 锁文件、下载校验和环境诊断
scripts/                     安装、工具准备和真实缺陷准备脚本
tests/                       本地组件和后端回归测试
```

公共入口是 `formal_spec/cli.py`。它提供 `doctor`、`prepare`、`generate`、`run`、`evaluate`、`freeze`、`review-packet`、`attach-labels`、`quality-packet` 和 `quality-score` 等命令。规范结果采用版本化结构化数据，而不是让两个后端各自解析一份提示文本。

## 已完成的改动

### 1. 新增公共形式化规范管线

新增 `formal_spec/`，把原来分散在两个后端中的规范逻辑集中起来。

- `models.py` 定义 `EvidenceBundle`、`DependencySlice`、`FormalSpecBundle`、`ValidationReport` 和 `SpecResult` 等共享数据结构。
- `source.py`、`process.py`、`adapters/` 整理 Defects4J 检出代码、Javadoc、失败测试、堆栈和方法定位。
- `dependency/coverage.py` 与 `dependency/slicing.py` 处理 JaCoCo 覆盖、反向依赖切片、数据/控制/堆依赖、调用完成依赖和保守派发。
- `generation.py`、`pipeline.py`、`legacy_generator.py` 和 `legacy_verifier.py` 负责生成、修订和兼容原有自然语言规范。
- `validation/expressions.py` 与 `validation/checker.py` 分别处理受限表达式、JML 子集、符号/类型/纯度、测试期望和未知状态。
- `kind: "behavior"` 支持正常返回与允许异常共存；渲染 `signals_only` 限制异常类型，验证器处理有限的已知异常继承。独立证据评审明确区分目标修复义务与 buggy 实现当前行为；未声明的 requirement 会给出明确错误。
- `rendering.py` 为 RepairAgent 和 ReInFix 生成共享的 JML 或自然语言呈现。
- `llm.py` 提供模型客户端；`experiments/gateway.py` 统一聊天、嵌入、超时、用量和费用记录。

管线保留 `PASS`、`FAIL`、`UNKNOWN` 和 `NOT_APPLICABLE`。未解析的库调用、反射、复杂对象状态或无法恢复的测试期望会保持 `UNKNOWN`，不会被自动当作通过。

### 2. 新增 Java 分析桥和依赖实现

`java-analysis/` 新增 Maven 构建及以下实现：

- `Analyzer.java`：JavaParser 源码定位、符号解析、调用和类型信息整理。
- `HeapDependenceGraph.java`：显式字段、数组和别名相关的堆 def/use 依赖。
- `TypeFieldModRef.java`：字段读写和方法修改摘要。
- `pom.xml`：固定 Java 分析依赖和可复现构建入口。

实现采用保守的类型/字段抽象和忽略执行顺序的堆依赖；它不是原版 WALA FULL，也不把普通调用图当作切片。动态覆盖可以补充静态调用图遗漏的方法入口，但未解析调用仍会阻止完整契约接受。

本轮还修复了两个分析缺陷：跨文件 AST 现在复用本请求的 symbol resolver；Java 数组的零参数 `clone()` 按 JVM 数组语义视为纯操作，而自定义对象的 `clone()` 仍需经过真实副作用分析。

### 3. 改造 RepairAgent

RepairAgent 现在通过公共管线消费规范结果。

- `repair_agent/autogpt/commands/spec_generator.py` 和 `spec_verifier.py` 改为公共实现的兼容入口，删除两份长期分叉的实现。
- `autogpt/agents/base.py` 根据 `FORMAL_SPEC_MODE` 或超参数选择 `baseline`、`natural`、`natural_dependencies`、`formal` 及消融模式，并把规范结果注入每轮上下文。
- `autogpt/app/main.py` 固定连续模式的命令预算，不再自动重置轮数；预算耗尽以明确的 `BUDGET_EXHAUSTED` 状态退出。
- `autogpt/commands/defects4j.py` 在还原源码前保存 plausible 补丁，供统一评估器重新检查。
- `autogpt/agents/base.py` 将经过命令参数规范化的 JSON 写回历史，避免上下文重建时丢失实际执行的命令和读取结果。
- `autogpt/llm/api_manager.py`、`repairagent.py`、`commands_interface.json` 和 `ablation_study.py` 补充共享模式、模型和运行记录所需的接口。

所有对照组统一采用最多 40 轮，并在首次完整测试通过后停止。这是本项目的受控后端修正，不宣称复现历史版本的停止规则。

### 4. 改造 ReInFix、RAG 和补丁验证

- `ReInFix/src/spec/spec_generator.py` 与 `spec_verifier.py` 改为公共规范实现的兼容入口。
- `spec_integration/spec_adapter.py`、`mf_localization.py`、`reinfix_pipeline.py` 和 `reinfix_mf_pipeline.py` 接入共享结果，支持单函数和多函数入口，并支持规范模式配置。
- `src/config.py`、`src/agent/tools.py` 和验证脚本改为使用环境变量或项目内工作目录，避免覆盖用户凭据和固定写入系统 `/tmp`。
- 新增 `src/validation/D4J/validation_workspace.py`，统一检查验证工作区路径，防止补丁路径逃逸；多文件补丁按文件分组并从后向前应用，避免行号偏移。
- `src/rag_search_server.py` 支持 `REINFIX_RAG_CORPUS`、`REINFIX_EMBEDDING_MODEL` 和 `REINFIX_RAG_PORT`。加载 97k 向量时只在批量解析期间暂停循环 GC，并在异常路径恢复原状态。
- 官方向量检索分支和原始 CSV 保留；已核验 97,402 条有效的 3072 维向量。新增 `formal_spec/experiments/lexical.py` 的 SQLite FTS5 BM25 分支，只索引官方 `combined` 字段，不将 `FixedCode` 纳入检索索引。查询无需 embedding；返回项标记 `sqlite-fts5-bm25-v1`，不沿用余弦阈值。索引来源、哈希和行数见 `experiments/artifacts/reinfix-bm25-input.json`。
- 修复单函数数据集加载器使用错误变量、SF/MF 响应文件路径误建为目录、统计函数导入位置错误，以及结果记录器对 RepairAgent 整套运行依赖的耦合。
- CleanAI 不支持 `stop` 请求参数时，网关在本地应用相同停止字符串，防止将模型虚构的 Observation 交给 ReAct 工具解析器；计费仍使用供应商返回的完整 Token 用量。
- 新增 `src/chat_compat.py`，将 CleanAI 不支持的多候选请求拆为逐个单输出请求，并保留每次真实用量；plausible 结果路径改为绝对路径，避免统一评估器漏读后端已保存的补丁。可选 `python-dotenv` 缺失时不再阻断入口。

### 5. 新增实验、预算和审查工具

`formal_spec/experiments/` 新增：

- `manifest.py`：候选缺陷清单、分层和互斥集合。
- `runner.py`、`launcher.py`、`replay.py`：分组、重复、超时、源码恢复和运行记录。
- `campaign_budget.py`、`gateway.py`：共享 SQLite 费用总账、预留、异常用量和提供商请求记录。
- `freeze.py`、`analysis.py`：源码/配置/JAR 指纹、冻结和配对统计。
- `evaluator.py`、`patches.py`：在新的 buggy 检出上重新编译、运行触发测试和完整测试集。
- `review.py`、`quality.py`：补丁盲审包、规范逐条质量标签和结果合并。
- `rag.py`、`joern.py`：RAG 与 Joern 的隔离启动和健康检查。

新增 `experiments/configs/`、`experiments/manifests/`、`experiments/development-status.json` 和 `experiments/artifacts/reinfix-official-input.json`，保存配置、分母、输入来源和指纹。正式实验前必须冻结清单、配置、源码和分析 JAR。

### 6. 环境、文档和测试

- `environment/` 保存三个隔离 Python 环境对应的锁文件、工具下载 SHA256 和本地诊断。
- `scripts/bootstrap.sh`、`setup_analysis_tools.py` 和 `validate_real.py` 提供安装、工具准备和真实缺陷准备入口。
- `tests/` 新增预算、契约、依赖、实验控制、HTTP 网关、原生后端、RAG 加载和运行器测试。
- 更新根 README、`repair_agent/README.md`、`ReInFix/README.md`、`.gitignore` 和 `pyproject.toml`，说明新入口、环境和忽略生成物。
- 新增 [PROJECT_PLAN.md](PROJECT_PLAN.md)，记录按 `method.pdf` 拆分的开发阶段、验收条件和有效性验证计划。

## 开发环境和基本命令

所有命令从仓库根目录 `project/plan-repair` 执行。缓存、检出目录和日志放在外层 `project/tmp/`，不要把大型语料或凭据写入 Git 工作树。

```bash
python3 scripts/setup_analysis_tools.py --joern
bash scripts/bootstrap.sh
.venv/bin/python -m formal_spec.cli doctor
```

RepairAgent 和 ReInFix 使用独立的 Python 3.11 环境，以隔离各自的 OpenAI SDK 版本；公共工具使用 `.venv`。Java 分析桥使用 JDK 11 目标配置和独立的 OpenJML 21 工具环境。

构建 Java 分析 JAR：

```bash
../tmp/tools/maven/bin/mvn \
  -Dmaven.repo.local=/Users/tao/Desktop/UMass/26T2/COMPSCI621/project/tmp/m2 \
  -q -f java-analysis/pom.xml package
```

运行本地回归：

```bash
.venv/bin/python -m pytest -q \
  --basetemp=../tmp/pytest-unique \
  --junitxml=../tmp/result-unique.xml
```

运行真实缺陷准备（不调用模型 API）：

```bash
.venv/bin/python scripts/validate_real.py \
  --output ../tmp/development-check
```

输出目录必须是新目录。准备阶段失败、源码或分析 JAR 在过程中变化时，脚本应以失败状态退出。

## 规范和实验运行顺序

1. 用 `formal_spec.cli prepare` 收集缺陷证据、失败测试、动态覆盖和依赖切片。
2. 用 `formal_spec.cli generate` 生成并修订形式化规范；最多三轮，保存每一轮原始响应、解析结果和验证报告。
3. 用 `formal_spec.cli run` 按清单和配置执行 `baseline`、`natural`、`natural_dependencies`、`formal` 和消融条件。
4. 对每个 plausible 补丁调用 `formal_spec.cli evaluate`，在新的 buggy 检出上运行触发测试和完整测试集。
5. 用 `collect-patches`、`review-packet` 和 `attach-labels` 生成并合并盲审标签。
6. 用 `quality-packet`、`quality-score` 和 `analyze` 计算规范质量、补丁正确性和配对统计。
7. 只有开发门槛、来源指纹、预算和分母均通过后，才运行 `freeze` 和正式试验。

`UNKNOWN`、规范拒绝、准备失败、超时和预算耗尽必须保留在结果分母中。不能通过删掉难处理的缺陷、增加无依据的 `requires`、把 buggy 执行结果当作正确答案或放宽契约覆盖来提高表面通过率。

## API、Codex 和嵌入约束

自动实验的聊天和嵌入请求只能经由 `formal_spec/experiments/gateway.py`，以便记录模型、请求、token、费用、超时和失败。CleanAI 密钥只从环境变量读取，不写入配置或日志；总上限为 1000 美元，每批开发另设 5–25 美元上限，共用 SQLite 账本。CleanAI 曾忽略请求中的输出 Token 上限，因此网关按模型最大输出 128,000 Token/候选保守预留，并记录超过请求上限的响应。

代码阅读、实现和调试可以使用当前 Codex。若以后用 `codex exec` 批量生成实验结果，必须新增明确的 Codex 适配器，并记录模型、提示、工具权限、输出和预算；Codex 产生的开发补丁不能直接冒充 RepairAgent/ReInFix 正式实验结果。

ReInFix 官方语料使用 `text-embedding-3-large` 生成 3072 维向量。它不是生成规范的必需组件，而是当前官方 RAG 检索配置的一部分。若改用其他嵌入模型或关键词检索，必须重新建立索引、统一应用到所有对照组，并作为独立实验配置报告；不能把不同向量空间混用。

## 验证证据位置

- 本地完整检查 78 项通过：`../tmp/final-tests.xml`
- 当前源码十缺陷准备：`../tmp/development-validation-v14/preparation-results.json`
- Linux 检查：`../tmp/linux-check-rag-final/summary.json`
- RAG 语料和加载健康检查：`../tmp/reinfix-official/`
- 规范和补丁开发诊断：`../tmp/cleanai/development-review-final/`、`../tmp/cleanai/quality-review/`
- 共享费用账本：`../tmp/cleanai/campaign-budget.sqlite3`

这些文件是验证证据，不等于最终有效性结果。当前已有 AI 辅助独立规范质量和补丁正确性标签，保存在 `../tmp/cleanai/annotation/`；人工标签仍为 0，且补丁审查不是盲审金标准。契约质量报告明确保留 366 条完整标签，其中 344 条有对应验证器预测，22 条未评分。

## 继续开发前必须遵守的规则

- 修改分析器、规范 schema、验证器或后端控制流后，重新构建分析 JAR，并重新运行受影响的本地检查。
- 修改会影响真实实验输入的代码后，重新执行十缺陷准备并更新源码/JAR 指纹；不要沿用过期的门槛文件。
- 任何新模型请求都必须使用共享费用网关和唯一输出目录；不要重置账本或删除失败请求的预留。
- 保留原始 ReInFix CSV，不要就地清洗、降维或替换其向量。
- 对无法证明的语义保留 `UNKNOWN`，并在报告中说明阻碍原因。
- 补丁通过测试只标记为 plausible；本轮 subagent 标签明确记录为 AI-assisted。只有独立人工审查或预先定义的等价性证据才能提供人类金标准的正确性标签。
- 遵守项目根目录 `AGENTS.md`：文件操作限于 `project/`，不读取上级 Agent 指令，不自动提交或推送。

## 尚未完成的工作

1. 解释并决定如何处理未完成的 RepairAgent pilot；当前不能把 36 个记录任务或 Time-27 单独产物当作完整 80 任务结果。
2. 扩展复杂对象状态、集合/量词、异常条件和库/反射语义，并为每项扩展增加回归测试。
3. 根据 pilot 的实测成本和失败结构，决定是否冻结正式配置和可承受的正式分母；不能把 pilot 直接当作正式实验。
4. 如需人类金标准，完成独立规范质量与盲补丁正确性复核；当前 AI 辅助标注、仲裁、配对统计和成本分析产物已生成，但不能替代人类复核。
5. 形成最终报告，严格区分组件通过、规范接受、测试通过、AI 辅助标签、人类判定正确和 `UNKNOWN`。

## CleanAI LLM-only 实验入口

密钥只从 `CLEANAI_API_KEY` 读取，端点为 `https://api.cleanai.vip/v1`。不得向该提供商发送 embedding 请求。

```bash
.venv/bin/python -m formal_spec.cli run \
  experiments/manifests/defects4j-v1.json \
  experiments/configs/cleanai-reinfix-bm25-smoke.json \
  ../tmp/cleanai/new-unique-run --split development
```

`cleanai-llm-only-main.json` 为两个后端的独立实验配置；当前尚未冻结。BM25 索引为 `../tmp/reinfix-official/bm25-v1.sqlite3`，共 97,402 项，约 325 MB；建索引耗时约 42 秒。相同官方文本检索不表示与官方向量检索等效。

当前开发诊断：`../tmp/cleanai/llm-only-both-smoke-v5/` 的 Csv-11 RepairAgent 四组均产生通过触发及完整原始测试的 plausible 补丁；ReInFix B/NL/NL D 产生 plausible 补丁，F 因规范拒绝而停止。`../tmp/cleanai/development-specs-v14/` 的十缺陷独立契约诊断已全部尝试，接受 0/10，并保存逐条拒绝和 UNKNOWN 原因。一次接受的 smoke 契约不替代这项重复诊断，也不能据此声称形式化方法有效。
