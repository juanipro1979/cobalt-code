"""Punto de entrada de los comandos `cobalt` y `mi-code`."""

from __future__ import annotations

import argparse
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from prompt_toolkit.completion import Completer, Completion
from rich.text import Text

from . import __app_name__, __version__
from .agent import Agent
from .config import (
    HISTORY_FILE,
    HOME_DIR,
    PROVIDERS,
    ConfigError,
    Settings,
    api_key_for,
    env_bool,
    env_str,
    load_env_files,
    ollama_reachable,
    secret_like,
)
from .firstrun import ensure_home
from .llm import LLMError, create_backend
from .mcp import MCPManager
from .memory import Memory, SessionStore
from .skills import SkillRegistry
from .tools import ToolError
from .ui import UI

COMMANDS = {
    "/help": "Muestra esta ayuda",
    "/model": "Muestra o cambia el modelo: /model <nombre>",
    "/models": "Lista los modelos disponibles (filtro opcional: /models qwen)",
    "/provider": "Muestra o cambia el proveedor: /provider <" + "|".join(PROVIDERS) + ">",
    "/memory": "Lo que Cobalt recuerda (/memory add · global · forget)",
    "/resume": "Lista las conversaciones guardadas o retoma una: /resume <número>",
    "/skills": "Lista las skills instaladas (/skills reload para recargarlas)",
    "/mcp": "Estado de los servidores MCP (/mcp tools · /mcp reload)",
    "/auto": "Activa o desactiva la aprobación automática [s/n/auto]",
    "/undo": "Deshace el último cambio que Cobalt hizo en un archivo",
    "/clear": "Empieza una conversación nueva (la anterior queda guardada)",
    "/config": "Muestra la configuración y los .env cargados",
    "/exit": "Salir",
}
EXIT_COMMANDS = {"/exit", "/quit", "/salir", "/q"}


