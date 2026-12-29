"""同日两顿的分项价要求不覆盖合计限额，出现其它价格条件仍不授予预算。"""
import pytest

from tools.meal_group_budget import proposed_pair
from tests.test_pair_budget_scope_03c import _profile, LIMIT, CAP, SLOTS


@pytest.mark.parametrize("detail", [
    "把每顿吃啥、各要花多少、合起来多少钱发我", "每餐的菜品、费用各多少", "贴一下每顿多少钱",
    "每餐各吃什么和总价都给我", "每一顿的明细、价格都列上", "列出每顿的估价和合计多少钱",
])
def test_asking_for_breakdown_does_not_change_cap(detail):
    p = _profile(f"后天去拍照，替我排午饭和晚饭。{CAP}。{detail}。")
    assert proposed_pair(p, LIMIT) == SLOTS


@pytest.mark.parametrize("condition", [
    "每顿限14元", "每餐最多二十块", "每顿吃啥都有15块封顶", "每餐的价格不超过十二",
    "每顿要花十元", "另外每顿吃啥同事决定", "每餐价格一样", "每顿的预算另算",
])
def test_unresolved_per_meal_condition_kept(condition):
    p = _profile(f"后天排午饭和晚饭。{CAP}。{condition}。")
    assert proposed_pair(p, LIMIT) is None
