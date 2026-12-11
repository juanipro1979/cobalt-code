"""Configuración de Cobalt: archivos .env, proveedores y ajustes."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import httpx
from dotenv import load_dotenv

HOME_DIR = Path(os.environ.get("COBALT_HOME") or (Path.home() / ".cobalt")).expanduser()
HISTORY_FILE = HOME_DIR / "history"
SOURCE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OLLAMA_HOST = "http://localhost:11434"


class ConfigError(Exception):
    """Error de configuración que se le muestra al usuario tal cual."""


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
        "custom", "Endpoint compatible con OpenAI", None, ("CUSTOM_API_KEY",), "",
        model_env="CUSTOM_MODEL", base_url_env="CUSTOM_BASE_URL",
    ),
}

PROVIDER_ALIASES = {"google": "gemini", "local": "ollama", "or": "openrouter", "oai": "openai"}

# Orden en el que se autodetecta un proveedor con API key cuando no se eligió ninguno.
AUTODETECT_ORDER = ("groq", "gemini", "openrouter", "deepseek", "openai")


# ───────────────────────── utilidades de entorno ─────────────────────────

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
    """Carga los .env en orden de prioridad (el primero que define una variable gana).

    1. `.env` de la carpeta actual (configuración por proyecto)
    2. `~/.cobalt/.env` (configuración global, la crea el instalador)
    3. `.env` junto al código fuente (útil en instalaciones editables)

    Las variables ya definidas en el entorno del sistema nunca se pisan.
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
    """Filtra los nombres de variables que parecen secretos (API keys, tokens)."""
    markers = ("KEY", "TOKEN", "SECRET", "PASSWORD")
    return {n for n in names if any(m in n.upper() for m in markers)}


# ───────────────────────── proveedores ─────────────────────────

def normalize_provider(name: str) -> str:
    key = (name or "").strip().lower()
    key = PROVIDER_ALIASES.get(key, key)
    if key not in PROVIDERS:
        raise ConfigError(
            f"Proveedor desconocido: '{name}'. Opciones: {', '.join(PROVIDERS)}"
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
    """Modelo a usar para un proveedor: <PROV>_MODEL > COBALT_MODEL > predeterminado."""
    preset = PROVIDERS[provider]
    if preset.model_env and env_str(preset.model_env):
        return env_str(preset.model_env)
    default_provider = env_str("COBALT_PROVIDER").lower()
    default_provider = PROVIDER_ALIASES.get(default_provider, default_provider)
    cobalt_model = env_str("COBALT_MODEL")
    if cobalt_model and (not default_provider or default_provider == provider):
        return cobalt_model
    return preset.default_model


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


def detect_provider(ollama_host: str) -> str:
    configured = env_str("COBALT_PROVIDER")
    if configured:
        return normalize_provider(configured)
    if ollama_reachable(ollama_host):
        return "ollama"
    for name in AUTODETECT_ORDER:
        if api_key_for(name):
            return name
    if env_str("CUSTOM_BASE_URL"):
        return "custom"
    return "ollama"


# ───────────────────────── ajustes de la sesión ─────────────────────────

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
    ) -> "Settings":
        host = ollama_host_from_env()
        chosen = normalize_provider(provider) if provider else detect_provider(host)
        settings = cls(
            provider=chosen,
            model=(model or model_for(chosen)).strip(),
            ollama_host=host,
            num_ctx=max(2048, env_int("OLLAMA_NUM_CTX", 8192)),
            request_timeout=env_float("COBALT_TIMEOUT", 300.0),
            command_timeout=max(1, env_int("COBALT_COMMAND_TIMEOUT", 120)),
            max_steps=max(1, max_steps or env_int("COBALT_MAX_STEPS", 40)),
            auto_approve=auto_approve or env_bool("COBALT_AUTO_APPROVE", False),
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
            # ~2.2 caracteres por token deja lugar al system prompt y a las herramientas.
            return max(12_000, int(self.num_ctx * 2.2))
        return 200_000

    def switch_provider(self, name: str, model: Optional[str] = None) -> "Settings":
        chosen = normalize_provider(name)
        new = replace(self, provider=chosen, model=(model or model_for(chosen)).strip())
        new.context_chars = new.compute_context_chars()
        return new
