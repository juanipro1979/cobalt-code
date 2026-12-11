"""Model clients: native Ollama (/api/chat) and any OpenAI-compatible API."""

from __future__ import annotations

import copy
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

# Ollama models with good tool-calling support, in order of preference.
OLLAMA_PREFERRED = (
    "qwen2.5-coder", "qwen3-coder", "qwen3", "devstral", "gpt-oss",
    "llama3.1", "llama3.2", "mistral-nemo", "mistral", "command-r",
)
OLLAMA_FALLBACK_MODEL = "qwen2.5-coder:7b"

# Extra fields a provider attaches to a tool call that must be sent back unchanged.
# Gemini puts its thought signature in tool_calls[i].extra_content.google.thought_signature
# and rejects the next request (HTTP 400) when it is missing.
KEPT_TOOL_CALL_FIELDS = ("extra_content",)
# Official Gemini placeholder for tool calls that have no signature (calls written by another
# model, sessions saved by older Cobalt versions, tool calls the model wrote as plain text).
GEMINI_DUMMY_SIGNATURE = "skip_thought_signature_validator"

# Models that cannot chat with tools (embeddings, audio, images, video, realtime...).
_NON_CHAT_SUBSTRINGS = (
    "embed", "whisper", "dall-e", "imagen", "moderation", "realtime", "transcribe", "translate",
    "lyria", "banana", "computer-use", "robotics", "deep-research", "genie", "orpheus", "playai",
    "davinci", "babbage", "sora", "native-audio",
)
_NON_CHAT_TOKENS = {"tts", "image", "audio", "live", "veo", "aqa", "guard", "search", "embedding"}


class LLMError(Exception):
    """Error while talking to the model, with a message ready to show."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Optional[Dict[str, Any]]  # None when the JSON was broken
    raw_arguments: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)  # provider fields to echo back (see above)

    def to_message(self) -> Dict[str, Any]:
        if self.arguments is not None and self.raw_arguments.strip():
            arguments = self.raw_arguments
        else:
            arguments = json.dumps(self.arguments if self.arguments is not None else {}, ensure_ascii=False)
        message: Dict[str, Any] = {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": arguments},
        }
        for key, value in self.extra.items():
            message.setdefault(key, copy.deepcopy(value))
        return message


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=dict)
    notices: List[str] = field(default_factory=list)  # one-time notes for the user (effort fallback)


def new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:24]


def parse_arguments(raw: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Normalize tool-call arguments (a dict or JSON text)."""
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


def is_chat_model(name: str) -> bool:
    """False for models that cannot be used as a coding agent (embeddings, TTS, images...)."""
    lowered = (name or "").lower()
    if any(marker in lowered for marker in _NON_CHAT_SUBSTRINGS):
        return False
    tokens = set(re.split(r"[-_/:.\s]+", lowered))
    return not (tokens & _NON_CHAT_TOKENS)


def _merge_fields(target: Dict[str, Any], extra: Dict[str, Any]) -> None:
    """Deep-merge streamed extra fields (later non-empty values win)."""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_fields(target[key], value)
        elif value not in (None, "", [], {}):
            target[key] = copy.deepcopy(value)


def _thought_signature(call: Dict[str, Any]) -> str:
    extra = call.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    signature = google.get("thought_signature") if isinstance(google, dict) else None
    return signature if isinstance(signature, str) else ""


# ───────────── tool calls written as text (small local models) ─────────────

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
    """Detect tool calls the model wrote as JSON text instead of using the structured channel.
    The reply is accepted only if it is *nothing but* valid JSON."""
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


# ───────────────────────── common interface ─────────────────────────

# Words that mark an API error as a complaint about the reasoning effort we sent.
EFFORT_ERROR_WORDS = ("reasoning", "effort", "think", "budget")


def _mentions_effort(text: str) -> bool:
    lowered = (text or "").lower()
    return any(word in lowered for word in EFFORT_ERROR_WORDS)


def _option_label(option: Dict[str, Any]) -> str:
    """Readable value of an effort option ("high", "thinking on"...)."""
    if "reasoning_effort" in option:
        return str(option["reasoning_effort"])
    if "think" in option:
        value = option["think"]
        if isinstance(value, bool):
            return "thinking on" if value else "thinking off"
        return str(value)
    reasoning = (option.get("extra_body") or {}).get("reasoning") or {}
    return str(reasoning.get("effort", "default"))


