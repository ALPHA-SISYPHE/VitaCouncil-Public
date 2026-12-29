"""MockEngineService：与 EngineService 完全相同的五个入口，专家换成 A 的可复现测试替身。

它执行的是真实引擎的流程（首轮顺序、冲突驱动修订、澄清、条件变更、版本与收口），
只是专家返回固定结果，因此 C 可以据此开发页面与 SSE，A 也能在 B 交付正式注册表前自测。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date

from core.engine import EngineLimits
from core.mock_experts import MockExpertContext, MockRegistry
from core.model_client import ModelCallManager
from core.schemas import (ClarificationRequest, ConditionUpdate, ExpertResult, ProfilePatch,
                          SessionSnapshot, UserHealthProfile)
from core.service import EngineService, InlineRunner
from core.session import SessionStore


class MockEngineService(EngineService):
    """真实服务的模拟版：同一接口、同一流程、固定可复现的专家结果。"""

    def __init__(self, *, behaviour: Mapping[str, str] | None = None,
                 clarify: Mapping[str, ClarificationRequest] | None = None,
                 model_manager: ModelCallManager | None = None,
                 store: SessionStore | None = None,
                 limits: EngineLimits | None = None,
                 synchronous: bool = False,
                 clock: Callable[[], date] | None = None) -> None:
        self.mock_registry = MockRegistry(context=MockExpertContext(
            behaviours=dict(behaviour or {}), clarify=dict(clarify or {})))
        super().__init__(
            self.mock_registry, model_manager=model_manager, store=store, limits=limits,
            runner=InlineRunner() if synchronous else None, clock=clock)

    # 便于测试在运行途中切换专家行为（例如模拟失败后重试、超时等）。
    def set_behaviour(self, expert_id: str, behaviour: str) -> None:
        self.mock_registry.set_behaviour(expert_id, behaviour)

    def set_clarification(self, expert_id: str, request: ClarificationRequest) -> None:
        self.mock_registry.context.clarify[expert_id] = request

    @property
    def calls(self) -> list[tuple[str, object]]:
        return self.mock_registry.context.calls

    def reset_calls(self) -> None:
        self.mock_registry.context.calls.clear()


__all__ = ["MockEngineService", "SessionSnapshot", "ExpertResult", "ConditionUpdate",
           "ProfilePatch", "UserHealthProfile", "InlineRunner"]
