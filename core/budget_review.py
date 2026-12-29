"""Budget origin and arithmetic are separate checks; unknown never means zero."""
import math

from core.profile_extract import budget_quote, verify_entry_provenance


def delivery_budget(profile, menu, changed=frozenset()):
    audit = getattr(menu, "planning_audit", {})
    value = audit.get("daily_budget_rmb")
    supplied = profile.daily_budget_rmb
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
        raise ValueError("invalid budget")
    if supplied is not None:
        if value is not None and value != supplied:
            raise ValueError("conflicting budget")
        return supplied
    if value is None:
        return None
    if "daily_budget_rmb" in changed or "daily_budget_rmb" in verify_entry_provenance(profile)["paths"]:
        raise ValueError("explicitly cleared")
    # Older receipts may only contain the scalar. Require an unambiguous daily amount.
    if audit.get("budget_passed") is False:
        from tools.nutrition_delivery import bill
        accounts = [bill(day, value) for day in menu.daily_plans.values() if day.meals]
        over = [row for row in accounts if row["passed"] is False]
        if not over or not all(row["actual_only"] for row in over):
            raise ValueError("failed budget audit")
    if "constraint_facts" not in audit:
        if not budget_quote(profile.raw_text, value) or audit.get("budget_passed") is not True:
            raise ValueError("missing budget source")
        return value
    facts = [row for row in audit.get("constraint_facts", [])
             if row.get("kind") == "budget" and not row.get("meal_slot")]
    if not facts or any(type(f.get("hard_budget_rmb")) not in (int, float)
                        or f.get("hard_budget_rmb") != value or f.get("source_index", 0) != 0
                        or not isinstance(f.get("quote"), str) or profile.raw_text.count(f["quote"]) != 1
                        or not budget_quote(f["quote"], value, profile.raw_text) for f in facts):
        raise ValueError("unverified budget")
    return value