class Backend:
    provider: str = ""
    model: str = ""
    effort: str = "auto"  # auto, none, low, medium, high, xhigh (see config.EFFORT_LEVELS)

    # ───── reasoning effort ─────

    def _effort_options(self) -> List[Dict[str, Any]]:
        """Request options for the current effort, best first (each backend knows its API)."""
        return []

    def _effort_memo(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        memo = self.__dict__.get("_effort_choice")
        if memo is None:
            memo = self.__dict__["_effort_choice"] = {}
        return memo

    def _effort_plan(self) -> List[Dict[str, Any]]:
        """Options to try in order; {} means sending no effort at all (the model's default)."""
        if self.effort == "auto":
            return [{}]
        known = self._effort_memo().get((self.model, self.effort))
        if known is not None:
            return [known]
        plan = [option for option in self._effort_options() if option]
        return plan + [{}]

    def _accept_effort(self, index: int, option: Dict[str, Any], result: "ChatResult") -> None:
        """Remember which option this model accepted and tell the user once if it was a fallback."""
        if self.effort == "auto":
            return
        memo = self._effort_memo()
        key = (self.model, self.effort)
        if key in memo:
            return
        memo[key] = option
        if index == 0:
            return
        if option:
            result.notices.append(
                f"{self.model} does not support effort “{self.effort}”; using “{_option_label(option)}” instead."
            )
        else:
            result.notices.append(
                f"{self.model} does not support effort “{self.effort}”, so it uses its default thinking."
            )

    def stream_chat(
        self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], on_delta: DeltaCallback
    ) -> ChatResult:
        raise NotImplementedError

    def list_models(self) -> List[str]:
        raise NotImplementedError

    def describe(self) -> str:
        raise NotImplementedError


# ───────────────────────── native Ollama ─────────────────────────

class OllamaBackend(Backend):
    """Talks to Ollama through its native API (/api/chat with NDJSON streaming)."""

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
            f"Could not connect to Ollama at {self.host} ({error.__class__.__name__}).\n"
            "Is it running? Open the Ollama app or run: ollama serve"
        )

    def list_models(self) -> List[str]:
        try:
            response = self._http.get("/api/tags", timeout=10.0)
        except httpx.HTTPError as error:
            raise LLMError(self._connection_message(error)) from error
        if response.status_code != 200:
            raise LLMError(f"Ollama answered {response.status_code} when listing models.")
        try:
            models = response.json().get("models", [])
        except (ValueError, AttributeError) as error:
            raise LLMError("Ollama returned an invalid model list.") from error
        return sorted({m.get("name") or m.get("model") for m in models if m.get("name") or m.get("model")})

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
                "\nThis model does not support tool calling. Pick one that does with /model, for example:\n"
                "  ollama pull qwen2.5-coder:7b   (or qwen3, llama3.1, mistral-nemo)"
            )
        elif "not found" in lowered:
            hint = f"\nDownload it with: ollama pull {self.model}   (or pick an installed one with /model)"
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
        plan = self._effort_plan()
        try:
            for index, option in enumerate(plan):
                with self._http.stream("POST", "/api/chat", json={**payload, **option}) as response:
                    if response.status_code >= 400:
                        body = response.read().decode("utf-8", errors="replace")
                        if (option and response.status_code == 400 and _mentions_effort(body)
                                and index < len(plan) - 1):
                            continue  # this model does not take that thinking level: try the next one
                        raise LLMError(self._http_error(response.status_code, body))
                    self._accept_effort(index, option, result)
                    self._read_stream(response, result, on_delta)
                break
        except httpx.ConnectError as error:
            raise LLMError(self._connection_message(error)) from error
        except httpx.TimeoutException as error:
            raise LLMError(
                "Ollama took too long to answer. Raise COBALT_TIMEOUT in your .env or use a smaller model."
            ) from error
        except httpx.HTTPError as error:
            raise LLMError(f"Network error with Ollama: {error}") from error
        return result

    @staticmethod
    def _read_stream(response: httpx.Response, result: ChatResult, on_delta: DeltaCallback) -> None:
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
            piece = message.get("content") or ""  # the "thinking" field is never shown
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

    def _effort_options(self) -> List[Dict[str, Any]]:
        # Ollama's "think": false/true, or a level for models that have levels (gpt-oss).
        if self.effort == "none":
            return [{"think": False}]
        level = "high" if self.effort == "xhigh" else self.effort
        return [{"think": level}, {"think": True}]