def _fix_stdio() -> None:
    """Si la salida va a un archivo o pipe, forzamos UTF-8 para que no fallen los caracteres."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cobalt",
        description="Cobalt: agente de programación autónomo para tu terminal (Ollama + APIs compatibles con OpenAI).",
    )
    parser.add_argument("prompt", nargs="*", help="Mensaje inicial (opcional).")
    parser.add_argument("-p", "--print", dest="one_shot", action="store_true",
                        help="Resuelve el mensaje y sale, sin modo interactivo.")
    parser.add_argument("--provider", help="Proveedor: " + ", ".join(PROVIDERS) + ".")
    parser.add_argument("-m", "--model", help="Modelo a usar (por ejemplo qwen2.5-coder:7b).")
    parser.add_argument("-y", "--yes", "--auto", dest="auto", action="store_true",
                        help="Aprueba automáticamente ediciones y comandos.")
    parser.add_argument("-C", "--cwd", help="Carpeta del proyecto (por defecto, la actual).")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true",
                        help="Retoma la última conversación de esta carpeta.")
    parser.add_argument("-r", "--resume", nargs="?", const="", metavar="ID",
                        help="Retoma una conversación guardada (sin ID, muestra la lista).")
    parser.add_argument("--max-steps", type=int, help="Máximo de pasos herramienta→modelo por mensaje.")
    parser.add_argument("--no-mcp", action="store_true", help="No inicia los servidores MCP en esta sesión.")
    parser.add_argument("-v", "--version", action="version", version=f"{__app_name__} {__version__}")
    return parser


class SlashCompleter(Completer):
    """Autocompleta /comandos, nombres de proveedor y modelos."""

    def __init__(self, repl: "Repl") -> None:
        self.repl = repl

    def get_completions(self, document, complete_event) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        if " " not in text:
            for command, description in COMMANDS.items():
                if command.startswith(text.lower()):
                    yield Completion(command, start_position=-len(text), display_meta=description)
            for skill in self.repl.agent.skills.all():
                command = "/" + skill.name
                if command.lower().startswith(text.lower()) and command not in COMMANDS:
                    meta = "skill · " + (skill.description[:60] if skill.description else "")
                    yield Completion(command, start_position=-len(text), display_meta=meta)
            return
        command, _, argument = text.partition(" ")
        subcommands = {"/mcp": ("tools", "reload"), "/skills": ("reload",), "/memory": ("add", "global", "forget")}
        if command in subcommands:
            for option in subcommands[command]:
                if option.startswith(argument.lower()):
                    yield Completion(option, start_position=-len(argument))
        elif command == "/provider":
            for name in PROVIDERS:
                if name.startswith(argument.lower()):
                    yield Completion(name, start_position=-len(argument), display_meta=PROVIDERS[name].label)
        elif command == "/model" and self.repl.models_cache:
            for model in self.repl.models_cache:
                if argument.lower() in model.lower():
                    yield Completion(model, start_position=-len(argument))


class Repl:
    def __init__(self, agent: Agent, ui: UI, settings: Settings) -> None:
        self.agent = agent
        self.ui = ui
        self.settings = settings
        self.models_cache: Optional[List[str]] = None
        self.session = self._make_session()

    # ───────────── entrada ─────────────

    def _make_session(self):
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None
        try:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
            from prompt_toolkit.history import FileHistory
            from prompt_toolkit.key_binding import KeyBindings
            from prompt_toolkit.styles import Style

            HOME_DIR.mkdir(parents=True, exist_ok=True)
            bindings = KeyBindings()

            @bindings.add("escape", "enter")
            def _newline(event) -> None:  # Alt+Enter: nueva línea
                event.current_buffer.insert_text("\n")

            style = Style.from_dict({
                "prompt": "bold #3b82f6",
                "continuation": "#1d4ed8",
                "bottom-toolbar": "noreverse bg:#0b1a33 #93c5fd",
                "toolbar.brand": "bg:#2563eb #ffffff bold",
                "toolbar.auto": "bg:#0b1a33 #fbbf24",
                "completion-menu.completion": "bg:#0f172a #cbd5e1",
                "completion-menu.completion.current": "bg:#2563eb #ffffff",
                "completion-menu.meta.completion": "bg:#0f172a #64748b",
                "completion-menu.meta.completion.current": "bg:#1d4ed8 #e0f2fe",
                "auto-suggestion": "#475569",
            })
            return PromptSession(
                history=FileHistory(str(HISTORY_FILE)),
                auto_suggest=AutoSuggestFromHistory(),
                completer=SlashCompleter(self),
                complete_while_typing=True,
                key_bindings=bindings,
                style=style,
                bottom_toolbar=self._toolbar,
                prompt_continuation=lambda width, line_number, wrap_count: [("class:continuation", "… ".rjust(width))],
            )
        except Exception:
            return None

    def _toolbar(self):
        backend = self.agent.backend
        cwd = str(self.agent.root)
        if len(cwd) > 40:
            cwd = "…" + cwd[-39:]
        mode = ("class:toolbar.auto", " permisos: auto ") if self.agent.state.auto_approve else ("", " permisos: preguntar ")
        parts = [
            ("class:toolbar.brand", " ◆ Cobalt "),
            ("", f" {backend.provider} · {backend.model} ·"),
            mode,
        ]
        mcp = self.agent.mcp
        if mcp is not None and mcp.servers:
            connected = len(mcp.connected())
            parts.append(("", f"· mcp {connected}/{len(mcp.servers)} "))
        if len(self.agent.skills):
            parts.append(("", f"· skills {len(self.agent.skills)} "))
        parts.append(("", f"· {cwd} "))
        return parts

    def _read(self) -> str:
        if self.session is not None:
            return self.session.prompt([("class:prompt", "❯ ")])
        self.ui.console.print(Text("❯ ", style="brand"), end="")
        return input()

    def _prefetch_models(self) -> None:
        def work() -> None:
            try:
                self.models_cache = self.agent.backend.list_models()
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    # ───────────── bucle principal ─────────────

    def run(self, initial: Optional[str] = None, resumed: Optional[Dict[str, Any]] = None,
            pick_session: bool = False) -> int:
        mcp_count = len(self.agent.mcp.servers) if self.agent.mcp is not None else 0
        memory_counts = self.agent.memory.counts() if self.agent.memory is not None else None
        self.ui.banner(PROVIDERS[self.settings.provider].label, self.agent.backend.model,
                       self.agent.root, self.agent.state.auto_approve,
                       skills_count=len(self.agent.skills), mcp_count=mcp_count, memory_counts=memory_counts)
        if resumed is not None:
            announce_resume(self.ui, resumed)
        elif pick_session:
            self._resume_command("")
        self._prefetch_models()
        if initial:
            self.ui.console.print(Text.assemble(("❯ ", "brand"), initial))
            self._handle(initial)
        while True:
            try:
                line = self._read()
            except KeyboardInterrupt:
                self.ui.note("(Ctrl+D o /exit para salir)")
                continue
            except EOFError:
                break
            line = (line or "").strip()
            if not line:
                continue
            if not self._handle(line):
                break
        self.ui.goodbye()
        return 0

    def _handle(self, line: str) -> bool:
        """Procesa una entrada. Devuelve False si hay que salir."""
        if line.startswith("/") and not line.startswith("//"):
            return self._command(line)
        if line.startswith("!"):
            self._shell(line[1:].strip())
            return True
        if line.startswith("#") and "\n" not in line:
            self._remember(line.lstrip("#").strip(), "project")
            return True
        self.ui.console.print()
        try:
            self.agent.run_turn(line)
        except KeyboardInterrupt:
            self.ui.warn("Cancelado.")
        return True

    def _shell(self, command: str) -> None:
        if not command:
            self.ui.note("Uso: !<comando>   por ejemplo: !git status")
            return
        try:
            output = self.agent.toolbox.run_user_command(command)
        except ToolError as error:
            self.ui.error(str(error))
            return
        self.agent.add_context(f"[El usuario ejecutó en su terminal: `{command}`]\n{output}")
        self.ui.note("La salida se agregó como contexto para tu próximo mensaje.")

    # ───────────── /comandos ─────────────

    def _command(self, line: str) -> bool:
        name, _, argument = line.partition(" ")
        name = name.lower()
        argument = argument.strip()
        backend = self.agent.backend

        if name in EXIT_COMMANDS:
            return False
        if name in ("/help", "/ayuda", "/?"):
            self.ui.help(COMMANDS)
        elif name == "/clear":
            self.agent.reset()
            self.ui.success("Conversación nueva. La anterior quedó guardada (/resume).")
        elif name in ("/memory", "/memoria"):
            self._memory_command(argument)
        elif name in ("/resume", "/retomar"):
            self._resume_command(argument)
        elif name == "/auto":
            self.agent.state.auto_approve = not self.agent.state.auto_approve
            if self.agent.state.auto_approve:
                self.ui.warn("Modo auto activado: edito archivos y corro comandos sin preguntar.")
            else:
                self.ui.success("Modo auto desactivado: vuelvo a pedir confirmación [s/n/auto].")
        elif name == "/model":
            if not argument:
                self.ui.note(f"Modelo actual: {backend.model}  ({backend.provider}). Cambialo con /model <nombre>.")
            else:
                backend.model = argument
                self.settings.model = argument
                self.ui.success(f"Modelo cambiado a {argument}.")
        elif name == "/models":
            try:
                with self.ui.console.status(Text("Buscando modelos…", style="brand.light"), spinner="dots",
                                            spinner_style="brand"):
                    models = backend.list_models()
            except LLMError as error:
                self.ui.error(str(error))
                return True
            self.models_cache = models
            if argument:
                models = [m for m in models if argument.lower() in m.lower()]
            self.ui.list_models(models, backend.model)
        elif name == "/provider":
            self._switch_provider(argument)
        elif name == "/undo":
            message = self.agent.toolbox.undo()
            if message is None:
                self.ui.note("No hay cambios para deshacer.")
            else:
                self.ui.success(message)
                self.agent.add_context(f"[El usuario deshizo tu último cambio: {message}]")
        elif name == "/config":
            self._show_config()
        elif name == "/skills":
            if argument.lower() == "reload":
                self.agent.skills.load()
                self.agent.refresh_system_prompt()
                self.ui.success(f"Skills recargadas: {len(self.agent.skills)}.")
            self.ui.list_skills(self.agent.skills.all(), self.agent.skills.directories)
        elif name == "/mcp":
            self._mcp_command(argument.lower())
        elif self.agent.skills.get(name[1:]) is not None:
            self._invoke_skill(name[1:], argument)
        else:
            self.ui.warn(f"Comando desconocido: {name}. Escribí /help para ver los disponibles.")
        return True

    def _remember(self, text: str, scope: str) -> None:
        memory = self.agent.memory
        if memory is None:
            self.ui.note("La memoria está desactivada en esta sesión.")
            return
        if not text:
            self.ui.note("Uso: #<texto>  ·  /memory add <texto>  ·  /memory global <texto>")
            return
        try:
            entry, created, target = memory.remember(text, scope)
        except (OSError, ValueError) as error:
            self.ui.error(f"No pude guardar el recuerdo: {error}")
            return
        if created:
            self.ui.success(f"Guardado en la memoria {target.label} como {entry.id}.")
        else:
            self.ui.note(f"Ya estaba guardado como {entry.id}.")

    def _memory_command(self, argument: str) -> None:
        memory = self.agent.memory
        if memory is None:
            self.ui.note("La memoria está desactivada en esta sesión.")
            return
        sub, _, rest = argument.partition(" ")
        sub, rest = sub.lower(), rest.strip()
        if not sub:
            project, global_ = memory.entries()
            self.ui.show_memory(project, global_, memory.project.path, memory.global_.path)
        elif sub in ("add", "agregar", "proyecto", "project"):
            self._remember(rest, "project")
        elif sub == "global":
            self._remember(rest, "global")
        elif sub in ("forget", "olvidar", "borrar", "rm"):
            try:
                entry, target = memory.forget(rest)
            except (OSError, ValueError) as error:
                self.ui.error(str(error))
                return
            self.ui.success(f"Borrado {entry.id} de la memoria {target.label}: {entry.text}")
        else:
            self.ui.warn("Uso: /memory · /memory add <texto> · /memory global <texto> · /memory forget <P1|G1>")

    def _resume_command(self, argument: str) -> None:
        store = self.agent.sessions
        if store is None:
            self.ui.note("Guardar conversaciones está desactivado (COBALT_SESSIONS=0).")
            return
        if not argument:
            self.ui.list_sessions(store.list(), self.agent.session_id)
            return
        try:
            data = store.load(argument)
        except ValueError as error:
            self.ui.error(str(error))
            return
        self.agent.load_session(data)
        announce_resume(self.ui, data)

    def _invoke_skill(self, name: str, arguments: str) -> None:
        skill = self.agent.skills.get(name)
        if skill is None:
            return
        self.ui.note(f"Usando la skill {skill.name} ({skill.source})")
        message = f"[El usuario invocó la skill /{skill.name}]\n\n{self.agent.skills.render(skill, arguments)}"
        if not arguments:
            message += "\n\nSeguí las instrucciones de la skill."
        self.ui.console.print()
        try:
            self.agent.run_turn(message)
        except KeyboardInterrupt:
            self.ui.warn("Cancelado.")

    def _mcp_command(self, argument: str) -> None:
        mcp = self.agent.mcp
        if mcp is None:
            self.ui.note("MCP no está disponible en esta sesión.")
            return
        if argument == "reload":
            mcp.reload(self.ui.confirm)
            self.agent.refresh_system_prompt()
            self.ui.success(f"Configuración MCP recargada: {len(mcp.servers)} servidores, conectando…")
        elif argument == "tools":
            entries = [(server.name, str(tool["name"]), str(tool.get("description") or ""))
                       for _, server, tool in mcp.tools()]
            self.ui.show_mcp_tools(entries)
            return
        elif argument:
            self.ui.warn("Uso: /mcp · /mcp tools · /mcp reload")
            return
        self.ui.show_mcp(list(mcp.servers.values()), mcp.config_files, mcp.errors, mcp.untrusted)

    def _switch_provider(self, argument: str) -> None:
        if not argument:
            current = self.agent.backend.provider
            self.ui.note(f"Proveedor actual: {PROVIDERS[current].label}. Opciones: {', '.join(PROVIDERS)}")
            return
        name, _, model = argument.partition(" ")
        try:
            new_settings = self.settings.switch_provider(name, model.strip() or None)
            with self.ui.console.status(Text("Conectando…", style="brand.light"), spinner="dots",
                                        spinner_style="brand"):
                new_backend = create_backend(new_settings)
        except (ConfigError, LLMError) as error:
            self.ui.error(str(error))
            return
        new_settings.model = new_backend.model
        new_settings.auto_approve = self.agent.state.auto_approve
        self.settings = new_settings
        self.agent.settings = new_settings
        self.agent.backend = new_backend
        self.models_cache = None
        self._prefetch_models()
        self.ui.success(f"Ahora uso {PROVIDERS[new_settings.provider].label} · {new_backend.model}")

    def _show_config(self) -> None:
        backend = self.agent.backend
        rows = [
            ("proveedor", PROVIDERS[backend.provider].label),
            ("modelo", backend.model),
            ("endpoint", backend.describe()),
            ("carpeta", str(self.agent.root)),
            ("permisos", "auto" if self.agent.state.auto_approve else "preguntar [s/n/auto]"),
            ("máx. pasos", str(self.settings.max_steps)),
            ("timeout modelo", f"{self.settings.request_timeout:.0f}s"),
            ("timeout comandos", f"{self.settings.command_timeout}s"),
            ("contexto", f"{self.settings.context_chars:,} caracteres"),
            ("config global", str(HOME_DIR / ".env")),
            ("skills", str(len(self.agent.skills))),
            ("mcp", f"{len(self.agent.mcp.connected())}/{len(self.agent.mcp.servers)} conectados"
             if self.agent.mcp is not None else "desactivado"),
            ("memoria", str(self.agent.memory.project.path) if self.agent.memory is not None else "desactivada"),
            ("conversaciones", str(self.agent.sessions.dir) if self.agent.sessions is not None else "no se guardan"),
        ]
        keys = {name: bool(api_key_for(name)) for name in PROVIDERS if PROVIDERS[name].key_envs and name != "custom"}
        self.ui.show_config(rows, keys, self.settings.env_files)


def announce_resume(ui: UI, data: Dict[str, Any]) -> None:
    messages = [m for m in data.get("messages", []) if isinstance(m, dict)]
    count = sum(1 for m in messages if m.get("role") in ("user", "assistant"))
    last_reply = next((str(m.get("content")) for m in reversed(messages)
                       if m.get("role") == "assistant" and m.get("content")), "")
    ui.show_resumed(str(data.get("title") or ""), count, str(data.get("updated") or ""), last_reply)


def _setup_hint(settings: Settings) -> Optional[str]:
    """En la primera vez sin API keys ni Ollama, explica dónde configurarlo en vez de fallar al primer mensaje."""
    if settings.provider != "ollama" or env_str("COBALT_PROVIDER"):
        return None
    if any(api_key_for(name) for name in PROVIDERS if name not in ("ollama", "custom")):
        return None
    if ollama_reachable(settings.ollama_host):
        return None
    return (
        "No encontré Ollama corriendo ni ninguna API key.\n"
        f"Abrí {HOME_DIR / '.env'} y completá una, por ejemplo GEMINI_API_KEY=... "
        "(gratis en https://aistudio.google.com/apikey) o GROQ_API_KEY=... (https://console.groq.com/keys).\n"
        "O instalá Ollama (https://ollama.com) y bajá un modelo: ollama pull qwen2.5-coder:7b"
    )


def main(argv: Optional[List[str]] = None) -> int:
    _fix_stdio()
    args = build_parser().parse_args(argv)
    ui = UI()

    if args.cwd:
        try:
            os.chdir(Path(args.cwd).expanduser())
        except OSError as error:
            ui.error(f"No pude entrar a {args.cwd}: {error}")
            return 2

    first_run = ensure_home()
    if first_run:
        ui.note(f"Primera vez: creé tu configuración en {HOME_DIR} (API keys en .env, servidores en mcp.json, skills/).")

    before = set(os.environ)
    env_files = load_env_files()
    injected = secret_like(set(os.environ) - before)

    try:
        settings = Settings.from_env(
            provider=args.provider,
            model=args.model,
            auto_approve=args.auto,
            env_files=env_files,
            injected_secrets=injected,
            max_steps=args.max_steps,
        )
        backend = create_backend(settings)
    except ConfigError as error:
        ui.error(str(error))
        return 2
    settings.model = backend.model
    hint = _setup_hint(settings)
    if hint:
        ui.warn(hint)

    root = Path.cwd()
    skills = SkillRegistry(root)
    skills.load()
    mcp = MCPManager(root)
    if not args.no_mcp:
        mcp.load(ui.confirm)
        for problem in mcp.errors:
            ui.warn(f"mcp.json: {problem}")
        mcp.start()
    memory = Memory(root)
    sessions = SessionStore(root) if env_bool("COBALT_SESSIONS", True) else None

    agent = Agent(backend, settings, ui, root=root, skills=skills, mcp=mcp, memory=memory, sessions=sessions)
    prompt_text = " ".join(args.prompt).strip()

    resumed: Optional[Dict[str, Any]] = None
    pick_session = args.resume == "" and not args.cont
    if args.cont or args.resume:
        if sessions is None:
            ui.warn("COBALT_SESSIONS=0: las conversaciones no se guardan, no hay nada para retomar.")
        else:
            try:
                resumed = sessions.load("" if args.cont else args.resume)
                agent.load_session(resumed)
            except ValueError as error:
                ui.warn(f"{error} Empiezo una conversación nueva.")
                resumed = None

    try:
        if args.one_shot:
            if not prompt_text and not sys.stdin.isatty():
                prompt_text = sys.stdin.read().strip()
            if not prompt_text:
                ui.error("Falta el mensaje. Uso: cobalt -p \"explicame este proyecto\"")
                return 2
            try:
                agent.run_turn(prompt_text)
            except KeyboardInterrupt:
                ui.warn("Cancelado.")
                return 130
            return 0

        try:
            return Repl(agent, ui, settings).run(initial=prompt_text or None, resumed=resumed,
                                                 pick_session=pick_session)
        except KeyboardInterrupt:
            ui.goodbye()
            return 130
    finally:
        agent.close()


if __name__ == "__main__":
    raise SystemExit(main())
