# 产品与架构研究入口

从[产品共识](product.md)、[架构与理由](architecture.md)和[专业边界](../../vitacouncil-member-b/references/domain.md)确认设计目的。项目现场见[公开接续页](../../vitacouncil-member-b/references/DEVELOPMENT_PROGRESS.md)。历史讨论、原始盲题和内部资料不随公开版分发。

- 体验参考 [Accio Work](https://www.accio-ai.com/)，关注专家协作、任务推进和可操作成果。
- Agent 与工具设计参考 [Building effective agents](https://www.anthropic.com/research/building-effective-agents) 和 [Writing effective tools](https://www.anthropic.com/engineering/writing-tools-for-agents)。用用户能否完成任务衡量复杂度是否值得。
- 对照 [LangGraph 中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)、[动态路由](https://docs.langchain.com/oss/python/langchain/multi-agent/router)时，先核对现有会话存储、外部调用的副作用与恢复语义。项目没有承诺采用所有参考实现。
- 原文定位可参考 [LangExtract](https://github.com/google/langextract)，结构化校验见 [Pydantic validators](https://docs.pydantic.dev/latest/concepts/validators/)。逐字匹配不能独立证明用户授权。引入依赖前核对版本、维护成本、许可和隐私。

只在当前决策需要时补查原始资料。保留参考理由、适用边界和已知反例。
