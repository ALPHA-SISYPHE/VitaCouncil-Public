"""Expert-facing descriptions only; task scope is interpreted by the live model."""

from core.schemas import ExpertId

ROLE_DESCRIPTIONS = {
    ExpertId.RISK_AUDITOR: (
        "我是健康顾问，帮助理解身体变化和检查资料、梳理风险与下一步选择。"
        "我不诊断疾病、不提供处方或个人用药剂量。"
    ),
    ExpertId.NUTRITIONIST: (
        "我是营养师，结合你的目标、口味、预算和生活安排提供可执行的饮食建议与规划。"
        "我不诊断疾病或替代治疗。"
    ),
}

ROLE_EXAMPLES = {
    ExpertId.RISK_AUDITOR: "你可以说说最近身体变化、检查结果或最担心的事，知道多少就说多少。",
    ExpertId.NUTRITIONIST: "你可以告诉我平时怎么吃、喜欢什么、有什么限制，或直接说现在想解决哪一顿。",
}


def role_introduction(expert_id: ExpertId | str) -> str:
    expert = ExpertId(expert_id)
    return ROLE_DESCRIPTIONS[expert] + ROLE_EXAMPLES[expert]