# ───────────────────────── OpenAI-compatible APIs ─────────────────────────

class OpenAICompatBackend(Backend):
    """OpenAI, Groq, Gemini, OpenRouter, DeepSeek or any compatible endpoint."""

    def __init__(self, provider: str, base_url: str, api_key: str, model: str, timeout: float) -> None:
        self.provider = provider
        self.base_url = base_url
        self.model = model
        self.google = provider == "gemini" or "generativelanguage.googleapis.com" in (base_url or "")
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

    def _label(self) -> str:
        return PROVIDERS[self.provider].label if self.provider in PROVIDERS else self.provider

    @staticmethod
    def _error_detail(error: "openai.APIStatusError") -> str:
        detail = ""
        body = error.body
        if isinstance(body, dict):
            inner = body.get("error", body)
            detail = inner.get("message", "") if isinstance(inner, dict) else str(inner)
        elif isinstance(body, list) and body and isinstance(body[0], dict):
            inner = body[0].get("error", body[0])
            detail = inner.get("message", "") if isinstance(inner, dict) else str(inner)
        return (detail or str(error)).strip()

    def _effort_options(self) -> List[Dict[str, Any]]:
        effort = self.effort
        if self.provider == "openrouter":  # OpenRouter normalizes reasoning for every model
            values = {"xhigh": ["xhigh", "high"]}.get(effort, [effort])
            return [{"extra_body": {"reasoning": {"effort": value}}} for value in values]
        if self.provider == "groq":  # gpt-oss: low/medium/high · qwen3: none/default
            values = {"none": ["none"], "xhigh": ["high", "default"]}.get(effort, [effort, "default"])
        else:  # OpenAI, Gemini, DeepSeek, custom: the standard reasoning_effort field
            values = {"none": ["none", "minimal"], "xhigh": ["xhigh", "high"]}.get(effort, [effort])
        return [{"reasoning_effort": value} for value in values]

    def _describe_error(self, error: Exception) -> str:
        label = self._label()
        if isinstance(error, openai.APIStatusError):
            status = error.status_code
            detail = self._error_detail(error)
            lowered = detail.lower()
            hint = ""
            if status in (401, 403):
                hint = "\nCheck the API key in your .env (or run /provider to pick another provider)."
            elif "thought_signature" in lowered or "thought signature" in lowered:
                hint = "\nGemini lost track of its previous tool calls. Start a new conversation with /clear."
            elif status == 404 or ("model" in lowered and "not" in lowered and "found" in lowered):
                hint = "\nThis model does not exist on this provider. Pick one from the list with /model."
            elif status == 429:
                hint = "\nRate limit reached. Wait a moment or switch to another model with /model."
            elif ("tool" in lowered or "function" in lowered) and ("support" in lowered or "enabled" in lowered):
                hint = "\nThis model may not support tool calling. Pick another one with /model."
            return f"{label} ({status}): {detail}{hint}"
        return f"{label}: {error}"

    def list_models(self) -> List[str]:
        try:
            ids = {str(model.id) for model in self._client.models.list()}
        except openai.APIError as error:
            raise LLMError(self._describe_error(error)) from error
        except httpx.HTTPError as error:
            raise LLMError(f"Network error with {self._label()}: {error}") from error
        # Gemini lists its models as "models/<name>"; the chat endpoint accepts the bare name.
        return sorted({i[len("models/"):] if i.startswith("models/") else i for i in ids if i})

    def _to_openai(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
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
                        "tool_calls": self._tool_calls_for_request(message["tool_calls"]),
                    })
                else:
                    converted.append({"role": "assistant", "content": message.get("content") or ""})
            else:
                converted.append({"role": role, "content": message.get("content") or ""})
        return converted

    def _tool_calls_for_request(self, tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        calls: List[Dict[str, Any]] = []
        for call in tool_calls:
            clean: Dict[str, Any] = {
                "id": call.get("id") or new_call_id(),
                "type": "function",
                "function": dict(call.get("function") or {}),
            }
            # Provider-specific fields only go back to the provider that understands them:
            # strict APIs such as Groq reject unknown properties.
            if self.google:
                for key in KEPT_TOOL_CALL_FIELDS:
                    if key in call:
                        clean[key] = copy.deepcopy(call[key])
            calls.append(clean)
        if self.google and calls and not _thought_signature(calls[0]):
            # Gemini requires a signature on the first tool call of every step.
            extra = calls[0].setdefault("extra_content", {})
            if not isinstance(extra, dict):
                extra = calls[0]["extra_content"] = {}
            google = extra.setdefault("google", {})
            if not isinstance(google, dict):
                google = extra["google"] = {}
            google["thought_signature"] = GEMINI_DUMMY_SIGNATURE
        return calls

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
        calls: Dict[Any, Dict[str, Any]] = {}
        order: List[Any] = []
        plan = self._effort_plan()
        try:
            stream = None
            for index, option in enumerate(plan):
                try:
                    stream = self._client.chat.completions.create(**kwargs, **option)
                except openai.APIStatusError as error:
                    if (option and error.status_code in (400, 422) and index < len(plan) - 1
                            and _mentions_effort(self._error_detail(error))):
                        continue  # this model does not take that effort: try the next option
                    raise
                self._accept_effort(index, option, result)
                break
            for chunk in stream or ():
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
                    # Some providers reuse index 0 for different calls.
                    if entry is not None and part_id and entry["id"] and part_id != entry["id"]:
                        key = f"{key}-{len(order)}"
                        entry = None
                    if entry is None:
                        entry = {"id": "", "name": "", "args": "", "extra": {}}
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
                    extra = getattr(part, "model_extra", None) or {}
                    kept = {k: v for k, v in extra.items() if k in KEPT_TOOL_CALL_FIELDS}
                    if kept:
                        _merge_fields(entry["extra"], kept)
        except openai.APITimeoutError as error:
            raise LLMError(f"{self._label()}: the request timed out. Raise COBALT_TIMEOUT in your .env.") from error
        except openai.APIConnectionError as error:
            raise LLMError(f"Could not connect to {self._label()} ({self.base_url}): {error}") from error
        except openai.APIError as error:
            raise LLMError(self._describe_error(error)) from error
        except httpx.HTTPError as error:
            raise LLMError(f"Network error with {self._label()}: {error}") from error

        for key in order:
            entry = calls[key]
            if not entry["name"]:
                continue
            parsed, raw = parse_arguments(entry["args"])
            result.tool_calls.append(
                ToolCall(entry["id"] or new_call_id(), entry["name"], parsed, raw, extra=entry["extra"])
            )
        return result


# ───────────────────────── factory ─────────────────────────

def pick_ollama_model(backend: OllamaBackend) -> str:
    """Automatically choose an installed Ollama model (preferably one with tool support)."""
    try:
        models = backend.list_models()
    except LLMError:
        return OLLAMA_FALLBACK_MODEL  # the connection error is shown on the first message
    chat_models = [m for m in models if is_chat_model(m)]
    if not chat_models:
        raise ConfigError(
            "Ollama has no chat models installed. Install one with tool calling, for example:\n"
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
        backend.effort = settings.effort
        return backend

    preset = PROVIDERS[provider]
    base_url = base_url_for(provider)
    if not base_url:
        raise ConfigError("CUSTOM_BASE_URL is missing from your .env (needed by the 'custom' provider).")
    api_key = api_key_for(provider)
    if not api_key:
        if provider == "custom":
            api_key = "no-key"  # local servers (LM Studio, vLLM...) do not ask for one
        else:
            raise ConfigError(
                f"The {preset.label} API key is missing. Add {preset.key_envs[0]}=... to your .env "
                f"(in the current folder or in ~/.cobalt/.env)."
            )
    if not settings.model:
        env_hint = preset.model_env or "COBALT_MODEL"
        raise ConfigError(f"No model configured for {preset.label}. Use --model or {env_hint} in your .env.")
    backend = OpenAICompatBackend(provider, base_url, api_key, settings.model, settings.request_timeout)
    backend.effort = settings.effort
    return backend
