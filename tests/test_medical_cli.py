"""单兵CLI的交互、显示、隔离和隐私行为。"""

import importlib
from datetime import date

import pytest


def cli_module():
    return importlib.import_module("examples.medical_cli")


def test_cli_switches_experts_and_never_writes_health_input(monkeypatch, tmp_path):
    cli = cli_module()
    monkeypatch.chdir(tmp_path)
    inputs = iter(["1", "我今年30岁，左膝疼但没有肿胀。", "/json", "/details",
                   "/switch", "2", "我对鸡蛋过敏，每天预算只有5元，只能吃食堂。", "/quit"])
    output = []
    assert cli.main(["--task", "--offline"], input_fn=lambda _: next(inputs), output_fn=output.append) == 0
    text = "\n".join(output)
    assert "离线规则" in text and "真实模型成功" not in text
    assert "风险标记" not in text and "语义核验完成" not in text
    # 普通营养信息并未请求整周配餐，不应把空周计划当作用户交付。
    assert "七天餐单明细" not in text
    assert "完整 JSON" in text and "详细依据" in text
    assert not list(tmp_path.iterdir())


def test_cli_each_input_is_independent_and_only_selected_expert_runs(monkeypatch):
    cli = cli_module()
    seen = []
    real = cli.run_case

    def run(expert_id, raw_text, **kwargs):
        result = real(expert_id, raw_text, **kwargs)
        seen.append(result)
        return result

    monkeypatch.setattr(cli, "run_case", run)
    inputs = iter(["1", "我左膝疼。", "我没有膝盖疼。", "/quit"])
    assert cli.main(["--task", "--offline"], input_fn=lambda _: next(inputs), output_fn=lambda _: None) == 0
    assert len(seen) == 2
    assert all(item.result.artifact_version == 1 and item.result.revised_from is None for item in seen)
    assert seen[0].result.artifact_id != seen[1].result.artifact_id
    assert all(item.result.expert_id == "risk_auditor" for item in seen)


def test_cli_missing_configuration_and_safe_eof(monkeypatch):
    cli = cli_module()
    for key in cli.MODEL_ENV:
        monkeypatch.delenv(key, raising=False)
    output = []

    def end(_):
        raise EOFError

    assert cli.main([], input_fn=end, output_fn=output.append) == 0
    text = "\n".join(output)
    assert "OPENAI_API_KEY" in text and "/configure" in text
    assert "不保存" in text


@pytest.mark.parametrize("error", [KeyboardInterrupt, EOFError])
def test_cli_safe_interrupt(error):
    cli = cli_module()

    def stop(_):
        raise error

    assert cli.main(["--offline"], input_fn=stop, output_fn=lambda _: None) == 0


def test_cli_exception_does_not_echo_sensitive_error(monkeypatch):
    cli = cli_module()

    def fail(*args, **kwargs):
        raise RuntimeError("credential_private_marker")

    monkeypatch.setattr(cli, "run_case", fail)
    inputs = iter(["1", "我左膝疼", "/quit"])
    output = []
    assert cli.main(["--task", "--offline"], input_fn=lambda _: next(inputs), output_fn=output.append) == 0
    assert "credential_private_marker" not in "\n".join(output)
    assert "未完成" in "\n".join(output)


def test_configure_uses_hidden_input_and_does_not_print_key(monkeypatch):
    cli = cli_module()
    for key in cli.MODEL_ENV:
        monkeypatch.delenv(key, raising=False)
    output = []
    values = iter(["https://api.example.test/v1", "ecnu-plus"])
    cli.configure(input_fn=lambda _: next(values), output_fn=output.append,
                  secret_fn=lambda _: "local_private_marker")
    assert cli.os.environ["OPENAI_API_KEY"] == "local_private_marker"
    assert "local_private_marker" not in "\n".join(output)
    assert "ecnu-plus" not in "\n".join(output)


def test_task_cli_hides_audit_details_until_requested():
    from dataclasses import replace

    cli = cli_module()
    run = cli.run_case("risk_auditor", "我左膝疼", offline=True)
    marker = "audit_private_model_marker"
    run = replace(run, model=marker, call_records=[{"model": marker, "prompt_tokens": 123}])
    public_output = []
    cli.render(run, public_output.append)
    rendered = "\n".join(public_output)
    assert marker not in rendered
    assert "Token" not in rendered
    assert "source_ref" not in rendered and "USER_INPUT [" not in rendered

    audit_output = []
    cli.render_details(run, audit_output.append)
    audit = "\n".join(audit_output)
    assert marker in audit
    assert "prompt_tokens" in audit


def test_tool_response_status_reports_injected_transport_without_claiming_live_model():
    from core.model_client import ModelCallManager
    from tests.test_medical_experts import ScriptedClient

    cli = cli_module()
    client = ScriptedClient([{"tool": "validate_health_observations", "arguments": {
        "observations": [{"domain": "knee", "quote": "我左膝疼", "subject": "self",
                          "polarity": "present", "timing": "current"}]}}, "可结合症状变化进一步评估。"])
    result = cli.run_case("risk_auditor", "我左膝疼", manager=ModelCallManager(client, max_retries=0),
                          today=date(2026, 12, 15), model_label="test substitute")
    assert result.successful_requests == 2 and result.elapsed_seconds >= 0
    assert result.result.token_usage.llm_calls == 2
    # 注入的语义替身由调用者明确标记，CLI不得把它说成真实模型。
    assert "替身" in result.mode


@pytest.mark.parametrize("caller_model", [None, "caller-selected-model"])
def test_configure_defaults_to_max_and_preserves_existing_caller_model(monkeypatch, caller_model):
    cli = cli_module()
    for key in cli.MODEL_ENV:
        monkeypatch.delenv(key, raising=False)
    if caller_model:
        monkeypatch.setenv("OPENAI_MODEL", caller_model)
    prompts = []
    def blank(prompt):
        prompts.append(prompt)
        return ""
    cli.configure(input_fn=blank, output_fn=lambda _: None, secret_fn=lambda _: "synthetic-private-key")
    expected = caller_model or "ecnu-max"
    assert cli.os.environ["OPENAI_MODEL"] == expected
    assert any(expected in prompt for prompt in prompts)
