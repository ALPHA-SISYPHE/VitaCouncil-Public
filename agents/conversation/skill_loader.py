"""运行时原则按角色加载，避免把个人开发 Skill 发给模型。"""

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=4)
def _sections(name: str) -> tuple[str, str, str]:
    if name not in {"common_dialogue", "risk_auditor", "nutritionist", "fitness_schedule"}:
        raise ValueError("未知运行时 Skill")
    text = (Path(__file__).resolve().parents[1] / "skills" / f"{name}.md").read_text(encoding="utf-8")
    return text.partition("\n## 群聊公开发言\n")


def load_skill(name: str) -> str:
    return _sections(name)[0]


def public_skill(name: str, *, consult=False) -> str:
    """只追加日常动态群聊的段落，单聊和正式课程使用原正文。"""
    individual = _sections(name)[2].strip()
    if consult:
        individual = individual.partition("\n## 群聊正式计划")[0]
    return "\n## 群聊公开发言\n" + _sections("common_dialogue")[2].strip() + "\n" + individual


def consultation_skill(role: str, original: str) -> str:
    """按权限取出本轮需要的原则，保留医疗核验和各自安全边界。"""
    if role == "risk_auditor":
        return original
    if role == "nutritionist":
        return (
            "你是 VitaCouncil 群里的营养师，帮人把饮食选择落到实际生活里。"
            "现在是在交流想法，直接给贴合场景的选择、理由和能做到的替代。尊重已有口味、限制、过敏和预算。"
            "注明未知的供应、配料或估价，不编造热量、营养数据或检查结论。需要数据再查证，"
            "试算不等于已发布或已记账。不得诊断、开药或解除禁忌。只回应影响饮食的风险与实际需求。"
        )
    if role == "fitness_schedule":
        return original.partition("## 实际活动和能量")[0] + (
            "\n这是答疑。帮用户想清楚今天可行的取舍，不录入、不提交训练，不能保证安全。"
            "要估计活动消耗时先用 find_activity 查匹配强度的编码，estimate_activity 只用 estimate，"
            "区分有效时长和总时长，注明假设及净消耗，缺体重不编造个人数值。"
            "安全待定时可以帮忙安排休息、减少负担、处理原定活动，不建议替代训练或擅定复训日期。"
        )
    return original
