"""核验多日委托的逐日合计，兼容单条与按日提交，不改变每日或单餐上限。"""
from copy import deepcopy

import pytest

from core.schemas import UserHealthProfile
from core.verification import _delivery_recheck
from tests.test_meal_group_budget_03c import _run, REQUEST, MEALS, LIMIT, BASE, DATE

DAYS = [DATE, "2029-02-03"]
BUDGET = "每日这两餐合计最多35元"


def period(*, text=BUDGET, entries=None, meals=None):
    profile = UserHealthProfile(raw_text=REQUEST + "和后天，早饭点外卖，晚饭自己做，不吃虾。" + text + "。",
                                plan_days=2, plan_start_date=DATE, entry_provenance={"calendar": {"anchor": "2029-02-01"}})
    if entries is None:
        entries = [dict(LIMIT, quote=text, hard_budget_rmb=35)]
    return _run(profile, scope="period", meals=meals or [dict(m, date=day) for m in MEALS for day in DAYS],
                constraints=deepcopy([*BASE, *entries]))


@pytest.mark.parametrize("separate", [False, True])
def test_daily_pair_bound_to_the_entire_requested_period(separate):
    text = "每天这两餐一共最多35块" if separate else BUDGET
    entries = [dict(LIMIT, quote=text, hard_budget_rmb=35, date=day) for day in DAYS] if separate else None
    p, out, result = period(text=text, entries=entries)
    assert out["status"] == "calculated" and out["verified"] and out["daily_budget_rmb"] is None
    assert _delivery_recheck(p, result, None, None)
    assert [r["combined_budget"]["date"] for r in out["daily_costs"]] == DAYS
    for row in out["daily_costs"]:
        assert row["combined_budget"]["limit_rmb"] == 35 and row["combined_budget"]["passed"]
        assert row["daily_budget_rmb"] is None and row["budget_passed"] is None
    for change in ["remove", "switch", "reprice", "remove_cap"]:
        modified = result.model_copy(deep=True)
        audit = modified.structured_artifact.planning_audit
        bills = audit["daily_costs"]
        if change == "remove":
            bills[1].pop("combined_budget")
        if change == "switch":
            bills[1]["combined_budget"]["date"] = DAYS[0]
        if change == "reprice":
            bills[1]["combined_budget"]["limit_rmb"] = 36
        if change == "remove_cap":
            audit["constraint_facts"].pop()
            audit["constraint_events"].pop()
            bills[1].pop("combined_budget")
        assert not _delivery_recheck(p, modified, None, None)


@pytest.mark.parametrize("text,fields", [
    ("两天合计最多35元", {}),
    ("每顿合计最多35元", {}),
    ("每天这两餐合计最多35元，另加五元", {}),
    (BUDGET, {"meal_slot": "dinner"}),
    (BUDGET, {"date": DAYS[0]}),
    (BUDGET, {"hard_budget_rmb": 350}),
    (BUDGET, {"quote": "35元"}),
])
def test_period_and_slot_cannot_be_broadened(text, fields):
    with pytest.raises(ValueError, match="合计"):
        period(text=text, entries=[dict(LIMIT, quote=text, hard_budget_rmb=35) | fields])


def test_second_day_must_pass_on_its_own():
    meals = [dict(m, date=day) for day in DAYS for m in MEALS]
    meals[-1]["components"] = [dict(food_id="beef", grams=800)]
    p, out, result = period(meals=meals)
    assert [r["combined_budget"]["passed"] for r in out["daily_costs"]] == [True, False]
    assert out["status"] == "needs_revision" and not _delivery_recheck(p, result, None, None)
