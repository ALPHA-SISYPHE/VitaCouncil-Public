"""配置仅在受控进程作用域中生效，不暴露凭证。"""

import os

import pytest

from core.model_client import MODEL_ENV
from scripts.medical_model_probe import temporary_configuration


def test_authorized_key_file_configuration_restores_environment_on_failure(monkeypatch, tmp_path, capsys):
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "credential.txt"
    path.write_text("synthetic_test_credential_only", encoding="utf-8")
    with pytest.raises(RuntimeError):
        with temporary_configuration(path):
            assert os.environ["OPENAI_API_KEY"] == "synthetic_test_credential_only"
            assert os.environ["OPENAI_MODEL"] == "ecnu-plus"
            raise RuntimeError("stop")
    assert all(name not in os.environ for name in MODEL_ENV)
    assert "synthetic_test_credential_only" not in capsys.readouterr().out


def test_temporary_configuration_preserves_explicit_existing_settings(monkeypatch, tmp_path):
    previous = dict(OPENAI_API_KEY="previous_synthetic_credential", OPENAI_BASE_URL="https://example.test/v1",
                    OPENAI_MODEL="explicit-model")
    for name, value in previous.items():
        monkeypatch.setenv(name, value)
    path = tmp_path / "credential.txt"
    path.write_text("OPENAI_API_KEY='replacement_synthetic_credential'", encoding="utf-8")
    with temporary_configuration(path):
        assert os.environ["OPENAI_MODEL"] == "explicit-model"
        assert os.environ["OPENAI_API_KEY"] == "replacement_synthetic_credential"
    assert {name: os.environ[name] for name in MODEL_ENV} == previous


def test_ambiguous_credential_file_is_rejected_without_exposing_content(monkeypatch, tmp_path):
    for name in MODEL_ENV:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "credential.txt"
    path.write_text("synthetic_credential_first\nsynthetic_credential_second", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        with temporary_configuration(path):
            pytest.fail("ambiguous configuration must be refused")
    assert "synthetic_credential" not in str(error.value)
    assert all(name not in os.environ for name in MODEL_ENV)
