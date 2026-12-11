"""Cobalt configuration: .env files, providers and settings."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import httpx
from dotenv import load_dotenv

HOME_DIR = Path(os.environ.get("COBALT_HOME") or (Path.home() / ".cobalt")).expanduser()
HISTORY_FILE = HOME_DIR / "history"
STATE_FILE = HOME_DIR / "state.json"
SOURCE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OLLAMA_HOST = "http://localhost:11434"


class ConfigError(Exception):
    """Configuration error shown to the user as is."""


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    label: str
    base_url: Optional[str]
    key_envs: Tuple[str, ...]
    default_model: str
    model_env: Optional[str] = None
    base_url_env: Optional[str] = None


PROVIDERS: Dict[str, ProviderPreset] = {
    "ollama": ProviderPreset(
        "ollama", "Ollama (local)", None, (), "", model_env="OLLAMA_MODEL"
    ),
    "openai": ProviderPreset(
        "openai", "OpenAI", "https://api.openai.com/v1", ("OPENAI_API_KEY",),
        "gpt-4o-mini", model_env="OPENAI_MODEL", base_url_env="OPENAI_BASE_URL",
    ),
    "groq": ProviderPreset(
        "groq", "Groq", "https://api.groq.com/openai/v1", ("GROQ_API_KEY",),
        "llama-3.3-70b-versatile", model_env="GROQ_MODEL",
    ),
    "gemini": ProviderPreset(
        "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/",
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "gemini-2.5-flash", model_env="GEMINI_MODEL",
    ),
    "openrouter": ProviderPreset(
        "openrouter", "OpenRouter", "https://openrouter.ai/api/v1", ("OPENROUTER_API_KEY",),
        "openai/gpt-4o-mini", model_env="OPENROUTER_MODEL",
    ),
    "deepseek": ProviderPreset(
        "deepseek", "DeepSeek", "https://api.deepseek.com/v1", ("DEEPSEEK_API_KEY",),
        "deepseek-chat", model_env="DEEPSEEK_MODEL",
    ),
    "custom": ProviderPreset(
        "custom", "OpenAI-compatible endpoint", None, ("CUSTOM_API_KEY",), "",
        model_env="CUSTOM_MODEL", base_url_env="CUSTOM_BASE_URL",
    ),
}

PROVIDER_ALIASES = {"google": "gemini", "local": "ollama", "or": "openrouter", "oai": "openai"}

# Order in which a provider with an API key is auto-detected when none was chosen.
AUTODETECT_ORDER = ("groq", "gemini", "openrouter", "deepseek", "openai")


# ───────────────────────── environment helpers ─────────────────────────

def env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def env_int(name: str, default: int) -> int:
    raw = env_str(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = env_str(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def env_bool(name: str, default: bool = False) -> bool:
    raw = env_str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "y", "si", "sí", "on")


def load_env_files() -> List[Path]:
    """Load the .env files in priority order (the first one that defines a variable wins).

    1. `.env` in the current folder (per-project configuration)
    2. `~/.cobalt/.env` (global configuration, created on first run)
    3. `.env` next to the source code (handy for editable installs)

    Variables already set in the system environment are never overwritten.
    """
    candidates = [Path.cwd() / ".env", HOME_DIR / ".env", SOURCE_ROOT / ".env"]
    loaded: List[Path] = []
    seen: Set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        load_dotenv(resolved, override=False)
        loaded.append(resolved)
    return loaded


def secret_like(names: Iterable[str]) -> Set[str]:
    """Keep the variable names that look like secrets (API keys, tokens)."""
    markers = ("KEY", "TOKEN", "SECRET", "PASSWORD")
    return {n for n in names if any(m in n.upper() for m in markers)}


# ───────────────────────── reasoning effort ─────────────────────────

EFFORT_LEVELS = ("auto", "none", "low", "medium", "high", "xhigh")
EFFORT_DESCRIPTIONS = {
    "auto": "the model's own default",
    "none": "no extra thinking · fastest, fewest tokens",
    "low": "a little thinking",
    "medium": "balanced",
    "high": "thinks hard · slower, more tokens",
    "xhigh": "maximum thinking · only some models (falls back to high)",
}
EFFORT_ALIASES = {
    "default": "auto", "off": "none", "0": "none", "min": "low", "minimal": "low",
    "med": "medium", "mid": "medium", "max": "xhigh", "maximum": "xhigh", "extra": "xhigh",
    # Spanish
    "ninguno": "none", "apagado": "none", "bajo": "low", "medio": "medium", "alto": "high", "maximo": "xhigh",
    "máximo": "xhigh",
}


def normalize_effort(value: str) -> str:
    key = (value or "").strip().lower()
    key = EFFORT_ALIASES.get(key, key)
    if key not in EFFORT_LEVELS:
        raise ConfigError(f"Unknown effort: '{value}'. Options: {', '.join(EFFORT_LEVELS)}")
    return key


# ───────────────────────── saved choice (/model, /provider, /effort) ─────────────────────────

def _load_state() -> Dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update_state(**values: str) -> None:
    data = _load_state()
    data.update(values)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_name(f"{STATE_FILE.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, STATE_FILE)


def load_saved_choice() -> Tuple[str, str]:
    """Provider and model picked last time with /model or /provider ("" when there is none)."""
    data = _load_state()
    provider = str(data.get("provider") or "").strip().lower()
    model = str(data.get("model") or "").strip()
    if provider not in PROVIDERS:
        return "", ""
    return provider, model


def save_choice(provider: str, model: str) -> None:
    """Remember the provider and model as the default for the next sessions."""
    _update_state(provider=provider, model=model)


def load_saved_effort() -> str:
    """Effort picked last time with /effort ("auto" when there is none or it is invalid)."""
    try:
        return normalize_effort(str(_load_state().get("effort") or "auto"))
    except ConfigError:
        return "auto"


def save_effort(effort: str) -> None:
    _update_state(effort=effort)


def effort_from_env() -> str:
    """COBALT_EFFORT from the .env, or the effort picked last time with /effort."""
    configured = env_str("COBALT_EFFORT")
    if configured:
        try:
            return normalize_effort(configured)
        except ConfigError as error:
            raise ConfigError(f"COBALT_EFFORT in your .env: {error}") from error
    return load_saved_effort()


def env_model_override(provider: str) -> str:
    """Name of the .env variable that fixes the model for this provider, if one is set."""
    preset = PROVIDERS[provider]
    if preset.model_env and env_str(preset.model_env):
        return preset.model_env
    default_provider = PROVIDER_ALIASES.get(env_str("COBALT_PROVIDER").lower(), env_str("COBALT_PROVIDER").lower())
    if env_str("COBALT_MODEL") and (not default_provider or default_provider == provider):
        return "COBALT_MODEL"
    return ""


# ───────────────────────── providers ─────────────────────────

def normalize_provider(name: str) -> str:
    key = (name or "").strip().lower()
    key = PROVIDER_ALIASES.get(key, key)
    if key not in PROVIDERS:
        raise ConfigError(
            f"Unknown provider: '{name}'. Options: {', '.join(PROVIDERS)}"
        )
    return key


def api_key_for(provider: str) -> Optional[str]:
    for env_name in PROVIDERS[provider].key_envs:
        value = env_str(env_name)
        if value:
            return value
    return None


def base_url_for(provider: str) -> Optional[str]:
    preset = PROVIDERS[provider]
    if preset.base_url_env:
        override = env_str(preset.base_url_env)
        if override:
            return override
    return preset.base_url


def model_for(provider: str) -> str:
    """Model for a provider: <PROV>_MODEL > COBALT_MODEL > the one picked with /model > default."""
    override = env_model_override(provider)
    if override:
        return env_str(override)
    saved_provider, saved_model = load_saved_choice()
    if saved_provider == provider and saved_model:
        return saved_model
    return PROVIDERS[provider].default_model


def ollama_host_from_env() -> str:
    raw = env_str("COBALT_OLLAMA_URL") or env_str("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST
    if "://" not in raw:
        raw = "http://" + raw
    scheme, rest = raw.split("://", 1)
    hostport = rest.split("/", 1)[0]
    host, sep, port = hostport.rpartition(":")
    if not sep or not port.isdigit():
        host, port = hostport, "11434"
    if host in ("", "0.0.0.0", "[::]", "::"):
        host = "localhost"
    return f"{scheme}://{host}:{port}"


def ollama_reachable(host: str, timeout: float = 0.8) -> bool:
    try:
        response = httpx.get(host.rstrip("/") + "/api/version", timeout=timeout)
        return response.status_code == 200
    except httpx.HTTPError:
        return False


def provider_ready(name: str, ollama_host: str) -> bool:
    """True when the provider can be used right now (Ollama running, API key or URL present)."""
    if name == "ollama":
        return ollama_reachable(ollama_host)
    if name == "custom":
        return bool(env_str("CUSTOM_BASE_URL"))
    return bool(api_key_for(name))


def detect_provider(ollama_host: str) -> str:
    configured = env_str("COBALT_PROVIDER")
    if configured:
        return normalize_provider(configured)
    saved, _ = load_saved_choice()
    if saved and provider_ready(saved, ollama_host):
        return saved
    if saved != "ollama" and ollama_reachable(ollama_host):
        return "ollama"
    for name in AUTODETECT_ORDER:
        if api_key_for(name):
            return name
    if env_str("CUSTOM_BASE_URL"):
        return "custom"
    return "ollama"


# ───────────────────────── session settings ─────────────────────────

@dataclass
class Settings:
    provider: str
    model: str
    ollama_host: str = DEFAULT_OLLAMA_HOST
    num_ctx: int = 8192
    request_timeout: float = 300.0
    command_timeout: int = 120
    max_steps: int = 40
    auto_approve: bool = False
    effort: str = "auto"
    context_chars: int = 200_000
    env_files: List[Path] = field(default_factory=list)
    injected_secrets: Set[str] = field(default_factory=set)

    @classmethod
    def from_env(
        cls,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        auto_approve: bool = False,
        env_files: Optional[List[Path]] = None,
        injected_secrets: Optional[Iterable[str]] = None,
        max_steps: Optional[int] = None,
        effort: Optional[str] = None,
    ) -> "Settings":
        host = ollama_host_from_env()
        chosen = normalize_provider(provider) if provider else detect_provider(host)
        settings = cls(
            provider=chosen,
            model=(model or model_for(chosen)).strip(),
            ollama_host=host,
            num_ctx=max(2048, env_int("OLLAMA_NUM_CTX", 8192)),
            request_timeout=max(5.0, env_float("COBALT_TIMEOUT", 300.0)),
            command_timeout=max(1, env_int("COBALT_COMMAND_TIMEOUT", 120)),
            max_steps=max(1, max_steps or env_int("COBALT_MAX_STEPS", 40)),
            auto_approve=auto_approve or env_bool("COBALT_AUTO_APPROVE", False),
            effort=normalize_effort(effort) if effort else effort_from_env(),
            env_files=list(env_files or []),
            injected_secrets=set(injected_secrets or ()),
        )
        settings.context_chars = settings.compute_context_chars()
        return settings

    def compute_context_chars(self) -> int:
        override = env_int("COBALT_CONTEXT_CHARS", 0)
        if override > 0:
            return override
        if self.provider == "ollama":
            # ~2.2 characters per token leaves room for the system prompt and the tools.
            return max(12_000, int(self.num_ctx * 2.2))
        return 200_000

    def switch_provider(self, name: str, model: Optional[str] = None) -> "Settings":
        chosen = normalize_provider(name)
        new = replace(self, provider=chosen, model=(model or model_for(chosen)).strip())
        new.context_chars = new.compute_context_chars()
        return new
