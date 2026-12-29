"""四例配对实验。默认只列计划，显式 --live 才运行 NC。详见公共协议第 7 节。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import asdict
from datetime import date, datetime, timezone
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from agents.live_runtime import MAX_MODEL_CALLS
from core.engine import EXPERT_ORDER, EngineLimits
from core.model_client import ModelCallManager
from core.product_model import product_model
from core.service import EngineService, InlineRunner
from eval.cases import get_cases
from eval.trace_audit import audit_snapshot

MODES = ("dynamic", "round_robin")


def _write(path, data):
    # 独占创建，避免一次意外重启覆盖旧记录，失败记录也予以保留。
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def source_digest():
    """仅覆盖参与正式运行的代码、规则和数据，不访问密钥、运行日志或用户数据。"""
    digest = hashlib.sha256()
    for pattern in ("agents/**/*.py", "agents/skills/*.md", "core/**/*.py", "tools/**/*.py",
                    "data/**/*.json", "eval/cases.py", "eval/trace_audit.py", "eval/run_benchmark.py"):
        for path in sorted(ROOT.glob(pattern)):
            digest.update(path.relative_to(ROOT).as_posix().encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def manifest():
    p = product_model()
    if (p.provider, p.model, p.reasoning_effort) != ("nc", "gpt-6.3-astra", "medium"):
        raise ValueError("本批次仅适用于 NC GPT-6.3 Astra medium 预置配置")
    return dict(model=p.model, provider=p.provider, effort=p.reasoning_effort, protocol="responses",
                use_memory=False, eval_mode=True, course_coordinator=True, first=list(EXPERT_ORDER),
                limits=asdict(EngineLimits()), max_model_calls_per_expert=MAX_MODEL_CALLS,
                timeout=120, max_retries=0, modes=list(MODES), source_sha256=source_digest(),
                packages={k: version(k) for k in ("langgraph", "openai", "pydantic", "jsonschema")})


def protocol_errors(trace, case, mode, records):
    """只审计运行协议。逐案专业结论须另对照预设的关键判断和依据。"""
    issues = []
    if (trace.mode != mode or not trace.events or trace.events[0].type != "session_started"
            or trace.events[0].payload.mode != mode or trace.events[0].payload.use_memory):
        issues.append("启动模式或记忆设置不符合约定")
    if trace.profile.raw_text != case.profile.raw_text or trace.profile.plan_start_date != case.first_day:
        issues.append("输入原文或规划首日不符")
    first = trace.condition_changes[0].before_profile if trace.condition_changes else trace.profile
    if any(getattr(first, key) != getattr(case.profile, key) for key in case.profile.model_fields_set):
        issues.append("初始提交的结构化字段被改写")
    if trace.pending_clarification or any(e.type == "clarification_required" for e in trace.events):
        issues.append("评测不得发起人工澄清")
    if getattr(trace.final_plan, "reply_source", None) == "coordinator":
        issues.append("正式评测不允许总控直答")
    attempts = [s for s in trace.dispatch_logs if s.target_expert]
    targets = [s.target_expert for s in attempts]
    if tuple(targets[:3]) != EXPERT_ORDER:
        issues.append("首轮三位专家顺序不符或未完成")
    if mode == "round_robin":
        # 轮询只可略过已失败或达到修订上限的角色。干预后目标专家恢复可用。
        failed, cursor, counts = set(), 0, dict.fromkeys(EXPERT_ORDER, 0)
        for event in trace.events:
            if event.type == "condition_invalidated":
                failed.difference_update(event.payload.target_experts)
            if event.type != "dispatch_decision" or not event.payload.target_expert:
                continue
            target = event.payload.target_expert
            while EXPERT_ORDER[cursor] != target:
                skipped = EXPERT_ORDER[cursor]
                if skipped not in failed and counts[skipped] <= EngineLimits().max_revisions:
                    issues.append("固定轮询跳过仍可用的专家")
                    break
                cursor = (cursor + 1) % len(EXPERT_ORDER)
            cursor = (EXPERT_ORDER.index(target) + 1) % len(EXPERT_ORDER)
            counts[target] += 1
            recorded = trace.dispatch_logs[event.payload.step_index - 1]
            if recorded.result_artifact_id is None:
                failed.add(target)
            else:
                failed.discard(target)
    if len(targets) > EngineLimits().max_expert_calls or trace.round_count > EngineLimits().max_rounds:
        issues.append("调用或轮次超过上限")
    changes = [i for i, e in enumerate(trace.events) if e.type == "condition_invalidated"]
    if len(changes) != int(bool(case.intervention)) or len(trace.condition_changes) != len(changes):
        issues.append("条件干预次数不符")
    elif case.intervention:
        earlier = trace.events[:changes[0]]
        before = [e.payload.target_expert for e in earlier
                  if e.type == "dispatch_decision" and e.payload.target_expert]
        change = trace.condition_changes[0]
        patch = case.intervention.structured_patch
        if (tuple(before) != EXPERT_ORDER or any(e.type == "plan_updated" for e in earlier)
                or change.new_condition_text != case.intervention.new_condition_text
                or change.structured_patch != patch or (patch and any(
                    getattr(change.after_profile, k) != getattr(patch, k) for k in patch.model_fields_set))):
            issues.append("三位专家首轮返回后、修订及汇总前的干预不符")
    if len(records) != trace.total_token_usage.llm_calls or any(r.attempt != 1 for r in records):
        issues.append("模型账本与终版不一致或存在网络重试")
    return issues


def run_session(case, mode, manager, folder):
    """使用公共服务和真实注册表。仅传案例输入与补丁，检查表从不下发给模型。"""
    if mode not in MODES:
        raise ValueError("仅支持 dynamic 和 round_robin")
    service = EngineService(model_manager=manager, runner=InlineRunner(),
                            clock=lambda: date.fromisoformat(case.first_day), clarification_timeout=None,
                            coordinator=True, course_coordinator=True)
    started = service.start_chat(case.profile.model_copy(deep=True), mode=mode, eval_mode=True, use_memory=False,
                                 intervention=case.intervention.model_copy(deep=True) if case.intervention else None)
    sid = started.session_id
    alias = hashlib.sha256(sid.encode()).hexdigest()[:10]
    trace = service.get_trace(sid)
    state = service.store.get(sid)
    records = manager.records(sid)
    # 仅合成案例。会话以短标识与独立 HTTP 计量对齐，不保存模型请求、密钥或推理文本。
    _write(folder / "snapshot.json", json.loads(trace.model_dump_json().replace(sid, alias)))
    _write(folder / "ledger.json", [
        dict(at=r.created_at.isoformat(), model=r.model, attempt=r.attempt, latency_ms=r.latency_ms, ok=r.ok,
             error=r.error, prompt_tokens=r.prompt_tokens, completion_tokens=r.completion_tokens)
        for r in records
    ])
    issues = protocol_errors(trace, case, mode, records)
    try:
        audit = audit_snapshot(trace)["audit"]
        # 审计提示可能含产物、冲突等复合标识。和归档快照使用同一会话别名，保证可重放。
        audit = json.loads(json.dumps(audit, ensure_ascii=False).replace(sid, alias))
    except Exception as exc:
        # 审计异常保留为明确失败，不能吞掉另一组的运行机会。
        audit = {"passed": False, "failures": ["审计异常 " + type(exc).__name__], "unknowns": []}
    entry = state.entry_profile
    return dict(case_id=case.case_id, mode=mode, sid=alias, status=trace.status,
                source=getattr(trace.final_plan, "reply_source", None), protocol_errors=issues, audit=audit,
                roles=[s.target_expert for s in trace.dispatch_logs if s.target_expert],
                selected=(entry.get("team_scope") or {}).get("roles", []),
                writer_calls=entry.get("writer_calls", 0), failed_roles=sorted(state.progress.failed),
                degraded_roles=sorted(state.progress.degraded),
                calls=len(records), failed_calls=sum(not r.ok for r in records),
                usage=trace.total_token_usage.model_dump(mode="json"), elapsed_ms=trace.elapsed_ms)


def run_batch(folder: Path, *, case_number=None, resume=False, manager_factory=None):
    """一批只能用同一套版本、模型配置和预算。中断时不自动重发未知完成状态的请求。"""
    config = manifest()
    config["transport"] = "injected" if manager_factory is not None else "live"
    cases = get_cases()
    if case_number is not None and case_number not in range(1, len(cases) + 1):
        raise ValueError("未知案例")
    if folder.exists():
        if not resume or not (folder / "manifest.json").is_file():
            raise ValueError("此批次目录已存在，请换目录或显式续跑")
        if _read(folder / "manifest.json") != config:
            raise ValueError("代码、配置或运行方式已变，请建立独立批次")
    else:
        folder.mkdir(parents=True)
        _write(folder / "manifest.json", config)
    if manager_factory is None:
        selected = product_model()

        def manager_factory():
            return ModelCallManager(config_loader=selected.config, max_retries=0, timeout=120)
    outputs = []
    for i, case in enumerate(cases, 1):
        if case_number not in (None, i):
            continue
        parent = folder / case.case_id
        if not parent.exists():
            parent.mkdir()
            _write(parent / "case.json", case.model_dump(mode="json", exclude_unset=True))
        elif _read(parent / "case.json") != case.model_dump(mode="json", exclude_unset=True):
            raise ValueError("已归档的输入有变化，拒绝混合批次")
        # 交替组间顺序，避免一个策略总是先跑。每次都创建全新服务、注册表与内存状态。
        for mode in MODES if i % 2 else reversed(MODES):
            here = parent / mode
            result = here / "result.json"
            if here.exists():
                if not resume or not all((here / item).is_file() for item in (
                        "snapshot.json", "ledger.json", "result.json")):
                    raise ValueError("检测到未完成记录，保留现场，不自动重发")
                prior = _read(result)
                if prior["case_id"] != case.case_id or prior["mode"] != mode or prior["status"] not in {
                        "completed", "failed"}:
                    raise ValueError("配对标识或终态不符，不自动重发")
                outputs.append(prior)
                continue
            if source_digest() != config["source_sha256"]:
                raise ValueError("运行中代码有变化，请保留当前记录并另建批次")
            here.mkdir()
            print(datetime.now(timezone.utc).isoformat(), case.case_id, mode, "start", flush=True)
            manager = manager_factory()
            if not manager.extract_profile or manager.max_retries != 0 or manager.timeout != 120:
                raise ValueError("两组须采用相同的语义入口、120 秒超时和零网络重试")
            row = run_session(case, mode, manager, here)
            if source_digest() != config["source_sha256"]:
                row["protocol_errors"].append("运行期间代码有变化，禁止纳入同版对照")
            _write(result, row)
            print(case.case_id, mode, row["status"], row["calls"], row["source"], flush=True)
            outputs.append(row)
    return outputs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=int, choices=range(1, 5), help="仅执行指定案例的一对")
    parser.add_argument("--out", type=Path, help="新建的独立证据目录")
    parser.add_argument("--resume", action="store_true", help="同批续跑，跳过已有终态含失败")
    parser.add_argument("--live", action="store_true", help="明确发起真实模型请求")
    args = parser.parse_args(argv)
    if not args.live:
        print(json.dumps(manifest(), ensure_ascii=False, indent=2))
        print("仅预览。没有发出模型请求。")
        return 0
    if not args.out:
        parser.error("--live 需要指定 --out")
    os.environ.update(VITACOUNCIL_NATIVE_TOOLS_ENABLED="0", LANGSMITH_TRACING="false",
                      LANGCHAIN_TRACING_V2="false", LANGCHAIN_TRACING="false", OTEL_SDK_DISABLED="true")
    rows = run_batch(args.out, case_number=args.case, resume=args.resume)
    return int(any(r["status"] != "completed" or r["protocol_errors"] or not r["audit"]["passed"] for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
