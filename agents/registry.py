"""显式注册和点名调用专家；错误直接交给调用方处理。"""

from agents.base import BaseExpert
from core.schemas import BlackboardContext, ExpertId, ExpertResult, UserHealthProfile


class ExpertRegistry:
    """每个实例维护自己的注册表，不为真实实现自动补充 Mock。"""

    def __init__(self) -> None:
        self._experts: dict[ExpertId, BaseExpert] = {}

    def register(self, expert: BaseExpert) -> None:
        if not isinstance(expert, BaseExpert):
            raise TypeError("expert must be a BaseExpert instance")
        try:
            expert_id = ExpertId(getattr(expert, "expert_id", None))
        except (ValueError, TypeError) as exc:
            raise ValueError("expert must declare a valid expert_id") from exc
        if expert_id in self._experts:
            raise ValueError(f"expert already registered: {expert_id}")
        self._experts[expert_id] = expert

    def invoke(
        self,
        expert_id: ExpertId | str,
        profile: UserHealthProfile,
        blackboard_context: BlackboardContext,
    ) -> ExpertResult:
        try:
            requested_id = ExpertId(expert_id)
        except (ValueError, TypeError) as exc:
            raise KeyError(f"unknown expert: {expert_id}") from exc
        if requested_id not in self._experts:
            raise KeyError(f"expert not registered: {requested_id}")
        result = self._experts[requested_id].run(profile, blackboard_context)
        if not isinstance(result, ExpertResult):
            raise TypeError(f"{requested_id} must return ExpertResult")
        if result.expert_id != requested_id:
            raise ValueError(
                f"expert identity mismatch: requested {requested_id}, got {result.expert_id}"
            )
        return result


class MockExpertRegistry(ExpertRegistry):
    """离线联调专用，无参注册三位模拟专家；无需模型或密钥。"""

    def __init__(self) -> None:
        super().__init__()
        from agents.mock_experts import (
            MockFitnessSchedule, MockNutritionist, MockRiskAuditor,
        )

        for expert in (MockRiskAuditor(), MockNutritionist(), MockFitnessSchedule()):
            self.register(expert)


def create_real_registry() -> ExpertRegistry:
    """显式选择真实业务实现，交由 EngineService 提供版本与模型调用上下文。

    行动专家为 C 当前交付的骨架，其可用范围见该模块的说明。
    """
    from agents.fitness_schedule import FitnessScheduleExpert
    from agents.nutritionist import Nutritionist
    from agents.risk_auditor import RiskAuditor

    registry = ExpertRegistry()
    for expert in (RiskAuditor(), Nutritionist(), FitnessScheduleExpert()):
        registry.register(expert)
    return registry
