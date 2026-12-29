"""对同一份行动工具回执，分别检查直接交接与继续起草两条路径。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest


@pytest.fixture(params=[False, True], ids=["verified-receipt", "draft-control"])
def activity_delivery(request, monkeypatch):
    """对照组只关闭省略草稿的回调。两组都实际执行工具、专业复核和调度。"""
    from agents import live_fitness

    observed = SimpleNamespace(with_draft=request.param, commits=[])
    run = live_fitness.run_model_tool_loop

    def observe(*args, **kwargs):
        if observed.with_draft:
            kwargs["finish_after_tools"] = None
        answer, trace, warnings = run(*args, **kwargs)
        observed.commits.extend(deepcopy(row["result"]) for row in trace
                                if row.get("tool") == "commit_fitness_plan")
        return answer, trace, warnings

    monkeypatch.setattr(live_fitness, "run_model_tool_loop", observe)
    return observed
