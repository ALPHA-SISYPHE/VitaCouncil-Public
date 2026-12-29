# VitaCouncil 3.2

**把饮食、运动和固定日程放在同一张时间表里讨论。** 可以向一位专家咨询，也可以让健康顾问、营养师和行动教练一起核对方案。用户可以中途补充条件、撤回委托、只做试算，或在工作台里检查真正生效的安排。

[开发导读](docs/DEVELOPMENT_GUIDE.md) · [架构图与代码入口](docs/ARCHITECTURE.md) · [3.2 产品目标](docs/GOAL-03E.md) · [已知问题和验证范围](docs/KNOWN_ISSUES.md) · [三个开发 Skill](skills/)

> 明天 11:50 有实验课，食堂 11 点开。帮我排一顿课前午餐，留十分钟走到实验楼，最多 20 元。原来的训练计划作废了。

在 3.2 的一次合成场景实测中，营养师核算了一顿约 7.31 元的午餐，邀请教练核对步行时间。最终用餐时段为 11:10–11:35，步行后预计还余 5 分钟。教练参与讨论，没有新增训练。换模型、日期或资料，结果可能不同。

## 课程要求

[期末大作业任务书 · 多智能体独立业务任务与群聊协作（12 月 11 日版，PDF）](docs/assignment-1211.pdf)

第 3–4 页列出功能和验收证据，第 5–6 页说明对照实验与答辩流程，第 7 页为评分标准，第 8 页为提交材料。评审时可将这些要求与上方的 3.2 产品目标对照阅读。

## 在本机运行

面向 Windows 单人使用。已包含 [网页构建](web/)，只体验产品时无需安装 Node.js。使用 Git、Python 3.12 和 uv，在 PowerShell 中运行以下命令。

```powershell
git clone https://github.com/ALPHA-SISYPHE/VitaCouncil-Public.git
Set-Location VitaCouncil-Public
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
```

选择一个自己有权使用的模型服务。在 [model.toml](model.toml) 修改 `provider`，将自己的凭据按 UTF-8 单行文本保存在对应位置。密钥不要填进代码或 TOML，也不要发到 Issue 或 PR。

| provider | 默认地址 | 服务与凭据 |
| --- | --- | --- |
| `"nc"`（默认） | http://127.0.0.1:8052/ | NC Responses，`gpt-6.3-astra`，读取 `%USERPROFILE%\Desktop\NCAPIkey.txt` |
| `"ecnu"` | http://127.0.0.1:8152/ | ECNU Chat Completions，`ecnu-max`，读取项目根目录的 `APIkey.txt` |

运行 `.\start-vita.cmd`，保留窗口并访问其中显示的地址。要用命令行群聊，再开一个终端进入同一目录运行 `.\start-chat.cmd`。CLI 使用临时会话，输入 `/plan` 查看成果，`/quit` 退出。切换模型前先结束当前请求并停止服务，再重新启动。NC 的 `reasoning_effort` 支持 `low`、`medium`（默认）、`high`。

**发送消息可能计费，一轮对话可能调用多次模型。** 缺少对应服务权限时，可先按[开发导读](docs/DEVELOPMENT_GUIDE.md)运行离线测试。项目不提供共享密钥，不会自动切换服务商。

## 如何体验

1. 先说一个困扰，如“我排练完常常错过晚饭”。观察专家是否先给有用的建议，再适时提出可代办的服务。
2. 请专家团登记一次值班。另开普通单聊，让营养师安排当日晚饭。核对是否避开值班，并留出路程。
3. 只问“假如晚半小时吃，会来不及吗”。比较工作台前后有无变化。明确改动后再刷新，检查实际生效时间和原有安排。

## 数据与边界

- 服务只应监听本机回环地址，缺少多人账号隔离。普通对话历史保存在 `%LOCALAPPDATA%\VitaCouncil\3.2-astra\<provider>\conversations.sqlite3`，未额外加密。同一浏览器工作区的普通会话默认共用已生效的安排，长期档案另行开启。临时会话不读写普通工作台。
- 报告图片和 PDF 在本机识别。发出的文字、勾选的报告项目和必要上下文会传给所选模型，联网核对还可能访问外部站点。请用合成或脱敏资料，核对日期、单位和归属。仅供信息整理与生活规划，不能替代医疗诊断和紧急救助。
- 本仓库是 VitaCouncil 项目团队成果的独立公开快照，保留团队在引擎、专业专家、工具和界面上的贡献。发布版由 ALPHA-SISYPHE 整理，未附原始用户数据、内部验收记录和历史密钥。未指定项目整体开源许可证。第三方组件及资料见[来源与声明](docs/THIRD_PARTY_NOTICES.md)。

欢迎通过 Fork 和 Pull Request 提交改进。请附脱敏复现步骤、期望与实际结果、模型或离线环境，以及修改后仍应保持的行为。
