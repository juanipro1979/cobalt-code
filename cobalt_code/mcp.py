"""Cliente MCP (Model Context Protocol): conecta Cobalt a servidores externos de herramientas.

Transportes soportados:
- stdio: Cobalt lanza el servidor como proceso y habla JSON-RPC por stdin/stdout.
- http:  Streamable HTTP (POST con respuesta JSON o SSE).
- sse:   transporte HTTP+SSE clásico (GET de eventos + POST de mensajes).

Configuración (mismo formato que Claude Desktop / Claude Code):
- ~/.cobalt/mcp.json              servidores globales
- <proyecto>/.mcp.json             servidores del proyecto (piden confianza la primera vez)
- <proyecto>/.cobalt/mcp.json      ídem
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urljoin

import httpx

from . import __version__
from .config import HOME_DIR
from .tools import kill_process_tree

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "cobalt", "title": "Cobalt", "version": __version__}
GLOBAL_CONFIG = HOME_DIR / "mcp.json"
TRUST_FILE = HOME_DIR / "trusted_projects.json"
LOG_DIR = HOME_DIR / "logs"
PROJECT_CONFIGS = (Path(".mcp.json"), Path(".cobalt") / "mcp.json")
DEFAULT_STARTUP_TIMEOUT = 60.0
DEFAULT_TOOL_TIMEOUT = 120.0
MAX_TOOL_PAGES = 20
MAX_INSTRUCTIONS_CHARS = 2_000

STATUS_PENDING = "pendiente"
STATUS_CONNECTING = "conectando"
STATUS_CONNECTED = "conectado"
STATUS_FAILED = "error"
STATUS_CLOSED = "cerrado"


class MCPError(Exception):
    """Error de comunicación con un servidor MCP."""


class _MethodNotFound(Exception):
    pass


# ───────────────────────── utilidades ─────────────────────────

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")


def expand_env(value: Any) -> Any:
    """Reemplaza ${VAR} y ${VAR:-defecto} por variables de entorno."""
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    return value


def _safe(text: str) -> str:
    return _SAFE_RE.sub("_", text) or "x"


def exposed_tool_name(server: str, tool: str) -> str:
    """Nombre que ve el modelo: mcp__<servidor>__<herramienta> (máximo 64 caracteres)."""
    name = f"mcp__{_safe(server)}__{_safe(tool)}"
    if len(name) <= 64:
        return name
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return name[:55] + "_" + digest


def sanitize_schema(schema: Any, strict: bool = False) -> Dict[str, Any]:
    """Limpia el inputSchema de MCP para que lo acepten todos los proveedores."""
    drop = {"$schema", "$id", "$comment"}
    if strict:
        drop |= {"additionalProperties"}

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: clean(v) for k, v in node.items() if k not in drop}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    result = clean(schema) if isinstance(schema, dict) else {}
    if result.get("type") != "object":
        result = {"type": "object", "properties": result.get("properties", {})}
    if not isinstance(result.get("properties"), dict):
        result["properties"] = {}
    return result


def format_tool_result(result: Dict[str, Any]) -> str:
    """Convierte el resultado de tools/call en texto para el modelo."""
    parts: List[str] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind in ("image", "audio"):
            size = len(item.get("data") or "") * 3 // 4
            label = "imagen" if kind == "image" else "audio"
            parts.append(f"[{label} {item.get('mimeType', '')} · {size} bytes]")
        elif kind == "resource":
            resource = item.get("resource") or {}
            if "text" in resource:
                parts.append(f"[recurso {resource.get('uri', '')}]\n{resource['text']}")
            else:
                parts.append(f"[recurso binario {resource.get('uri', '')} {resource.get('mimeType', '')}]")
        elif kind == "resource_link":
            parts.append(f"[enlace a recurso] {item.get('name', '')} {item.get('uri', '')}".strip())
        else:
            parts.append(json.dumps(item, ensure_ascii=False)[:4000])
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=2))
    text = "\n".join(parts).strip() or "(la herramienta no devolvió contenido)"
    if result.get("isError"):
        text = "La herramienta MCP devolvió un error:\n" + text
    return text


def iter_sse_events(lines: Iterable[str]) -> Iterator[Tuple[str, str]]:
    """Parsea un stream Server-Sent Events en pares (evento, datos)."""
    event, data = "message", []
    for line in lines:
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None


def _to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ───────────────────────── configuración ─────────────────────────

@dataclass
class ServerConfig:
    name: str
    transport: str  # stdio | http | sse
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    auto_approve: Any = False  # True o lista de herramientas que no piden confirmación
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT
    tool_timeout: float = DEFAULT_TOOL_TIMEOUT
    source: str = "global"
    origin: Optional[Path] = None

    def summary(self) -> str:
        if self.transport == "stdio":
            return " ".join([self.command, *self.args]).strip()
        return f"{self.transport} {self.url}"

    def approves(self, tool: str) -> bool:
        if self.auto_approve is True:
            return True
        if isinstance(self.auto_approve, (list, tuple, set)):
            return tool in self.auto_approve
        return False


def parse_config(data: Any, source: str, origin: Optional[Path]) -> Tuple[List[ServerConfig], List[str]]:
    """Lee el bloque mcpServers (o servers, formato VS Code). Devuelve (servidores, errores)."""
    servers: List[ServerConfig] = []
    errors: List[str] = []
    if not isinstance(data, dict):
        return servers, ([f"{origin}: no es un objeto JSON válido"] if origin else [])
    raw_servers = data.get("mcpServers", data.get("servers", {}))
    if not isinstance(raw_servers, dict):
        return servers, [f"{origin}: 'mcpServers' tiene que ser un objeto"]
    for name, raw in raw_servers.items():
        if not isinstance(raw, dict):
            errors.append(f"{name}: la configuración tiene que ser un objeto")
            continue
        if raw.get("disabled") is True or raw.get("enabled") is False:
            continue
        raw = expand_env(raw)
        kind = str(raw.get("type") or raw.get("transport") or ("http" if raw.get("url") else "stdio")).lower()
        kind = {"streamable-http": "http", "streamable_http": "http", "streamablehttp": "http"}.get(kind, kind)
        if kind not in ("stdio", "http", "sse"):
            errors.append(f"{name}: tipo de transporte '{kind}' no soportado (usá stdio, http o sse)")
            continue
        if kind == "stdio" and not raw.get("command"):
            errors.append(f"{name}: falta 'command'")
            continue
        if kind != "stdio" and not raw.get("url"):
            errors.append(f"{name}: falta 'url'")
            continue
        servers.append(ServerConfig(
            name=str(name),
            transport=kind,
            command=str(raw.get("command") or ""),
            args=[str(a) for a in raw.get("args") or []],
            env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
            cwd=str(raw["cwd"]) if raw.get("cwd") else None,
            url=str(raw.get("url") or ""),
            headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
            auto_approve=raw.get("autoApprove", raw.get("alwaysAllow", False)),
            startup_timeout=_to_float(raw.get("startupTimeout"), DEFAULT_STARTUP_TIMEOUT),
            tool_timeout=_to_float(raw.get("timeout"), DEFAULT_TOOL_TIMEOUT),
            source=source,
            origin=origin,
        ))
    return servers, errors


# ───────────────────────── JSON-RPC ─────────────────────────

class _Peer:
    """JSON-RPC 2.0 sobre un transporte. Las subclases implementan _send() y close()."""

    def __init__(self, on_request: Callable[[str, Dict[str, Any]], Any],
                 on_notification: Callable[[str, Dict[str, Any]], None]) -> None:
        self._pending: Dict[int, "queue.Queue[Dict[str, Any]]"] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        self._on_request = on_request
        self._on_notification = on_notification
        self.closed = False
        self.close_reason = ""
        self.protocol_version: Optional[str] = None

    def _send(self, message: Dict[str, Any]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        self.closed = True

    def request(self, method: str, params: Optional[Dict[str, Any]], timeout: float) -> Dict[str, Any]:
        if self.closed:
            raise MCPError(self.close_reason or "la conexión está cerrada")
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            box: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=1)
            self._pending[request_id] = box
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
            deadline = time.monotonic() + timeout
            while True:  # esperas cortas para que Ctrl+C responda al instante
                try:
                    message = box.get(timeout=0.2)
                    break
                except queue.Empty:
                    if time.monotonic() > deadline:
                        self._cancel(request_id, "timeout")
                        raise MCPError(f"sin respuesta a '{method}' después de {timeout:.0f}s")
                except KeyboardInterrupt:
                    self._cancel(request_id, "el usuario canceló")
                    raise
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if "error" in message:
            error = message.get("error") or {}
            code = error.get("code")
            text = error.get("message") or "error desconocido"
            raise MCPError(f"{text} (código {code})" if code is not None else text)
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        message: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def _cancel(self, request_id: int, reason: str) -> None:
        try:
            self.notify("notifications/cancelled", {"requestId": request_id, "reason": reason})
        except Exception:
            pass

    def _dispatch(self, message: Any) -> None:
        if isinstance(message, list):
            for item in message:
                self._dispatch(item)
            return
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if method is None:  # respuesta a una request nuestra
            message_id = message.get("id")
            if isinstance(message_id, str) and message_id.isdigit():
                message_id = int(message_id)
            box = self._pending.get(message_id)
            if box is not None:
                try:
                    box.put_nowait(message)
                except queue.Full:
                    pass
            return
        params = message.get("params") or {}
        if "id" in message:  # request del servidor
            try:
                reply = {"jsonrpc": "2.0", "id": message["id"], "result": self._on_request(method, params)}
            except _MethodNotFound:
                reply = {"jsonrpc": "2.0", "id": message["id"],
                         "error": {"code": -32601, "message": f"método no soportado: {method}"}}
            except Exception as error:
                reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": str(error)}}
            try:
                self._send(reply)
            except Exception:
                pass
        else:
            try:
                self._on_notification(method, params)
            except Exception:
                pass

    def _fail_all(self, reason: str) -> None:
        self.closed = True
        self.close_reason = reason
        with self._lock:
            boxes = list(self._pending.values())
        for box in boxes:
            try:
                box.put_nowait({"error": {"message": reason}})
            except queue.Full:
                pass


class StdioPeer(_Peer):
    def __init__(self, config: ServerConfig, root: Path, on_request: Callable, on_notification: Callable) -> None:
        super().__init__(on_request, on_notification)
        self.config = config
        executable = shutil.which(config.command) or config.command
        cwd = Path(config.cwd) if config.cwd else root
        if not cwd.is_absolute():
            cwd = root / cwd
        env = os.environ.copy()
        env.update(config.env)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log_path = LOG_DIR / f"mcp-{_safe(config.name)}.log"
        self._log = open(self.log_path, "ab")
        self._log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} · {config.summary()}\n".encode("utf-8"))
        self._log.flush()
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            # Sin consola propia y en otro grupo: el Ctrl+C del usuario no mata al servidor.
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            self.process = subprocess.Popen(
                [executable, *config.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self._log, cwd=str(cwd), env=env, **kwargs,
            )
        except OSError as error:
            self._log.close()
            raise MCPError(f"no pude iniciar '{config.command}': {error}") from error
        self._write_lock = threading.Lock()
        threading.Thread(target=self._read_loop, name=f"mcp-{config.name}", daemon=True).start()

    def _send(self, message: Dict[str, Any]) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                assert self.process.stdin is not None
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                raise MCPError(self.close_reason or f"el servidor no acepta datos ({error})") from error

    def _read_loop(self) -> None:
        assert self.process.stdout is not None
        try:
            for raw in iter(self.process.stdout.readline, b""):
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue  # algunos servidores escriben logs en stdout
                self._dispatch(message)
        except (OSError, ValueError):
            pass
        try:
            code = self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            code = None
        if not self.closed:
            tail = self.log_tail()
            reason = f"el proceso del servidor terminó (código {code})"
            if tail:
                reason += f". Últimas líneas de {self.log_path.name}:\n{tail}"
            self._fail_all(reason)

    def log_tail(self, lines: int = 6) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 4000))
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            return ""
        text = text.rsplit("\n--- ", 1)[-1]
        rows = [row for row in text.splitlines()[1:] if row.strip()]
        return "\n".join(rows[-lines:])

    def close(self) -> None:
        self.closed = True
        try:
            if self.process.stdin:
                self.process.stdin.close()
        except Exception:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            kill_process_tree(self.process)
        try:
            self._log.close()
        except Exception:
            pass


class HttpPeer(_Peer):
    """Transporte Streamable HTTP."""

    def __init__(self, config: ServerConfig, on_request: Callable, on_notification: Callable) -> None:
        super().__init__(on_request, on_notification)
        self.url = config.url
        self.headers = dict(config.headers)
        self.session_id: Optional[str] = None
        self._client = httpx.Client(
            timeout=httpx.Timeout(max(config.tool_timeout, config.startup_timeout), connect=15.0),
            follow_redirects=True,
        )

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        headers.update(self.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _answered(self, request_id: Any) -> bool:
        box = self._pending.get(request_id)
        return box is None or not box.empty()

    def _send(self, message: Dict[str, Any]) -> None:
        is_request = "id" in message and "method" in message
        try:
            with self._client.stream("POST", self.url, json=message, headers=self._headers()) as response:
                session_id = response.headers.get("mcp-session-id")
                if session_id:
                    self.session_id = session_id
                if response.status_code in (202, 204):
                    return
                if response.status_code >= 400:
                    body = response.read().decode("utf-8", errors="replace").strip()[:400]
                    if is_request:
                        hint = " (revisá los headers de autenticación en mcp.json)" if response.status_code in (401, 403) else ""
                        raise MCPError(f"HTTP {response.status_code}: {body}{hint}")
                    return
                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" in content_type:
                    for _, data in iter_sse_events(response.iter_lines()):
                        try:
                            self._dispatch(json.loads(data))
                        except json.JSONDecodeError:
                            continue
                        if is_request and self._answered(message["id"]):
                            break
                else:
                    body = response.read()
                    if body.strip():
                        try:
                            self._dispatch(json.loads(body))
                        except json.JSONDecodeError as error:
                            raise MCPError(f"respuesta inválida del servidor: {body[:200]!r}") from error
        except httpx.HTTPError as error:
            raise MCPError(f"error de red con {self.url}: {error}") from error

    def close(self) -> None:
        self.closed = True
        if self.session_id:
            try:
                self._client.delete(self.url, headers=self._headers(), timeout=3.0)
            except Exception:
                pass
        self._client.close()


class SsePeer(_Peer):
    """Transporte HTTP+SSE clásico: GET con eventos + POST al endpoint que anuncia el servidor."""

    def __init__(self, config: ServerConfig, on_request: Callable, on_notification: Callable) -> None:
        super().__init__(on_request, on_notification)
        self.url = config.url
        self.headers = dict(config.headers)
        self._stream_client = httpx.Client(timeout=httpx.Timeout(None, connect=15.0), follow_redirects=True)
        self._post_client = httpx.Client(timeout=httpx.Timeout(config.tool_timeout, connect=15.0),
                                         follow_redirects=True)
        self._endpoint: Optional[str] = None
        self._endpoint_ready = threading.Event()
        threading.Thread(target=self._read_loop, name=f"mcp-sse-{config.name}", daemon=True).start()
        deadline = time.monotonic() + config.startup_timeout
        while not self._endpoint_ready.wait(0.2):
            if time.monotonic() > deadline:
                self.close()
                raise MCPError("el servidor SSE no anunció su endpoint a tiempo")
        if self._endpoint is None:
            raise MCPError(self.close_reason or "no se pudo abrir el stream SSE")

    def _read_loop(self) -> None:
        reason = "la conexión SSE se cerró"
        try:
            headers = {"Accept": "text/event-stream", **self.headers}
            with self._stream_client.stream("GET", self.url, headers=headers) as response:
                if response.status_code >= 400:
                    reason = f"HTTP {response.status_code} al abrir el stream SSE"
                else:
                    for event, data in iter_sse_events(response.iter_lines()):
                        if event == "endpoint":
                            self._endpoint = urljoin(self.url, data.strip())
                            self._endpoint_ready.set()
                        elif event == "message":
                            try:
                                self._dispatch(json.loads(data))
                            except json.JSONDecodeError:
                                continue
        except Exception as error:
            if not self.closed:
                reason = f"la conexión SSE se cortó: {error}"
        if not self.closed:
            self._fail_all(reason)
        self._endpoint_ready.set()

    def _send(self, message: Dict[str, Any]) -> None:
        if not self._endpoint:
            raise MCPError("el servidor SSE no tiene endpoint")
        try:
            response = self._post_client.post(
                self._endpoint, json=message, headers={"Content-Type": "application/json", **self.headers}
            )
        except httpx.HTTPError as error:
            raise MCPError(f"error de red con {self._endpoint}: {error}") from error
        if response.status_code >= 400:
            raise MCPError(f"HTTP {response.status_code}: {response.text[:300]}")

    def close(self) -> None:
        self.closed = True
        for client in (self._post_client, self._stream_client):
            try:
                client.close()
            except Exception:
                pass


# ───────────────────────── servidor ─────────────────────────

class MCPServer:
    def __init__(self, config: ServerConfig, root: Path) -> None:
        self.config = config
        self.name = config.name
        self.root = root
        self.status = STATUS_PENDING
        self.error = ""
        self.tools: List[Dict[str, Any]] = []
        self.instructions = ""
        self.server_info: Dict[str, Any] = {}
        self.ready = threading.Event()
        self._peer: Optional[_Peer] = None

    def _open_peer(self) -> _Peer:
        if self.config.transport == "stdio":
            return StdioPeer(self.config, self.root, self._on_request, self._on_notification)
        if self.config.transport == "http":
            return HttpPeer(self.config, self._on_request, self._on_notification)
        return SsePeer(self.config, self._on_request, self._on_notification)

    def connect(self) -> None:
        """Bloqueante: se llama desde un hilo en segundo plano."""
        self.status = STATUS_CONNECTING
        try:
            peer = self._open_peer()
            self._peer = peer
            init = peer.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": CLIENT_INFO,
            }, timeout=self.config.startup_timeout)
            peer.protocol_version = str(init.get("protocolVersion") or PROTOCOL_VERSION)
            peer.notify("notifications/initialized")
            self.server_info = init.get("serverInfo") or {}
            self.instructions = str(init.get("instructions") or "").strip()[:MAX_INSTRUCTIONS_CHARS]
            self.tools = self._list_tools()
            self.status = STATUS_CONNECTED
        except Exception as error:
            self.error = str(error) or error.__class__.__name__
            self.status = STATUS_FAILED
            self._close_peer()
        finally:
            self.ready.set()

    def _list_tools(self) -> List[Dict[str, Any]]:
        assert self._peer is not None
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            try:
                result = self._peer.request("tools/list", params, timeout=self.config.startup_timeout)
            except MCPError as error:
                if "-32601" in str(error):  # el servidor no tiene herramientas
                    return []
                raise
            tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[str, bool]:
        if self.status != STATUS_CONNECTED or self._peer is None:
            raise MCPError(f"el servidor {self.name} no está conectado ({self.error or self.status})")
        try:
            result = self._peer.request("tools/call", {"name": name, "arguments": arguments},
                                        timeout=self.config.tool_timeout)
        except MCPError as error:
            if self._peer is not None and self._peer.closed:
                self.status = STATUS_FAILED
                self.error = str(error)
            raise
        return format_tool_result(result), bool(result.get("isError"))

    def _on_request(self, method: str, params: Dict[str, Any]) -> Any:
        if method == "ping":
            return {}
        if method == "roots/list":
            return {"roots": [{"uri": self.root.as_uri(), "name": self.root.name or str(self.root)}]}
        raise _MethodNotFound(method)

    def _on_notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "notifications/tools/list_changed" and self.status == STATUS_CONNECTED:
            def reload() -> None:
                try:
                    self.tools = self._list_tools()
                except Exception:
                    pass

            threading.Thread(target=reload, daemon=True).start()

    def log_tail(self) -> str:
        return self._peer.log_tail() if isinstance(self._peer, StdioPeer) else ""

    def _close_peer(self) -> None:
        if self._peer is not None:
            try:
                self._peer.close()
            except Exception:
                pass
            self._peer = None

    def close(self) -> None:
        self._close_peer()
        if self.status != STATUS_FAILED:
            self.status = STATUS_CLOSED


# ───────────────────────── administrador ─────────────────────────

class MCPManager:
    """Carga la configuración, conecta los servidores en segundo plano y expone sus herramientas."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.servers: Dict[str, MCPServer] = {}
        self.config_files: List[Path] = []
        self.errors: List[str] = []
        self.untrusted: List[str] = []
        self._reported: set = set()

    # ───────────── configuración ─────────────

    def load(self, confirm: Callable[[str], bool]) -> None:
        configs: Dict[str, ServerConfig] = {}
        self.config_files = []
        self.errors = []
        self.untrusted = []

        if GLOBAL_CONFIG.is_file():
            data = _read_json(GLOBAL_CONFIG)
            if data is None:
                self.errors.append(f"{GLOBAL_CONFIG}: JSON inválido")
            else:
                servers, errors = parse_config(data, "global", GLOBAL_CONFIG)
                self.errors.extend(errors)
                self.config_files.append(GLOBAL_CONFIG)
                configs.update({s.name: s for s in servers})

        for relative in PROJECT_CONFIGS:
            path = (self.root / relative).resolve()
            if not path.is_file() or path == GLOBAL_CONFIG.resolve():
                continue
            data = _read_json(path)
            if data is None:
                self.errors.append(f"{path}: JSON inválido")
                continue
            servers, errors = parse_config(data, "proyecto", path)
            self.errors.extend(errors)
            if not servers:
                continue
            if not self._is_trusted(path, servers, confirm):
                self.untrusted.extend(s.name for s in servers)
                continue
            self.config_files.append(path)
            configs.update({s.name: s for s in servers})

        self.servers = {name: MCPServer(config, self.root) for name, config in configs.items()}

    def _is_trusted(self, path: Path, servers: List[ServerConfig], confirm: Callable[[str], bool]) -> bool:
        """Los servidores definidos por un proyecto ejecutan comandos: se piden confirmar una vez."""
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        store = _read_json(TRUST_FILE)
        store = store if isinstance(store, dict) else {}
        key = str(path)
        if store.get(key) == digest:
            return True
        listing = "\n".join(f"  • {s.name}: {s.summary()}" for s in servers)
        question = (
            f"Este proyecto define servidores MCP en {path.name}:\n{listing}\n"
            "Pueden ejecutar comandos en tu equipo. ¿Confiás en ellos y los inicio?"
        )
        if not confirm(question):
            return False
        store[key] = digest
        try:
            TRUST_FILE.parent.mkdir(parents=True, exist_ok=True)
            TRUST_FILE.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        return True

    # ───────────── ciclo de vida ─────────────

    def start(self) -> None:
        for server in self.servers.values():
            if server.status == STATUS_PENDING:
                threading.Thread(target=server.connect, name=f"mcp-connect-{server.name}", daemon=True).start()

    def pending(self) -> List[MCPServer]:
        return [s for s in self.servers.values() if s.status in (STATUS_PENDING, STATUS_CONNECTING)]

    def wait(self, timeout: Optional[float] = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        for server in list(self.servers.values()):
            while not server.ready.wait(0.2):
                if deadline is not None and time.monotonic() > deadline:
                    return

    def take_events(self) -> List[MCPServer]:
        """Servidores que terminaron de conectar (o fallaron) desde la última vez que se preguntó."""
        events = []
        for server in self.servers.values():
            if server.status in (STATUS_CONNECTED, STATUS_FAILED) and server.name not in self._reported:
                self._reported.add(server.name)
                events.append(server)
        return events

    def reload(self, confirm: Callable[[str], bool]) -> None:
        self.shutdown()
        self._reported.clear()
        self.load(confirm)
        self.start()

    def shutdown(self) -> None:
        for server in self.servers.values():
            server.close()

    # ───────────── herramientas ─────────────

    def connected(self) -> List[MCPServer]:
        return [s for s in self.servers.values() if s.status == STATUS_CONNECTED]

    def tools(self) -> List[Tuple[str, MCPServer, Dict[str, Any]]]:
        entries: List[Tuple[str, MCPServer, Dict[str, Any]]] = []
        seen: set = set()
        for server in self.connected():
            for tool in list(server.tools):
                exposed = exposed_tool_name(server.name, str(tool["name"]))
                if exposed in seen:
                    continue
                seen.add(exposed)
                entries.append((exposed, server, tool))
        return entries

    def instructions(self) -> str:
        blocks = [f"## {s.name}\n{s.instructions}" for s in self.connected() if s.instructions]
        return "\n\n".join(blocks)
