"""通过A的公共入口检查学校模型，密钥文件仅在操作者明确指定时读取。"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from core.model_client import (MODEL_ENV, ModelCallManager, ModelConfig, call_model,
                               current_session_id, install_manager)

BASE_URL = "https://chat.ecnu.edu.cn/open/api/v1"


@contextmanager
def temporary_configuration(key_file: Path | None = None):
    """只在已授权的当前进程设置配置，不向父进程或持久环境写入。"""
    previous = {name: os.environ.get(name) for name in MODEL_ENV}
    key = None
    lines = []
    try:
        if key_file is not None:
            if key_file.stat().st_size > 16384:
                raise ValueError("密钥文件格式无法安全识别")
            lines = [line.strip() for line in key_file.read_text(encoding="utf-8-sig").splitlines()
                     if line.strip() and not line.lstrip().startswith("#")]
            if len(lines) != 1:
                raise ValueError("密钥文件须为单行密钥或单行OPENAI_API_KEY赋值")
            key = re.sub(r"^(?:\$env:)?OPENAI_API_KEY\s*=\s*", "", lines[0], flags=re.I).strip("\"'")
            if not re.fullmatch(r"[A-Za-z0-9._\-]{16,}", key):
                raise ValueError("密钥文件格式无法安全识别")
            os.environ["OPENAI_API_KEY"] = key
        os.environ.setdefault("OPENAI_BASE_URL", BASE_URL)
        os.environ.setdefault("OPENAI_MODEL", "ecnu-plus")
        ModelConfig.from_env()
        yield
    finally:
        key = None
        lines.clear()
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class RecordingManager(ModelCallManager):
    """仅为合成验收保存语义输出，网络、重试和计量仍全部由A处理。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.semantic_responses = []
        self.request_records = []

    def call(self, messages, *, max_retries=None):
        scope = current_session_id.get()
        start = len(self.records(scope))
        try:
            response = super().call(messages, max_retries=max_retries)
            self.semantic_responses.append(response)
            return response
        finally:
            self.request_records.extend({**asdict(item), "created_at": item.created_at.isoformat()}
                                        for item in self.records(scope, since=start))


def probe(output: Path) -> int:
    config = ModelConfig.from_env()
    manager = RecordingManager(max_retries=0, timeout=30)
    messages = [{"role": "system", "content": "只输出JSON对象，不要Markdown。"},
                {"role": "user", "content": '这是无隐私连通测试。请返回 {"ok":true,"message":"学校模型连通成功"}'}]
    record = dict(recorded_at=datetime.now(timezone.utc).isoformat(), model=config.model,
                  base_url=config.base_url, input=messages, mode="real_model_probe")
    started = time.perf_counter()
    try:
        with install_manager(manager), manager.activate("medical_connection_probe"):
            reply = call_model(messages)
        record["response"] = reply
        parsed = json.loads(reply.strip())
        checks = dict(nonempty=bool(reply.strip()), valid_json=isinstance(parsed, dict),
                      expected_status=parsed.get("ok") is True,
                      chinese_reply=bool(re.search(r"[\u4e00-\u9fff]", str(parsed.get("message", "")))))
        record.update(checks=checks, passed=all(checks.values()))
    except Exception as exc:
        record.update(passed=False, error_type=type(exc).__name__)
    record["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    record["calls"] = [{**asdict(item), "created_at": item.created_at.isoformat()}
                       for item in manager.records("medical_connection_probe")]
    record["usage"] = manager.summarize("medical_connection_probe").model_dump(mode="json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: record[key] for key in ("model", "passed", "elapsed_seconds", "usage")}, ensure_ascii=False))
    return 0 if record["passed"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, help="仅在获得文件读取授权后使用，不显示或保存密钥")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with temporary_configuration(args.key_file):
            return probe(args.output)
    except Exception as exc:
        print(f"配置或测试未完成（{type(exc).__name__}），未输出底层异常正文。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
