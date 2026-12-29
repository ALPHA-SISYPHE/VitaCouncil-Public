"""Public B risk expert entry; all live judgment uses the model/tool loop."""

from agents.base import BaseExpert
from agents.live_risk import run as run_live_risk
from agents.medical_common import model_turn_budget
from core.schemas import BlackboardContext, ExpertId, ExpertResult, UserHealthProfile


class RiskAuditor(BaseExpert):
    expert_id = ExpertId.RISK_AUDITOR

    def run(self, profile: UserHealthProfile, blackboard_context: BlackboardContext) -> ExpertResult:
        with model_turn_budget():
            return run_live_risk(profile, blackboard_context)


__all__ = ["RiskAuditor"]
