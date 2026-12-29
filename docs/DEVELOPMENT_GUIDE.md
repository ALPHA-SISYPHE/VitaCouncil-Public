# 开发导读 · 从一次委托理解整个系统

第一次接手时，建议先读[产品目标](GOAL-03E.md)，再看[运行架构](ARCHITECTURE.md)。如果只有十分钟，先问一个问题：用户最后说要办的事，能否在工作台里找到，并且只改变了获准改变的内容？

## 项目怎样走到 3.2

| 阶段 | 当时需要解决的问题 | 留下的设计 |
| --- | --- | --- |
| 早期团队开发 | 三位成员独立开发后如何接到一起 | 引擎和统一数据结构衔接健康顾问、营养师、行动教练。专家能单独完成专业任务，群聊复用同一套工具。 |
| 产品统一优化 | 单项任务做得出，用户仍不容易使用 | 借鉴 Accio Work 的协作与工作台体验，把专家入口、报告核对、讨论、修改和成果集中起来。 |
| 3.1 | 专家是否真的互相回应，能否保留上轮有效决定 | 用邀请、引用、异议与返场推动任务。把讨论权、修改权与成果发布分开，保护旧成果与未完成任务。 |
| 3.2 · 03-E | 用户明确托付后仍然只收到建议，无关背景也会导致拒绝 | 加入服务提议、关键澄清和补答、单次固定事项、普通会话共享工作台。把原文证据限定到相关任务，复核实际写入。 |

早期文件里的 A、B、C 代表原始开发分工。当前按整个产品交付，两个项目 Skill 名称中的 member-b 仅作调用兼容。设计理由与已有经验见[产品共识](../skills/vitacouncil-member-b-pm/references/product.md)和[专业边界](../skills/vitacouncil-member-b/references/domain.md)。

## 如何组织开发

PM 会话收集产品反馈、澄清高影响取舍并写 Goal。Persistent 主线程对整体验收结果负责，按需要把互不覆盖的调查、实现和测试交给子线程。每个子线程拿到用户目标、设计原因、有效纠偏与可改范围。主线程统一共享状态和权限判定，集成后亲自走一遍任务。未参与实现的评审者独立设计题目，通过网页核验成果。

例如，3.2 有一次单聊已经展示了早餐，但普通工作台仍只有原来的五项。检查时需要同时看模型工具回执、餐单版本、发布条件和工作台记录。修复后用同一委托重测，再只做试算并刷新。应先新增一项，之后仍为六项。仅看聊天里的“已安排”无法发现这个差异。

## 三个可选的 Codex Skill

[skills](../skills/) 给开发和评审人员使用。[agents/skills](../agents/skills/) 才是产品内专家的运行时说明。两组内容不能互换，运行网页无需安装 Codex。

阅读或直接引用仓库里的 SKILL.md 即可。要在 Codex 中按名字调用，将下面三个同级目录复制到自己的 Codex 技能目录。以下命令遇到同名目录会停止，避免覆盖已有定制。

```powershell
$root = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$dest = Join-Path $root 'skills'
$names = @('vitacouncil-member-b-pm','vitacouncil-member-b','long-horizon-dev')
foreach ($n in $names) {
    if (Test-Path -LiteralPath (Join-Path $dest $n)) { throw "已有 $n，请先比较版本" }
}
New-Item -ItemType Directory -Path $dest -Force | Out-Null
foreach ($n in $names) {
    Copy-Item -LiteralPath (Join-Path 'skills' $n) -Destination $dest -Recurse
}
```

新会话中可以从以下两个请求开始。

> 使用 $vitacouncil-member-b-pm 独立审查 3.2。先从用户的最终委托看群聊和工作台。区分真实故障、模拟风险和产品建议。请给出最值得解决的问题和依据，暂不修改代码。

> 使用 $vitacouncil-member-b 和 $long-horizon-dev。围绕已确认的问题，定位原话、接待、调度、工具、发布、工作台之间的第一处偏差。先用离线对照复现，修复后验证反向条件。未获本轮授权不要调用付费模型。

## 在全新克隆中验证

先按[首页](../README.md)安装 Python 依赖。在项目根目录运行。不要把个人配置或真实聊天复制进测试环境。

```powershell
uv pip check --python .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe -B tests\validate_data.py
.\.venv\Scripts\python.exe -B scripts\contract_check.py --offline
.\.venv\Scripts\python.exe -B -m pytest -q
```

后端有少数测试需要 Git 提交信息，请使用 git clone。中文合成报告测试依赖 Windows 字体。前端使用 Node.js 24 和 npm 11，构建会替换本副本中 web 目录的静态产物。

```powershell
Push-Location frontend
npm.cmd ci
npm.cmd test -- --maxWorkers=2 --no-color
npm.cmd run build
Pop-Location
git diff --check
```

离线契约检查只验证接口形状。全量回归通过也无法代表真实模型始终理解正确。需要真实复验时，明确模型、预算、停止条件与合成数据范围，记录实际产物。旧探针和脚本包含历史服务选择与实验协议，使用前单独确认，不要批量运行所有脚本。

## 怎样贡献一次可审查的修改

在自己的 Fork 中开分支。PR 里描述一个用户损失、根因证据、做了什么、什么保持不变、如何复验。修改前端时同步检查 web 构建。不要提交原始模型日志、体检资料、个人配置、访问凭据和本机数据库。优先复用成熟组件，能直接删除重复判断时不要新增另一套语义规则。
