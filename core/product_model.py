"""Local workbench settings. Select a whole provider, never mix per-field overrides."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from core.model_client import ModelConfig, ModelConfigError

ROOT = Path(__file__).resolve().parents[1]
NC_MODEL = "gpt-6.3-astra"
EFFORT_LABELS = {"low": "低", "medium": "中等", "high": "高"}


class CredentialError(ModelConfigError):
    """Safe, public diagnostic for the selected profile. Contains no paths or file content."""

    def __init__(self, provider: str):
        self.label = "NC" if provider == "nc" else "ECNU-MAX"
        super().__init__(f"{self.label} 凭据未配置或格式无效，请检查本机密钥文件。")


@dataclass(frozen=True)
class ProductModel:
    provider: str
    model: str
    base_url: str
    port: int
    key_files: tuple[Path, ...]
    reasoning_effort: str | None = None

    def config(self) -> ModelConfig:
        """Read only the selected provider's file. Never export its value to the environment."""
        try:
            path = next(p for p in self.key_files if p.is_file())
            if path.stat().st_size > 16384:
                raise ValueError
            lines = [s.strip() for s in path.read_text(encoding="utf-8-sig").splitlines()
                     if s.strip() and not s.lstrip().startswith("#")]
            line, = lines
            key = re.sub(r"^(?:\$env:)?(?:OPENAI_API_KEY|NC_API_KEY)\s*=\s*", "", line,
                         flags=re.I).strip("\"'")
            if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,}", key):
                raise ValueError
        except (StopIteration, OSError, ValueError):
            raise CredentialError(self.provider) from None
        return ModelConfig(key, self.base_url, self.model, reasoning_effort=self.reasoning_effort,
                           protocol="responses" if self.provider == "nc" else "chat")


def product_model() -> ProductModel:
    try:
        settings = tomllib.loads((ROOT / "model.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ModelConfigError("无法读取 model.toml，请检查文件和 TOML 格式。") from None
    if set(settings) - {"provider", "reasoning_effort", "ports"}:
        raise ModelConfigError("model.toml 只支持 provider、reasoning_effort 和 ports。")
    ports = settings.get("ports", {"nc": 8052, "ecnu": 8152})
    if (not isinstance(ports, dict) or set(ports) != {"nc", "ecnu"}
            or any(type(p) is not int or not 1024 <= p <= 65535 for p in ports.values())
            or ports["nc"] == ports["ecnu"]):
        raise ModelConfigError("两个模型需要分别设置不同的本地端口。")
    desktop = Path.home() / "Desktop"
    if settings.get("provider") == "nc":
        effort = settings.get("reasoning_effort", "medium")
        if not isinstance(effort, str) or effort not in EFFORT_LABELS:
            raise ModelConfigError("NC 推理档只能是 low、medium 或 high。")
        return ProductModel("nc", NC_MODEL, "https://ncncapi.top/v1", ports["nc"],
                            (desktop / "NCAPIkey.txt",), effort)
    if settings.get("provider") == "ecnu":
        return ProductModel("ecnu", "ecnu-max", "https://chat.ecnu.edu.cn/open/api/v1", ports["ecnu"],
                            (ROOT / "APIkey.txt",))
    raise ModelConfigError('model.toml 中 provider 须为 "nc" 或 "ecnu"。')


if __name__ == "__main__":
    try:
        profile = product_model()
    except ModelConfigError as exc:
        raise SystemExit(str(exc)) from None
    print(profile.port, profile.provider)
