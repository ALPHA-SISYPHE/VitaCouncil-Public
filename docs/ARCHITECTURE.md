# VitaCouncil 3.2 · 一条请求如何变成生效安排

从一个例子看调度。用户让团队定一顿课前午餐，撤销了运动计划，同时要求留出走路时间。营养师有权排餐。教练可以判断时间是否够用，但不会因此获得新增训练的权限。程序还要确认实际提交的餐次、价格和占用。

## 两层协作

```mermaid
flowchart TD
    UI["React 工作台 / CLI"] --> HTTP["FastAPI · EngineService"]
    HTTP --> Entry["接待 · 原话、事实、委托、变化"]
    Entry --> Plan{"动态选择下一步"}
    Plan -->|分派| Begin["执行前检查插话与版本"]
    Begin --> Expert["健康顾问 / 营养师 / 行动教练"]
    Expert <-->|结构化参数与结果| Tools["业务工具 · 计算、查询、排程"]
    Expert --> Verify["核验贡献、冲突和权限"]
    Verify --> Plan
    Plan -->|隔离无效结果| Isolate["保留可用意见，重新聚焦"]
    Isolate --> Plan
    Plan -->|可收尾| Finish["综合答复与发布核验"]
    Finish -->|仍有必要工作| Plan
    Finish --> Outcome["讨论记录和生效成果"]
    Outcome --> UI
    Outcome -->|普通会话| Store[("本机历史与共享安排")]
    Store -->|取用相关有效安排| Entry
```

这是群聊的逻辑示意。实际图定义在 [workflow.py](../core/workflow.py)。模型提出分工、方案和协作需求，[engine.py](../core/engine.py) 与 [scheduler.py](../core/scheduler.py) 结合当前状态选动作。每次执行或隔离后回到计划节点，结束节点也可以返回计划节点。图仅推进当前轮次，持久状态由应用管理。普通会话可以在本轮结束后继续提问。

单聊通过 [expert_threads.py](../api/expert_threads.py) 调用同一专家体系，沿自己的会话与提交路径进入工作台。群聊成功不能代表单聊同步一定成功。

## 追查一次失败

| 观察点 | 入口 | 可以核对的证据 |
| --- | --- | --- |
| 原话有没有传对 | [接待](../core/profile_extract.py) · [委托](../core/commissions.py) | 本轮原话、来源区间、时间锚点、实际授权。留意一条消息里并存的委托与撤回。 |
| 专家为何能发言却不能写 | [总控](../core/coordinator.py) · [调度](../core/scheduler.py) | 专家身份、只读角色、当前依赖和实际可见工具。 |
| 专家能否解决冲突 | [运行时](../agents/live_runtime.py) · [冲突核对](../core/conflict_review.py) | 下游实际收到的材料、工具返回、冲突对象、修订范围和再次核验。 |
| 答应的事有没有落地 | [工作台](../core/agenda.py) · [本地归档](../core/local_archive.py) | 群聊和单聊分别发布，核对净变化、会话归属、版本及碰撞。聊天中的历史成果可以和当前有效版本不同。 |
| 用户最后看到什么 | [群聊呈现](../frontend/src/groupPublication.ts) · [工作台](../frontend/src/agenda.ts) · [日历](../frontend/src/calendar.ts) | 刷新、重开、查看详情和导出后比较时间及数量。导出只涵盖受支持的条目。 |

**独立判断的边界。** 来源引文能证明原话存在，不能单独证明授权仍有效。工具核算成功也不保证工作台接受了变更。发现遗漏时，先找到第一次偏差，保留无关的合法成果。模型负责普通语义和专业判断，程序独立守住来源、权限、安全、版本和计算。当前实现仍有历史规则和复核分支，见[风险清单](KNOWN_ISSUES.md)。

## 修改后的最低证据

同一意图换自然说法应保持结果。只改一个条件，如“只试算”“取消运动”“只改这一天”，结果应在对应范围变化。对照实际业务条目和重开状态。不要发布用户原话、凭据、模型内部推理或调试数据库。更多设计理由见[架构参考](../skills/vitacouncil-member-b-pm/references/architecture.md)。
