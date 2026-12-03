"""Configuration loader and Pydantic validation for DeskPilot.

Uses Python 3.12 stdlib `tomllib` + `pydantic` v2 with clear Chinese operator guidance
when `config.toml` is missing or `owner_open_id` is in first-run pairing mode.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.toml"
EXAMPLE_CONFIG_PATH = REPO_ROOT / "config.example.toml"


class ConfigLoadError(RuntimeError):
    """Raised when config.toml is missing, malformed, or lacks required credentials."""


class FeishuConfig(BaseModel):
    app_id: str = ""
    app_secret: str = ""
    owner_open_id: str = ""
    domain: str = "https://open.feishu.cn"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("app_id", "app_secret", "owner_open_id", "domain", mode="before")
    @classmethod
    def _strip_str(cls, v: object) -> str:
        return str(v or "").strip()

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, v: object) -> str:
        return str(v or "INFO").strip().upper()

    @property
    def is_pairing_mode(self) -> bool:
        return not bool(self.owner_open_id)


class ASRConfig(BaseModel):
    model_size: str = "base"
    model_dir: str = "models/whisper"
    device: Literal["cpu"] = "cpu"
    compute_type: Literal["int8", "int8_float32", "float32"] = "int8"
    language: str = "zh"
    cpu_threads: int = Field(default=0, ge=0, le=64)
    beam_size: int = Field(default=5, ge=1, le=10)
    vad_filter: bool = False
    hf_endpoint: str = "https://hf-mirror.com"

    @field_validator("device", mode="before")
    @classmethod
    def _enforce_cpu_only(cls, v: object) -> str:
        val = str(v or "cpu").strip().lower()
        if val != "cpu":
            raise ValueError(
                f"asr.device='{val}' 被拒绝：DeskPilot 严格执行「零常驻 GPU 显存」原则，"
                "本地 ASR 必须固定为 device='cpu'（compute_type='int8'），确保 0 MB 显存占用。"
            )
        return "cpu"

    @field_validator("hf_endpoint", "model_size", "model_dir", "language", mode="before")
    @classmethod
    def _strip_fields(cls, v: object) -> str:
        return str(v or "").strip()

    def resolved_model_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        p = Path(self.model_dir)
        return p if p.is_absolute() else (base_dir / p)


class DeepSeekConfig(BaseModel):
    api_key: str = ""
    base_url: str = "https://api.deepseek.com"
    reasoner_model: str = "deepseek-v4-pro"
    chat_model: str = "deepseek-flash"
    flash_model: str = "deepseek-flash"
    vision_base_url: str = ""
    vision_api_key: str = ""
    timeout_seconds: float = Field(default=60.0, gt=1.0, le=300.0)

    @field_validator("api_key", "base_url", "vision_base_url", "vision_api_key", mode="before")
    @classmethod
    def _strip_fields(cls, v: object) -> str:
        return str(v or "").strip()

    @property
    def resolved_vision_base_url(self) -> str:
        return self.vision_base_url or self.base_url

    @property
    def resolved_vision_api_key(self) -> str:
        return self.vision_api_key or self.api_key


class AppsConfig(BaseModel):
    aliases: dict[str, str] = Field(default_factory=dict)


def normalize_agent_name(value: object) -> Literal["antigravity", "chatgpt_desktop"]:
    """Normalize agent aliases ('agy' -> 'antigravity', 'chatgpt'/'gpt' -> 'chatgpt_desktop')."""
    raw = str(value or "antigravity").strip().lower()
    if raw in ("antigravity", "agy", ""):
        return "antigravity"
    if raw in ("chatgpt_desktop", "chatgpt", "gpt", "chatgpt-desktop", "codex"):
        return "chatgpt_desktop"
    raise ValueError(
        f"不支持的 default_agent='{value}'（仅允许 'antigravity' 或 'chatgpt_desktop'）。"
    )


def normalize_permission_mode(value: object) -> Literal["strict", "auto_approve", "full_access"]:
    """Normalize permission mode aliases ('严格护栏' -> 'strict', '智能免批' -> 'auto_approve', '完全访问' -> 'full_access')."""
    raw = str(value or "strict").strip().lower()
    if raw in ("strict", "", "严格护栏", "严格", "护栏"):
        return "strict"
    if raw in ("auto_approve", "auto", "smart", "智能免批", "免批"):
        return "auto_approve"
    if raw in ("full_access", "full", "all", "完全访问", "全权限", "自由模式"):
        return "full_access"
    raise ValueError(
        f"不支持的 permission_mode='{value}'（仅允许 'strict'、'auto_approve' 或 'full_access'）。"
    )


class AgentConfig(BaseModel):
    default_agent: Literal["antigravity", "chatgpt_desktop"] = "antigravity"
    permission_mode: Literal["strict", "auto_approve", "full_access"] = "strict"

    @field_validator("default_agent", mode="before")
    @classmethod
    def _normalize_default_agent(cls, v: object) -> Literal["antigravity", "chatgpt_desktop"]:
        return normalize_agent_name(v)

    @field_validator("permission_mode", mode="before")
    @classmethod
    def _normalize_permission_mode(cls, v: object) -> Literal["strict", "auto_approve", "full_access"]:
        return normalize_permission_mode(v)


class SchedulerConfig(BaseModel):
    max_bg_concurrency: int = Field(default=4, ge=1, le=16)
    max_stage_steps: int = Field(default=10, ge=1, le=50)


class PathsConfig(BaseModel):
    output_dir: str = "outputs"
    jobs_dir: str = "outputs/_blackboard_runs"
    logs_dir: str = "logs"

    @field_validator("output_dir", "jobs_dir", "logs_dir", mode="before")
    @classmethod
    def _strip_path_fields(cls, v: object) -> str:
        return str(v or "").strip()

    def resolved_output_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        raw = self.output_dir.strip() or "outputs"
        p = Path(raw)
        return p if p.is_absolute() else (base_dir / p)

    def resolved_deliverables_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        return self.resolved_output_dir(base_dir) / "deliverables"

    def resolved_antigravity_tasks_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        return self.resolved_output_dir(base_dir) / "antigravity_tasks"

    def resolved_captures_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        return self.resolved_output_dir(base_dir) / "captures"

    def resolved_jobs_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        raw = self.jobs_dir.strip()
        if not raw or raw == "jobs":
            return self.resolved_output_dir(base_dir) / "_blackboard_runs"
        p = Path(raw)
        return p if p.is_absolute() else (base_dir / p)

    def resolved_logs_dir(self, base_dir: Path = REPO_ROOT) -> Path:
        raw = self.logs_dir.strip() or "logs"
        p = Path(raw)
        return p if p.is_absolute() else (base_dir / p)

    def ensure_output_dirs(self, base_dir: Path = REPO_ROOT) -> Path:
        out_root = self.resolved_output_dir(base_dir)
        for d in (
            out_root,
            self.resolved_deliverables_dir(base_dir),
            self.resolved_antigravity_tasks_dir(base_dir),
            self.resolved_captures_dir(base_dir),
            out_root / "_blackboard_runs",
            self.resolved_jobs_dir(base_dir),
        ):
            d.mkdir(parents=True, exist_ok=True)
        return out_root


class DeskPilotConfig(BaseModel):
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)
    asr: ASRConfig = Field(default_factory=ASRConfig)
    deepseek: DeepSeekConfig = Field(default_factory=DeepSeekConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    apps: AppsConfig = Field(default_factory=AppsConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)

    @property
    def is_pairing_mode(self) -> bool:
        return self.feishu.is_pairing_mode

    def validate_feishu_credentials(self) -> None:
        missing: list[str] = []
        if not self.feishu.app_id:
            missing.append("feishu.app_id")
        if not self.feishu.app_secret:
            missing.append("feishu.app_secret")
        if missing:
            raise ConfigLoadError(
                "飞书网关凭据未配置（缺少：" + "、".join(missing) + "）。\n"
                "请在 E:\\deskpilot\\config.toml 的 [feishu] 节点填入飞书开放平台自建应用的 "
                "App ID 与 App Secret（可参考 config.example.toml）。\n"
                "提示：首次运行时 owner_open_id 可留空，发一条消息给机器人即可在控制台获取你的 open_id。"
            )

    def validate_deepseek_credentials(self) -> None:
        if not self.deepseek.api_key:
            raise ConfigLoadError(
                "DeepSeek API Key 未配置（缺少 deepseek.api_key）。\n"
                "请在 E:\\deskpilot\\config.toml 的 [deepseek] 节点填入你的 API Key，"
                "或设置环境变量 DEEPSEEK_API_KEY。"
            )


def format_missing_config_guide(config_path: Path) -> str:
    return (
        f"未找到配置文件：{config_path}\n"
        "请按以下步骤完成初始化：\n"
        f"  1. 将模板 {EXAMPLE_CONFIG_PATH} 复制为 {config_path}\n"
        "  2. 在 [feishu] 中填入飞书自建应用的 app_id 与 app_secret\n"
        "  3. 首次运行可将 owner_open_id 留空，给机器人发一条消息，系统会打印你的 open_id 供配对\n"
        "  4. 在 [deepseek] 中填入 api_key（Phase 3/4 任务规划需要）\n"
        "注意：config.toml 已加入 .gitignore，切勿手动强制提交密钥到 Git。"
    )


def format_pairing_mode_notice(sender_open_id: str, config_path: Path = DEFAULT_CONFIG_PATH) -> str:
    return (
        "\n"
        + "=" * 68 + "\n"
        + "  [DeskPilot 首次配对只读模式] 拦截到待绑定发送者消息\n"
        + f"  发送者 open_id : {sender_open_id}\n"
        + "  当前状态       : 已拒绝执行一切桌面操控指令（安全白名单尚未绑定）\n"
        + f"  绑定方式       : 请将上面这串 open_id 填入 {config_path} 的\n"
        + f'                   [feishu] -> owner_open_id = "{sender_open_id}"\n'
        + "                   保存后重启 DeskPilot 即可解锁远程控制。\n"
        + "=" * 68
    )


def _apply_env_overrides(raw: dict) -> dict:
    feishu = dict(raw.get("feishu", {}))
    if os.environ.get("FEISHU_APP_ID"):
        feishu["app_id"] = os.environ["FEISHU_APP_ID"]
    if os.environ.get("FEISHU_APP_SECRET"):
        feishu["app_secret"] = os.environ["FEISHU_APP_SECRET"]
    if os.environ.get("FEISHU_OWNER_OPEN_ID"):
        feishu["owner_open_id"] = os.environ["FEISHU_OWNER_OPEN_ID"]
    raw["feishu"] = feishu

    asr = dict(raw.get("asr", {}))
    if os.environ.get("HF_ENDPOINT"):
        asr["hf_endpoint"] = os.environ["HF_ENDPOINT"]
    raw["asr"] = asr

    deepseek = dict(raw.get("deepseek", {}))
    if os.environ.get("DEEPSEEK_API_KEY"):
        deepseek["api_key"] = os.environ["DEEPSEEK_API_KEY"]
    if os.environ.get("DEEPSEEK_VISION_BASE_URL"):
        deepseek["vision_base_url"] = os.environ["DEEPSEEK_VISION_BASE_URL"]
    if os.environ.get("DEEPSEEK_VISION_API_KEY"):
        deepseek["vision_api_key"] = os.environ["DEEPSEEK_VISION_API_KEY"]
    raw["deepseek"] = deepseek

    # Support flat `[apps]` table entries as aliases if user wrote `key = "val"` directly
    if isinstance(raw.get("apps"), dict) and "aliases" not in raw["apps"]:
        raw["apps"] = {"aliases": {str(k): str(v) for k, v in raw["apps"].items()}}

    return raw


def load_config(config_path: str | Path | None = None, *, allow_missing_defaults: bool = False) -> DeskPilotConfig:
    """Load and validate DeskPilot configuration from TOML + environment overrides."""
    path = Path(config_path) if config_path else Path(os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH))

    if not path.is_file():
        if allow_missing_defaults:
            raw = _apply_env_overrides({})
            return DeskPilotConfig.model_validate(raw)
        raise ConfigLoadError(format_missing_config_guide(path))

    try:
        with path.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigLoadError(f"配置文件 TOML 语法错误（{path}）：{exc}") from exc

    raw = _apply_env_overrides(raw)
    try:
        return DeskPilotConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigLoadError(f"配置项校验失败（{path}）：\n{exc}") from exc


def _toml_escape_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def update_deepseek_models(
    config_path: str | Path | None = None,
    *,
    reasoner_model: str | None = None,
    chat_model: str | None = None,
    flash_model: str | None = None,
) -> Path:
    """Safely update only `[deepseek]` model fields in TOML without touching comments or secrets."""
    path = Path(config_path) if config_path else Path(os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH))
    if not path.is_file():
        raise ConfigLoadError(format_missing_config_guide(path))

    updates: dict[str, str] = {}
    for key, val in (
        ("reasoner_model", reasoner_model),
        ("chat_model", chat_model),
        ("flash_model", flash_model),
    ):
        if val is not None:
            cleaned = str(val).strip()
            if cleaned:
                updates[key] = cleaned

    if not updates:
        return path

    original_text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in original_text else "\n"
    lines = original_text.splitlines()

    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    ds_start = -1
    ds_end = len(lines)
    for idx, line in enumerate(lines):
        m = section_re.match(line)
        if not m:
            continue
        sec_name = m.group(1).strip()
        if sec_name == "deepseek":
            ds_start = idx
        elif ds_start != -1:
            ds_end = idx
            break

    if ds_start == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[deepseek]")
        for k, v in updates.items():
            lines.append(f'{k} = "{_toml_escape_str(v)}"')
    else:
        remaining = dict(updates)
        for idx in range(ds_start + 1, ds_end):
            line = lines[idx]
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            for k in list(remaining.keys()):
                m_kv = re.match(
                    rf'^(\s*{re.escape(k)}\s*=\s*)(?:"[^"]*"|\'[^\']*\'|[^#\s]+)(\s*(?:#.*)?)$',
                    line,
                )
                if m_kv:
                    lines[idx] = f'{m_kv.group(1)}"{_toml_escape_str(remaining.pop(k))}"{m_kv.group(2)}'
                    break
        if remaining:
            insert_at = ds_end
            while insert_at > ds_start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            for k, v in remaining.items():
                lines.insert(insert_at, f'{k} = "{_toml_escape_str(v)}"')
                insert_at += 1

    updated_text = newline.join(lines) + (newline if original_text.endswith(("\n", "\r")) else "")
    # Validate TOML syntax strictly before overwriting disk file
    tomllib.loads(updated_text)
    path.write_text(updated_text, encoding="utf-8")
    return path


def update_default_agent(
    config_path: str | Path | None = None,
    default_agent: str = "antigravity",
) -> Path:
    """Safely update only `[agent] -> default_agent` in TOML without touching comments or secrets."""
    path = Path(config_path) if config_path else Path(os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH))
    if not path.is_file():
        raise ConfigLoadError(format_missing_config_guide(path))

    canonical = normalize_agent_name(default_agent)
    original_text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in original_text else "\n"
    lines = original_text.splitlines()

    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    sec_start = -1
    sec_end = len(lines)
    for idx, line in enumerate(lines):
        m = section_re.match(line)
        if not m:
            continue
        sec_name = m.group(1).strip()
        if sec_name == "agent":
            sec_start = idx
        elif sec_start != -1:
            sec_end = idx
            break

    if sec_start == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[agent]")
        lines.append(f'default_agent = "{canonical}"')
    else:
        replaced = False
        for idx in range(sec_start + 1, sec_end):
            line = lines[idx]
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            m_kv = re.match(
                r'^(\s*default_agent\s*=\s*)(?:"[^"]*"|\'[^\']*\'|[^#\s]+)(\s*(?:#.*)?)$',
                line,
            )
            if m_kv:
                lines[idx] = f'{m_kv.group(1)}"{canonical}"{m_kv.group(2)}'
                replaced = True
                break
        if not replaced:
            insert_at = sec_end
            while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, f'default_agent = "{canonical}"')

    updated_text = newline.join(lines) + (newline if original_text.endswith(("\n", "\r")) else "")
    tomllib.loads(updated_text)
    path.write_text(updated_text, encoding="utf-8")
    return path


def update_permission_mode(
    mode: str = "strict",
    config_path: str | Path | None = None,
) -> Path:
    """Safely update only `[agent] -> permission_mode` in TOML without touching comments or secrets."""
    path = Path(config_path) if config_path else Path(os.environ.get("DESKPILOT_CONFIG", DEFAULT_CONFIG_PATH))
    if not path.is_file():
        raise ConfigLoadError(format_missing_config_guide(path))

    canonical = normalize_permission_mode(mode)
    original_text = path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in original_text else "\n"
    lines = original_text.splitlines()

    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    sec_start = -1
    sec_end = len(lines)
    for idx, line in enumerate(lines):
        m = section_re.match(line)
        if not m:
            continue
        sec_name = m.group(1).strip()
        if sec_name == "agent":
            sec_start = idx
        elif sec_start != -1:
            sec_end = idx
            break

    if sec_start == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[agent]")
        lines.append(f'permission_mode = "{canonical}"')
    else:
        replaced = False
        for idx in range(sec_start + 1, sec_end):
            line = lines[idx]
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            m_kv = re.match(
                r'^(\s*permission_mode\s*=\s*)(?:"[^"]*"|\'[^\']*\'|[^#\s]+)(\s*(?:#.*)?)$',
                line,
            )
            if m_kv:
                lines[idx] = f'{m_kv.group(1)}"{canonical}"{m_kv.group(2)}'
                replaced = True
                break
        if not replaced:
            insert_at = sec_end
            while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, f'permission_mode = "{canonical}"')

    updated_text = newline.join(lines) + (newline if original_text.endswith(("\n", "\r")) else "")
    tomllib.loads(updated_text)
    path.write_text(updated_text, encoding="utf-8")
    return path
