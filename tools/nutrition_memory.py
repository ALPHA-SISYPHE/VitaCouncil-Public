"""仅消费当前工作区针对营养师投影的有效饮食信息。原始聊天不能替代档案授权。"""
from __future__ import annotations

from tools.meal_serving import ingredient_references
from tools.nutrition_tools import excluded_foods, load_foods, restriction_tags

_HARD = {"allergy", "avoid"}
_KINDS = _HARD | {"preference", "scene"}


def current_notes(context):
    if context is None:
        return {}
    rows = context.memory_hints.get("personal_context") or []
    return {row["id"]: row for row in rows if isinstance(row, dict)
            and row.get("subject") == "self" and row.get("kind") in _KINDS and row.get("id")
            and isinstance(row.get("quote"), str) and row["quote"].strip()
            and (row.get("state") in {"active", "today"} and row.get("certainty") == "confirmed"
                 or row.get("state") == "review" and row.get("kind") in _HARD)}


def bound_facts(context, bindings):
    """只允许将当前档案的饮食信息映射到目录，不允许用旧记忆授权改餐、预算或解锁。"""
    notes = current_notes(context)
    if set(bindings) - set(notes):
        raise ValueError("这条档案已不可用，请移除无效编号。")
    foods = load_foods()
    tags = set(restriction_tags(foods))
    result = []
    for identifier, note in notes.items():
        rule = bindings.get(identifier) or {}
        if note["kind"] not in _HARD and not rule:
            continue
        if set(rule) - {"food_ids", "restriction_tags", "allowed_scenes"}:
            raise ValueError("档案只可对应已知食物或日常场景。")
        ids = rule.get("food_ids", [])
        marked = rule.get("restriction_tags", [])
        choices = rule.get("allowed_scenes", [])
        if (not all(isinstance(row, list) and all(isinstance(t, str) for t in row)
                    for row in (ids, marked, choices))
                or set(ids) - set(foods) or set(marked) - tags
                or set(choices) - {"home", "canteen", "takeaway", "convenience"}):
            raise ValueError("请核对档案中回避的食物、限制类别或场景。")
        if note["kind"] not in _HARD and marked:
            raise ValueError("日常偏好不能作为已核实的禁忌。")
        if note["kind"] in _HARD and choices:
            raise ValueError("过敏、忌口不能被改为场景偏好。")
        if marked:
            ids = sorted(set(ids) | {key for key, food in foods.items() if set(marked).intersection(food["restriction_tags"])})
        fact = dict(constraint_id="memory_" + identifier, memory_id=identifier, source_index=-1,
                    kind=note["kind"] if note["kind"] in _HARD else "preference",
                    quote=note["quote"], food_ids=sorted(set(ids)), hard_budget_rmb=None)
        if marked:
            fact["restriction_tags"] = sorted(set(marked))
        if fact["kind"] in _HARD and (ids or marked):
            names = ingredient_references(note["quote"], foods)
            blocked = excluded_foods([fact], {}, foods)
            if names and not any(blocked.intersection(group) for group in names):
                raise ValueError("档案中的食材与提交的回避编号不一致，请重新核对。")
        if choices:
            fact["allowed_scenes"] = sorted(set(choices))
        if note.get("state") == "today":
            fact["date"] = note["recorded_on"]
        if note.get("state") == "review":
            fact["review_required"] = True
        result.append(fact)
    return result


def bind_menu(plan, context, changes=None):
    """每次重建并校验。删除、撤回及过期的编号无法从旧会话复活。"""
    audit = plan.planning_audit
    notes = current_notes(context)
    old = audit.get("constraint_facts", [])
    if not notes and not changes and not audit.get("memory_bindings") and not any(f.get("memory_id") for f in old):
        return plan
    current = {key: value for key, value in audit.get("memory_bindings", {}).items() if key in notes}
    added = set()
    for item in changes or []:
        if not isinstance(item, dict) or not isinstance(item.get("memory_id"), str) or item["memory_id"] in added:
            raise ValueError("每个档案编号仅可指定一次。")
        key = item["memory_id"]
        binding = {k: v for k, v in item.items() if k != "memory_id"}
        if key in current and current[key] != binding:
            # 再次核对只能补上遗漏的食物，不接受模型单方面放宽原有过敏范围。
            if key in notes and notes[key]["kind"] in _HARD and any(
                    not set(current[key].get(k, [])) <= set(binding.get(k, [])) for k in ("food_ids", "restriction_tags")):
                raise ValueError("不可由配餐工具解除既有档案限制，请先核对实际变化。")
        current[key] = binding
        added.add(key)
    facts = [f for f in old if not f.get("memory_id")] + bound_facts(context, current)
    if facts == old and current == audit.get("memory_bindings", {}):
        return plan
    updated = plan.model_copy(deep=True)
    updated.planning_audit.update(constraint_facts=facts, memory_bindings=current)
    return updated
