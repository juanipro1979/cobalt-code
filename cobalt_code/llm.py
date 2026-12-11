"""Clientes de modelos: Ollama nativo (/api/chat) y cualquier API compatible con OpenAI."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import httpx
import openai
from openai import OpenAI

from .config import PROVIDERS, ConfigError, Settings, api_key_for, base_url_for

DeltaCallback = Callable[[str], None]

# Modelos de Ollama con buen soporte de tool calling, en orden de preferencia.
OLLAMA_PREFERRED = (
    "qwen2.5-coder", "qwen3-coder", "qwen3", "devstral", "gpt-oss",
    "llama3.1", "llama3.2", "mistral-nemo", "mistral", "command-r",
)
OLLAMA_FALLBACK_MODEL = "qwen2.5-coder:7b"


class LLMError(Exception):
    """Error al hablar con el modelo, con un mensaje listo para mostrar."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Optional[Dict[str, Any]]  # None si el JSON vino roto
    raw_arguments: str = ""

    def to_message(self) -> Dict[str, Any]:
        args = self.arguments if self.arguments is not None else {}
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": json.dumps(args, ensure_ascii=False)},
        }


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=dict)


def new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def parse_arguments(raw: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Normaliza los argumentos de una tool call (dict o JSON en texto)."""
    if isinstance(raw, dict):
        return raw, json.dumps(raw, ensure_ascii=False)
    if raw is None:
        return {}, "{}"
    text = str(raw).strip()
    if not text:
        return {}, "{}"
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None, text
    if isinstance(value, dict):
        return value, text
    return None, text


# ───────────── tool calls escritas como texto (modelos locales chicos) ─────────────

_FENCE_RE = re.compile(r"^```(?:json|tool_call|tool)?\s*(.*?)\s*```$", re.S)
_TAG_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.S)


def _json_objects(text: str) -> List[Any]:
    decoder = json.JSONDecoder()
    objects: List[Any] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text):
            break
        obj, index = decoder.raw_decode(text, index)
        objects.append(obj)
    return objects


def extract_text_tool_calls(text: str, tool_names: Set[str]) -> List[ToolCall]:
    """Detecta tool calls que el modelo escribió como JSON en el texto en lugar de usar
    el canal estructurado. Solo acepta la respuesta si es *únicamente* JSON válido."""
    stripped = (text or "").strip()
    if not stripped or stripped[0] not in "{[<`":
        return []
    tagged = _TAG_RE.findall(stripped)
    if tagged:
        chunks = tagged
    else:
        match = _FENCE_RE.match(stripped)
        chunks = [match.group(1) if match else stripped]
    items: List[Any] = []
    try:
        for chunk in chunks:
            items.extend(_json_objects(chunk.strip()))
    except ValueError:
        return []
    flat: List[Any] = []
    for item in items:
        flat.extend(item if isinstance(item, list) else [item])
    calls: List[ToolCall] = []
    for item in flat:
        if not isinstance(item, dict):
            return []
        function = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = item.get("name") or function.get("name")
        if name not in tool_names:
            return []
        raw_args = item.get("arguments", item.get("parameters", function.get("arguments", {})))
        parsed, raw = parse_arguments(raw_args)
        calls.append(ToolCall(new_call_id(), name, parsed, raw))
    return calls


# ───────────────────────── interfaz común ─────────────────────────

class Backend:
    provider: str = ""
    model: str = ""

    def stream_chat(
        self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], on_delta: DeltaCallback
    ) -> ChatResult:
        raise NotImplementedError

    def list_models(self) -> List[str]:
        raise NotImplementedError

    def describe(self) -> str:
        raise NotImplementedError


# ───────────────────────── Ollama nativo ─────────────────────────

class OllamaBackend(Backend):
    """Habla con Ollama usando su API nativa (/api/chat con streaming NDJSON)."""

    def __init__(self, host: str, model: str, num_ctx: int, timeout: float) -> None:
        self.provider = "ollama"
        self.host = host.rstrip("/")
        self.model = model
        self.num_ctx = num_ctx
        self._http = httpx.Client(base_url=self.host, timeout=httpx.Timeout(timeout, connect=5.0))

    def describe(self) -> str:
        return f"{self.host} · num_ctx={self.num_ctx}"

    def _connection_message(self, error: Exception) -> str:
        return (
            f"No pude conectar con Ollama en {self.host} ({error.__class__.__name__}).\n"
            "¿Está corriendo? Abrí la app de Ollama o ejecutá: ollama serve"
        )

    def list_models(self) -> List[str]:
        try:
            response = self._http.get("/api/tags", timeout=10.0)
        except httpx.HTTPError as error:
            raise LLMError(self._connection_message(error)) from error
        if response.status_code != 200:
            raise LLMError(f"Ollama respondió {response.status_code} al listar modelos.")
        models = response.json().get("models", [])
        return sorted(m.get("name") or m.get("model") for m in models if m.get("name") or m.get("model"))

    @staticmethod
    def _to_ollama(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        for message in messages:
            role = message["role"]
            if role == "assistant":
                item: Dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
                if message.get("tool_calls"):
                    calls = []
                    for call in message["tool_calls"]:
                        function = call["function"]
                        args, _ = parse_arguments(function.get("arguments"))
                        calls.append({"function": {"name": function["name"], "arguments": args or {}}})
                    item["tool_calls"] = calls
                converted.append(item)
            elif role == "tool":
                converted.append({
                    "role": "tool",
                    "content": message.get("content") or "",
                    "tool_name": message.get("name", ""),
                })
            else:
                converted.append({"role": role, "content": message.get("content") or ""})
        return converted

    def _http_error(self, status: int, body: str) -> str:
        try:
            message = json.loads(body).get("error", body)
        except (json.JSONDecodeError, AttributeError):
            message = body
        message = str(message).strip()
        lowered = message.lower()
        hint = ""
        if "does not support tools" in lowered:
            hint = (
                "\nEse modelo no soporta tool calling. Probá con uno que sí, por ejemplo:\n"
                "  ollama pull qwen2.5-coder:7b   (o qwen3, llama3.1, mistral-nemo)"
            )
        elif "not found" in lowered:
            hint = f"\nDescargalo con: ollama pull {self.model}"
        return f"Ollama ({status}): {message}{hint}"

    def stream_chat(
        self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], on_delta: DeltaCallback
    ) -> ChatResult:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": self._to_ollama(messages),
            "stream": True,
            "options": {"num_ctx": self.num_ctx},
        }
        if tools:
            payload["tools"] = tools
        result = ChatResult()
        try:
            with self._http.stream("POST", "/api/chat", json=payload) as response:
                if response.status_code >= 400:
                    body = response.read().decode("utf-8", errors="replace")
                    raise LLMError(self._http_error(response.status_code, body))
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if data.get("error"):
                        raise LLMError(f"Ollama: {data['error']}")
                    message = data.get("message") or {}
                    piece = message.get("content") or ""
                    if piece:
                        result.content += piece
                        on_delta(piece)
                    for call in message.get("tool_calls") or []:
                        function = call.get("function") or {}
                        parsed, raw = parse_arguments(function.get("arguments"))
                        result.tool_calls.append(
                            ToolCall(call.get("id") or new_call_id(), function.get("name", ""), parsed, raw)
                        )
                    if data.get("done"):
                        result.usage = {
                            "prompt_tokens": int(data.get("prompt_eval_count") or 0),
                            "completion_tokens": int(data.get("eval_count") or 0),
                        }
                        break
        except httpx.ConnectError as error:
            raise LLMError(self._connection_message(error)) from error
        except httpx.TimeoutException as error:
            raise LLMError(
                "Ollama tardó demasiado en responder. Subí COBALT_TIMEOUT en el .env "
                "o usá un modelo más chico."
            ) from error
        except httpx.HTTPError as error:
            raise LLMError(f"Error de red con Ollama: {error}") from error
        return result


# ───────────────────────── APIs compatibles con OpenAI ─────────────────────────

class OpenAICompatBackend(Backend):
    """OpenAI, Groq, Gemini, OpenRouter, DeepSeek o cualquier endpoint compatible."""

    def __init__(self, provider: str, base_url: str, api_key: str, model: str, timeout: float) -> None:
        self.provider = provider
        self.base_url = base_url
        self.model = model
        headers = {"X-Title": "Cobalt"} if provider == "openrouter" else None
        self._client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=2,
            default_headers=headers,
        )

    def describe(self) -> str:
        return self.base_url

    def _describe_error(self, error: Exception) -> str:
        label = PROVIDERS.get(self.provider).label if self.provider in PROVIDERS else self.provider
        if isinstance(error, openai.APIStatusError):
            status = error.status_code
            detail = ""
            body = error.body
            if isinstance(body, dict):
                inner = body.get("error", body)
                detail = inner.get("message", "") if isinstance(inner, dict) else str(inner)
            elif isinstance(body, list) and body and isinstance(body[0], dict):
                inner = body[0].get("error", body[0])
                detail = inner.get("message", "") if isinstance(inner, dict) else str(inner)
            detail = detail or str(error)
            hint = ""
            lowered = detail.lower()
            if status == 401 or status == 403:
                hint = "\nRevisá la API key en tu .env."
            elif status == 404 or "model" in lowered and "not" in lowered and "found" in lowered:
                hint = "\nEl modelo no existe en este proveedor. Usá /models para ver los disponibles."
            elif status == 429:
                hint = "\nLímite de uso alcanzado (rate limit). Esperá un momento o cambiá de modelo."
            elif "tool" in lowered or "function" in lowered:
                hint = "\nPuede que este modelo no soporte tool calling. Probá con otro (/model)."
            return f"{label} ({status}): {detail}{hint}"
        return f"{label}: {error}"

    def list_models(self) -> List[str]:
        try:
            return sorted(model.id for model in self._client.models.list())
        except openai.APIError as error:
            raise LLMError(self._describe_error(error)) from error

    @staticmethod
    def _to_openai(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        for message in messages:
            role = message["role"]
            if role == "tool":
                converted.append({
                    "role": "tool",
                    "tool_call_id": message["tool_call_id"],
                    "content": message.get("content") or "",
                })
            elif role == "assistant":
                if message.get("tool_calls"):
                    converted.append({
                        "role": "assistant",
                        "content": message.get("content") or None,
                        "tool_calls": message["tool_calls"],
                    })
                else:
                    converted.append({"role": "assistant", "content": message.get("content") or ""})
            else:
                converted.append({"role": role, "content": message.get("content") or ""})
        return converted

    def stream_chat(
        self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], on_delta: DeltaCallback
    ) -> ChatResult:
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": self._to_openai(messages),
            "stream": True,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        result = ChatResult()
        calls: Dict[Any, Dict[str, str]] = {}
        order: List[Any] = []
        try:
            stream = self._client.chat.completions.create(**kwargs)
            for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage:
                    result.usage = {
                        "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                        "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                    }
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta is None:
                    continue
                piece = getattr(delta, "content", None)
                if piece:
                    result.content += piece
                    on_delta(piece)
                for part in getattr(delta, "tool_calls", None) or []:
                    index = getattr(part, "index", None)
                    key: Any = index if index is not None else len(order)
                    entry = calls.get(key)
                    part_id = getattr(part, "id", None)
                    # Algunos proveedores reutilizan el índice 0 para llamadas distintas.
                    if entry is not None and part_id and entry["id"] and part_id != entry["id"]:
                        key = f"{key}-{len(order)}"
                        entry = None
                    if entry is None:
                        entry = {"id": "", "name": "", "args": ""}
                        calls[key] = entry
                        order.append(key)
                    if part_id:
                        entry["id"] = part_id
                    function = getattr(part, "function", None)
                    if function is not None:
                        if getattr(function, "name", None) and not entry["name"]:
                            entry["name"] = function.name
                        if getattr(function, "arguments", None):
                            entry["args"] += function.arguments
        except openai.AuthenticationError as error:
            raise LLMError(self._describe_error(error)) from error
        except openai.APITimeoutError as error:
            raise LLMError(
                f"{self.provider}: la solicitud superó el tiempo límite. Subí COBALT_TIMEOUT."
            ) from error
        except openai.APIConnectionError as error:
            raise LLMError(f"No pude conectar con {self.provider} ({self.base_url}): {error}") from error
        except openai.APIStatusError as error:
            raise LLMError(self._describe_error(error)) from error
        except openai.APIError as error:
            raise LLMError(self._describe_error(error)) from error
        except httpx.HTTPError as error:
            raise LLMError(f"Error de red con {self.provider}: {error}") from error

        for key in order:
            entry = calls[key]
            if not entry["name"]:
                continue
            parsed, raw = parse_arguments(entry["args"])
            result.tool_calls.append(ToolCall(entry["id"] or new_call_id(), entry["name"], parsed, raw))
        return result


# ───────────────────────── fábrica ─────────────────────────

def pick_ollama_model(backend: OllamaBackend) -> str:
    """Elige automáticamente un modelo instalado en Ollama (preferentemente con tools)."""
    try:
        models = backend.list_models()
    except LLMError:
        return OLLAMA_FALLBACK_MODEL  # el error de conexión se muestra al primer mensaje
    chat_models = [m for m in models if "embed" not in m.lower()]
    if not chat_models:
        raise ConfigError(
            "Ollama no tiene modelos de chat instalados. Instalá uno con tool calling, por ejemplo:\n"
            "  ollama pull qwen2.5-coder:7b"
        )
    for preferred in OLLAMA_PREFERRED:
        for name in chat_models:
            if name.startswith(preferred):
                return name
    return chat_models[0]


def create_backend(settings: Settings) -> Backend:
    provider = settings.provider
    if provider == "ollama":
        backend = OllamaBackend(
            settings.ollama_host, settings.model, settings.num_ctx, settings.request_timeout
        )
        if not backend.model:
            backend.model = pick_ollama_model(backend)
        return backend

    preset = PROVIDERS[provider]
    base_url = base_url_for(provider)
    if not base_url:
        raise ConfigError("Falta CUSTOM_BASE_URL en el .env para usar el proveedor 'custom'.")
    api_key = api_key_for(provider)
    if not api_key:
        if provider == "custom":
            api_key = "sin-clave"  # servidores locales (LM Studio, vLLM...) no la piden
        else:
            raise ConfigError(
                f"Falta la API key de {preset.label}. Agregá {preset.key_envs[0]}=... a tu .env "
                f"(en la carpeta actual o en ~/.cobalt/.env)."
            )
    if not settings.model:
        env_hint = preset.model_env or "COBALT_MODEL"
        raise ConfigError(f"No hay modelo configurado para {preset.label}. Usá --model o {env_hint} en el .env.")
    return OpenAICompatBackend(provider, base_url, api_key, settings.model, settings.request_timeout)
