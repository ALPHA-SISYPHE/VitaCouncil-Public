"""B、C 共用的专家接口，不承担调度、版本分配或模型调用。"""

from abc import ABC, abstractmethod

from core.schemas import BlackboardContext, ExpertId, ExpertResult, UserHealthProfile


class BaseExpert(ABC):
    """实现者声明 expert_id，读取公共画像和上下文并返回对应的业务产物。"""

    expert_id: ExpertId

    @abstractmethod
    def run(
        self, profile: UserHealthProfile, blackboard_context: BlackboardContext
    ) -> ExpertResult:
        """独立调用时传 BlackboardContext()；不得隐式串调其他专家。"""
        raise NotImplementedError
