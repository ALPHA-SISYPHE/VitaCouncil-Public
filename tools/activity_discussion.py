"""群内排程讨论只读取本轮核对结果，发言不授予写入权限。"""

from __future__ import annotations

import re
from datetime import date

from agents.fitness_schedule import DAY_MINUTES, MEAL_GUARD_MINUTES, _clock_to_minutes, _minutes_to_clock
from core.delivery_checks import incomplete_activity, unsafe_instruction
from core.delivery_summary import activity_blocks
from core.group_safety import activity_clearance
from core.schemas import FitnessArtifact, NutritionArtifact
from tools.activity_timing import _DAY, _DURATION, _applies_to_day, _duration_minutes


_SLOT_REASONS = {
    "slot_meal": "与用餐或餐前准备、训练转场时间冲突",
    "slot_post_meal": f"未留够餐后 {MEAL_GUARD_MINUTES} 分钟的训练间隔",
    "slot_fixed": "与固定安排或转场时间冲突",
    "slot_sleep": "与睡眠时间冲突",
    "slot_bedtime": "挤占睡前保护时间",
    "slot_availability": "可用时段容不下训练和必要转场",
    "slot_overlap": "各段训练重叠或换场时间不够",
}


def timing_failure(result: dict) -> bool:
    """只处理确实执行过且仅因时间冲突被拒的提交。"""
    return (result.get("status") == "tool_error" and bool(result.get("issues"))
            and bool(result.get("detail_codes")) and set(result["detail_codes"]) <= _SLOT_REASONS.keys())


def timing_receipt(result: dict) -> str:
    """公开回执不转发模型填的名称、任意参数、个人日程标签或内部索引。"""
    reasons = "，".join(_SLOT_REASONS[code] for code in result["detail_codes"])
    days = sorted({row["date"] for row in result["issues"]})
    when = "、".join(days[:3]) + ("等日期" if len(days) > 3 else "")
    return f"{when} 尝试的训练时段{reasons}。本轮没有新增训练。请确认还有哪些时段可以用。"


def timing_feedback(days: list[str], menu: NutritionArtifact | None, plan: FitnessArtifact | None,
                    selected: tuple[str, ...] | list[str] = ()) -> dict:
    """向教练列明查询范围内哪些日期有真实动作。空白日期不推断为休息或整天无解。"""
    checked = sorted(selected) if selected else days if len(days) <= 7 else []
    by_day = []
    sessions = plan.exercise_sessions if plan else []
    for day in checked:
        rows = [f"{s.start_time}–{s.end_time} {s.label}" for s in sessions if s.date == day]
        item = {"date": day, "weekday": "周" + "一二三四五六日"[date.fromisoformat(day).weekday()],
                "sessions": rows}
        meals = []
        current = menu.daily_plans.get(day) if isinstance(menu, NutritionArtifact) else None
        for meal in current.meals if current else ():
            if not meal.occupies_time or getattr(meal, "pending_time", None):
                continue
            until = _clock_to_minutes(meal.end_time) + MEAL_GUARD_MINUTES
            clock = ("次日 " if until >= DAY_MINUTES else "") + _minutes_to_clock(until % DAY_MINUTES)
            meals.append({"meal_end": meal.end_time, "guard_until": clock})
        if meals:
            item["post_meal"] = meals
        by_day.append(item)
    return {
        "days": by_day,
        "rule": (f"排程为餐后训练预留 {MEAL_GUARD_MINUTES} 分钟，轻量活动也按此核对。"
                 "guard_until 只是这顿饭的保护终点，不代表那时有空或已获运动许可。"),
        "reply": ("回应同事或用户要核对的具体取舍。分清哪些时段核过、哪些没排、为什么。"
                  "没排不等于全天没空。对照固定起止、最新限制、准备和返程，估算不可当作保证。"
                  "如用户提出假设，另算改变后的间隔并说明是否够用，不能把设想当成已经改好的安排。"
                  "说出最有用的下一步，别只报动作数量。"),
    }


def _unverified_training(text: str, blocks: list[dict]) -> bool:
    """核对确定性的开练承诺。只检查模型发言，不从用户措辞推断请求和授权。"""
    days = {block["day"] for block in blocks}
    for sentence in re.split(r"[。！？；;!?\n]", text):
        labels = []
        for clause in re.split("[，,]", sentence):
            labels = _DAY.findall(clause) or labels
            if re.search(r"如果|假如|能否|是否|不[会能宜要够]|不建议|暂不|没法|并未|还没|没有|未排|别", clause):
                continue
            commitment = re.search(
                r"(?:照常|照旧|可以|能|正常|已(?:经)?|按原计划)(?:正常|按时|继续|开始|完整|直接|照常|照旧|都|也)*"
                r"(?:跟练|跟全|跟完|练完|训练|开练|运动|上课|排上|排好|安排好|安排了|补上)", clause)
            if (not days or any(not any(_applies_to_day([label], day) for day in days) for label in labels)):
                if commitment or activity_clearance(clause):
                    return True
        # 不能把短于实际排程保护时间的餐后间隔说成足够开练。
        for m in _DURATION.finditer(sentence):
            before, after = sentence[:m.start()], sentence[m.end():]
            minutes = _duration_minutes(m)
            if (minutes is not None and minutes < MEAL_GUARD_MINUTES
                    and re.search(r"(?:餐后|饭后|吃完|用餐后)(?:休息|等|再等|过|隔|留出|留|了|后|只|有|就|，|,)*$", before)
                    and re.match(r"[，,]?(?:也|就|已经?|仍|完全)*(?:能|可以|可直接|足够|够)(?:直接|继续|开始|完整|正常|照常)*"
                                 r"(?:训练|跟练|跟全|跟完|运动|开练|锻炼|快走|跑步)", after)):
                return True
    return False


def unsupported_reply(text: str, plan: FitnessArtifact | None) -> bool:
    """面向用户的解释不能替代核验、宣称代办或添加未发生的改动。"""
    compact = re.sub(r"[^\S\n]|[*_]", "", text)
    if unsafe_instruction(text) or re.search(
            r"(?:已(?:经)?|刚刚|我把|我给你|我帮你)[^，。！？；]{0,16}"
            r"(?:补上|排上|排入|补进|加进|补排|改排|调到|挪到|新增|登记|安排了|已排)"
            r"|(?:全部|所有|其余|其他)(?:时段|时间).{0,4}(?:占满|排满|都满)"
            r"|绝对安全|肯定没事|没有任何风险", compact):
        return True
    blocks = activity_blocks((s.date, s.start_time, s.end_time, s.label)
                             for s in plan.exercise_sessions if s.date) if plan else []
    return incomplete_activity(text, blocks) or _unverified_training(compact, blocks)
