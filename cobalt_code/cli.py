"""Entry point of the `cobalt` command (also installed as `cobalt-code` and `mi-code`)."""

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
    EFFORT_DESCRIPTIONS,
    EFFORT_LEVELS,
    HISTORY_FILE,
    HOME_DIR,
    PROVIDERS,
    ConfigError,
    Settings,
    api_key_for,
    env_bool,
    env_model_override,
    env_str,
    load_env_files,
    normalize_effort,
    ollama_reachable,
    save_choice,
    save_effort,
    secret_like,
)
from .firstrun import ensure_home
from .llm import LLMError, create_backend, is_chat_model
from .mcp import MCPManager
from .memory import Memory, SessionStore
from .picker import PickItem, can_pick, pick
from .skills import SkillRegistry
from .tools import ToolError
from .ui import UI

COMMANDS = {
    "/help": "Show this help",
    "/model": "Pick a model from the list (or /model <name>)",
    "/models": "Same picker; /models <filter> pre-filters, /models all also shows non-chat models",
    "/provider": "Pick a provider and then a model (or /provider <" + "|".join(PROVIDERS) + ">)",
    "/effort": "Pick how hard the model thinks (or /effort <" + "|".join(EFFORT_LEVELS) + ">)",
    "/memory": "What Cobalt remembers (/memory add · global · forget)",
    "/resume": "Pick a saved conversation to resume (or /resume <number>)",
    "/skills": "List the installed skills (/skills reload reloads them)",
    "/mcp": "Status of the MCP servers (/mcp tools · /mcp reload)",
    "/auto": "Turn automatic approval on or off [y/n/auto]",
    "/undo": "Undo the last file change Cobalt made",
    "/clear": "Start a new conversation (the previous one stays saved)",
    "/config": "Show the configuration and the loaded .env files",
    "/exit": "Quit",
}
EXIT_COMMANDS = {"/exit", "/quit", "/salir", "/q"}


def _fix_stdio() -> None:
    """When output goes to a file or a pipe, force UTF-8 so characters never fail."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _effort_arg(value: str) -> str:
    try:
        return normalize_effort(value)
    except ConfigError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cobalt",
        description="Cobalt: an autonomous coding agent for your terminal (Ollama + OpenAI-compatible APIs).",
    )
    parser.add_argument("prompt", nargs="*", help="Initial message (optional).")
    parser.add_argument("-p", "--print", dest="one_shot", action="store_true",
                        help="Answer the message and exit, without interactive mode.")
    parser.add_argument("--provider", help="Provider: " + ", ".join(PROVIDERS) + ".")
    parser.add_argument("-m", "--model", help="Model to use (for example qwen2.5-coder:7b).")
    parser.add_argument("-e", "--effort", type=_effort_arg, metavar="LEVEL",
                        help="How hard the model thinks: " + ", ".join(EFFORT_LEVELS) + " (default: auto).")
    parser.add_argument("-y", "--yes", "--auto", dest="auto", action="store_true",
                        help="Approve edits and commands automatically.")
    parser.add_argument("-C", "--cwd", help="Project folder (default: the current one).")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true",
                        help="Resume the latest conversation in this folder.")
    parser.add_argument("-r", "--resume", nargs="?", const="", metavar="ID",
                        help="Resume a saved conversation (without an ID, pick one from a list).")
    parser.add_argument("--max-steps", type=int, help="Maximum tool→model steps per message.")
    parser.add_argument("--no-mcp", action="store_true", help="Do not start the MCP servers in this session.")
    parser.add_argument("-v", "--version", action="version", version=f"{__app_name__} {__version__}")
    return parser


class SlashCompleter(Completer):
    """Completes /commands, provider names and models."""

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
        subcommands = {"/mcp": ("tools", "reload"), "/skills": ("reload",), "/memory": ("add", "global", "forget"),
                       "/models": ("all",)}
        if command in subcommands:
            for option in subcommands[command]:
                if option.startswith(argument.lower()):
                    yield Completion(option, start_position=-len(argument))
        elif command == "/effort":
            for level in EFFORT_LEVELS:
                if level.startswith(argument.lower()):
                    yield Completion(level, start_position=-len(argument), display_meta=EFFORT_DESCRIPTIONS[level])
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
        self._cache_owner: Optional[Any] = None
        self.session = self._make_session()

    # ───────────── input ─────────────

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
            def _newline(event) -> None:  # Alt+Enter: new line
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
        if self.agent.state.auto_approve:
            mode = ("class:toolbar.auto", " permissions: auto ")
        else:
            mode = ("", " permissions: ask ")
        parts = [
            ("class:toolbar.brand", " ◆ Cobalt "),
            ("", f" {backend.provider} · {backend.model} · effort {backend.effort} ·"),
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
        backend = self.agent.backend

        def work() -> None:
            try:
                models = backend.list_models()
            except Exception:
                return
            if self.agent.backend is backend:  # ignore results for a provider we already left
                self.models_cache = models
                self._cache_owner = backend

        threading.Thread(target=work, daemon=True).start()

    # ───────────── main loop ─────────────

    def run(self, initial: Optional[str] = None, resumed: Optional[Dict[str, Any]] = None,
            pick_session: bool = False) -> int:
        mcp_count = len(self.agent.mcp.servers) if self.agent.mcp is not None else 0
        memory_counts = self.agent.memory.counts() if self.agent.memory is not None else None
        self.ui.banner(PROVIDERS[self.settings.provider].label, self.agent.backend.model,
                       self.agent.root, self.agent.state.auto_approve, effort=self.agent.backend.effort,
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
                self.ui.note("(Ctrl+D or /exit to quit)")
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
        """Process one input. Return False when it is time to quit."""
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
            self.ui.warn("Cancelled.")
        return True

    def _shell(self, command: str) -> None:
        if not command:
            self.ui.note("Usage: !<command>   for example: !git status")
            return
        try:
            output = self.agent.toolbox.run_user_command(command)
        except ToolError as error:
            self.ui.error(str(error))
            return
        self.agent.add_context(f"[The user ran this in their terminal: `{command}`]\n{output}")
        self.ui.note("The output was added as context for your next message.")

    # ───────────── /commands ─────────────

    def _command(self, line: str) -> bool:
        name, _, argument = line.partition(" ")
        name = name.lower()
        argument = argument.strip()

        if name in EXIT_COMMANDS:
            return False
        if name in ("/help", "/ayuda", "/?"):
            self.ui.help(COMMANDS)
        elif name == "/clear":
            self.agent.reset()
            self.ui.success("New conversation. The previous one was saved (/resume).")
        elif name in ("/memory", "/memoria"):
            self._memory_command(argument)
        elif name in ("/resume", "/retomar"):
            self._resume_command(argument)
        elif name == "/auto":
            self.agent.state.auto_approve = not self.agent.state.auto_approve
            if self.agent.state.auto_approve:
                self.ui.warn("Auto mode on: I edit files and run commands without asking.")
            else:
                self.ui.success("Auto mode off: I ask for confirmation again [y/n/auto].")
        elif name == "/model":
            if argument:
                self._set_model(argument)
            else:
                self._pick_model()
        elif name == "/models":
            if argument.lower() == "all":
                self._pick_model(show_all=True)
            else:
                self._pick_model(query=argument)
        elif name == "/provider":
            self._provider_command(argument)
        elif name in ("/effort", "/esfuerzo"):
            self._effort_command(argument)
        elif name == "/undo":
            message = self.agent.toolbox.undo()
            if message is None:
                self.ui.note("Nothing to undo.")
            else:
                self.ui.success(message)
                self.agent.add_context(f"[The user undid your last change: {message}]")
        elif name == "/config":
            self._show_config()
        elif name == "/skills":
            if argument.lower() == "reload":
                self.agent.skills.load()
                self.agent.refresh_system_prompt()
                self.ui.success(f"Skills reloaded: {len(self.agent.skills)}.")
            self.ui.list_skills(self.agent.skills.all(), self.agent.skills.directories)
        elif name == "/mcp":
            self._mcp_command(argument.lower())
        elif self.agent.skills.get(name[1:]) is not None:
            self._invoke_skill(name[1:], argument)
        else:
            self.ui.warn(f"Unknown command: {name}. Type /help to see the available ones.")
        return True

    # ───────────── models and providers ─────────────

    def _fetch_models(self) -> Optional[List[str]]:
        backend = self.agent.backend
        if self.models_cache is not None and self._cache_owner is backend:
            return self.models_cache
        try:
            with self.ui.console.status(Text("Fetching models…", style="brand.light"), spinner="dots",
                                        spinner_style="brand"):
                models = backend.list_models()
        except LLMError as error:
            self.ui.error(str(error))
            self.ui.note("You can still set a model by name: /model <name>")
            return None
        self.models_cache = models
        self._cache_owner = backend
        return models

    def _pick_model(self, query: str = "", show_all: bool = False) -> None:
        backend = self.agent.backend
        models = self._fetch_models()
        if models is None:
            return
        chat = list(models) if show_all else [m for m in models if is_chat_model(m)]
        hidden = len(models) - len(chat)
        if backend.model and backend.model not in chat:
            chat.insert(0, backend.model)
        label = PROVIDERS[backend.provider].label
        if not can_pick():
            shown = [m for m in chat if query.lower() in m.lower()] if query else chat
            self.ui.list_models(shown, backend.model, hint="Switch with /model <name>.")
            return
        if not chat:
            self.ui.note(f"{label} returned no models. Set one by name: /model <name>")
            return
        items = [PickItem(m, m, "current" if m == backend.model else "", current=m == backend.model) for m in chat]
        note = ""
        if hidden:
            note = f"{hidden} non-chat models hidden (embeddings, audio, images…) · /models all shows them"
        choice = pick(f"Select a model · {label}", items, allow_custom=True,
                      custom_hint="use “{}” as the model name", note=note, query=query)
        if choice is None:
            self.ui.note(f"Model unchanged: {backend.model}")
            return
        if choice == backend.model:
            self.ui.note(f"Still using {backend.model}.")
            self._remember_choice(announce=False)
            return
        self._set_model(choice)

    def _set_model(self, name: str) -> None:
        name = name.strip()
        if not name:
            return
        self.agent.backend.model = name
        self.settings.model = name
        self.ui.success(f"Model: {name} ({PROVIDERS[self.agent.backend.provider].label})")
        self._remember_choice()

    def _remember_choice(self, announce: bool = True) -> None:
        backend = self.agent.backend
        try:
            save_choice(backend.provider, backend.model)
        except OSError as error:
            self.ui.warn(f"Could not save it as the default: {error}")
            return
        override = env_model_override(backend.provider)
        configured = env_str("COBALT_PROVIDER")
        if configured and configured.lower() != backend.provider:
            self.ui.note(f"COBALT_PROVIDER={configured} in your .env still picks the provider on startup.")
        elif override:
            self.ui.note(f"{override} in your .env still sets the model on startup; this choice is for this session.")
        elif announce:
            self.ui.note("Saved as the default for your next sessions.")

    def _provider_status(self, name: str) -> str:
        preset = PROVIDERS[name]
        if name == "ollama":
            return "running" if ollama_reachable(self.settings.ollama_host) else "not running (start the Ollama app)"
        if name == "custom":
            return "CUSTOM_BASE_URL set" if env_str("CUSTOM_BASE_URL") else "needs CUSTOM_BASE_URL in your .env"
        return "API key found" if api_key_for(name) else f"needs {preset.key_envs[0]} in your .env"

    def _provider_command(self, argument: str) -> None:
        current = self.agent.backend.provider
        if argument:
            name, _, model = argument.partition(" ")
            if self._switch_provider(name, model.strip() or None) and not model.strip() and can_pick():
                self._pick_model()
            return
        if not can_pick():
            self.ui.note(f"Current provider: {PROVIDERS[current].label}. Options: {', '.join(PROVIDERS)}")
            self.ui.note("Switch with /provider <name> [model].")
            return
        with self.ui.console.status(Text("Checking providers…", style="brand.light"), spinner="dots",
                                    spinner_style="brand"):
            items = [PickItem(name, PROVIDERS[name].label, self._provider_status(name), current=name == current)
                     for name in PROVIDERS]
        choice = pick("Select a provider", items)
        if choice is None:
            self.ui.note(f"Provider unchanged: {PROVIDERS[current].label}")
            return
        if choice != current and not self._switch_provider(choice):
            return
        self._pick_model()

    def _switch_provider(self, name: str, model: Optional[str] = None) -> bool:
        try:
            new_settings = self.settings.switch_provider(name, model)
            with self.ui.console.status(Text("Connecting…", style="brand.light"), spinner="dots",
                                        spinner_style="brand"):
                new_backend = create_backend(new_settings)
        except (ConfigError, LLMError) as error:
            self.ui.error(str(error))
            return False
        new_settings.model = new_backend.model
        new_settings.auto_approve = self.agent.state.auto_approve
        self.settings = new_settings
        self.agent.settings = new_settings
        self.agent.backend = new_backend
        self.models_cache = None
        self._cache_owner = None
        self.ui.success(f"Now using {PROVIDERS[new_settings.provider].label} · {new_backend.model}")
        self._remember_choice(announce=False)
        self._prefetch_models()
        return True

    # ───────────── reasoning effort ─────────────

    def _effort_command(self, argument: str) -> None:
        current = self.agent.backend.effort
        if argument:
            try:
                level = normalize_effort(argument)
            except ConfigError as error:
                self.ui.warn(str(error))
                return
            self._set_effort(level)
            return
        if not can_pick():
            for level in EFFORT_LEVELS:
                marker = "●" if level == current else " "
                self.ui.note(f"{marker} {level:<7} {EFFORT_DESCRIPTIONS[level]}")
            self.ui.note("Switch with /effort <level>.")
            return
        items = [PickItem(level, level, EFFORT_DESCRIPTIONS[level], current=level == current)
                 for level in EFFORT_LEVELS]
        choice = pick(f"Select the effort · {self.agent.backend.model}", items,
                      note="More effort: better answers on hard tasks, but slower and more tokens.")
        if choice is None:
            self.ui.note(f"Effort unchanged: {current}")
            return
        self._set_effort(choice)

    def _set_effort(self, level: str) -> None:
        self.agent.backend.effort = level
        self.settings.effort = level
        self.agent.settings.effort = level
        self.ui.success(f"Effort: {level} · {EFFORT_DESCRIPTIONS[level]}")
        try:
            save_effort(level)
        except OSError as error:
            self.ui.warn(f"Could not save it as the default: {error}")
            return
        configured = env_str("COBALT_EFFORT")
        if configured:
            self.ui.note(f"COBALT_EFFORT={configured} in your .env still sets the effort on startup; "
                         "this choice is for this session.")
        else:
            self.ui.note("Saved as the default for your next sessions.")

    # ───────────── memory, sessions, skills, MCP ─────────────

    def _remember(self, text: str, scope: str) -> None:
        memory = self.agent.memory
        if memory is None:
            self.ui.note("Memory is turned off in this session.")
            return
        if not text:
            self.ui.note("Usage: #<text>  ·  /memory add <text>  ·  /memory global <text>")
            return
        try:
            entry, created, target = memory.remember(text, scope)
        except (OSError, ValueError) as error:
            self.ui.error(f"Could not save the memory: {error}")
            return
        if created:
            self.ui.success(f"Saved to {target.label} memory as {entry.id}.")
        else:
            self.ui.note(f"Already saved as {entry.id}.")

    def _memory_command(self, argument: str) -> None:
        memory = self.agent.memory
        if memory is None:
            self.ui.note("Memory is turned off in this session.")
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
        elif sub in ("forget", "olvidar", "borrar", "rm", "delete"):
            try:
                entry, target = memory.forget(rest)
            except (OSError, ValueError) as error:
                self.ui.error(str(error))
                return
            self.ui.success(f"Deleted {entry.id} from {target.label} memory: {entry.text}")
        else:
            self.ui.warn("Usage: /memory · /memory add <text> · /memory global <text> · /memory forget <P1|G1>")

    def _resume_command(self, argument: str) -> None:
        store = self.agent.sessions
        if store is None:
            self.ui.note("Saving conversations is turned off (COBALT_SESSIONS=0).")
            return
        if not argument:
            sessions = store.list(limit=50)
            if not sessions or not can_pick():
                self.ui.list_sessions(sessions[:15], self.agent.session_id)
                return
            items = []
            for session in sessions:
                when = session.updated.replace("T", " ")[:16]
                where = f"{session.provider}/{session.model}" if session.model else session.provider
                meta = f"{when} · {session.messages} msgs" + (f" · {where}" if where else "")
                items.append(PickItem(session.id, session.title, meta, current=session.id == self.agent.session_id))
            argument = pick("Resume a conversation", items) or ""
            if not argument:
                self.ui.note("Nothing resumed.")
                return
            if argument == self.agent.session_id:
                self.ui.note("That is the current conversation.")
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
        self.ui.note(f"Using the skill {skill.name} ({skill.source})")
        message = f"[The user invoked the skill /{skill.name}]\n\n{self.agent.skills.render(skill, arguments)}"
        if not arguments:
            message += "\n\nFollow the skill's instructions."
        self.ui.console.print()
        try:
            self.agent.run_turn(message)
        except KeyboardInterrupt:
            self.ui.warn("Cancelled.")

    def _mcp_command(self, argument: str) -> None:
        mcp = self.agent.mcp
        if mcp is None:
            self.ui.note("MCP is not available in this session.")
            return
        if argument == "reload":
            mcp.reload(self.ui.confirm)
            self.agent.refresh_system_prompt()
            self.ui.success(f"MCP configuration reloaded: {len(mcp.servers)} servers, connecting…")
        elif argument == "tools":
            entries = [(server.name, str(tool["name"]), str(tool.get("description") or ""))
                       for _, server, tool in mcp.tools()]
            self.ui.show_mcp_tools(entries)
            return
        elif argument:
            self.ui.warn("Usage: /mcp · /mcp tools · /mcp reload")
            return
        self.ui.show_mcp(list(mcp.servers.values()), mcp.config_files, mcp.errors, mcp.untrusted)

    def _show_config(self) -> None:
        backend = self.agent.backend
        rows = [
            ("provider", PROVIDERS[backend.provider].label),
            ("model", backend.model),
            ("effort", f"{backend.effort} · {EFFORT_DESCRIPTIONS.get(backend.effort, '')}"),
            ("endpoint", backend.describe()),
            ("folder", str(self.agent.root)),
            ("permissions", "auto" if self.agent.state.auto_approve else "ask [y/n/auto]"),
            ("max steps", str(self.settings.max_steps)),
            ("model timeout", f"{self.settings.request_timeout:.0f}s"),
            ("command timeout", f"{self.settings.command_timeout}s"),
            ("context", f"{self.settings.context_chars:,} characters"),
            ("global config", str(HOME_DIR / ".env")),
            ("skills", str(len(self.agent.skills))),
            ("mcp", f"{len(self.agent.mcp.connected())}/{len(self.agent.mcp.servers)} connected"
             if self.agent.mcp is not None else "off"),
            ("memory", str(self.agent.memory.project.path) if self.agent.memory is not None else "off"),
            ("conversations", str(self.agent.sessions.dir) if self.agent.sessions is not None else "not saved"),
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
    """On a first run with no API keys and no Ollama, explain where to configure them."""
    if settings.provider != "ollama" or env_str("COBALT_PROVIDER"):
        return None
    if any(api_key_for(name) for name in PROVIDERS if name not in ("ollama", "custom")):
        return None
    if ollama_reachable(settings.ollama_host):
        return None
    return (
        "Ollama is not running and no API key was found.\n"
        f"Open {HOME_DIR / '.env'} and fill in one, for example GEMINI_API_KEY=... "
        "(free at https://aistudio.google.com/apikey) or GROQ_API_KEY=... (https://console.groq.com/keys).\n"
        "Or install Ollama (https://ollama.com) and pull a model: ollama pull qwen2.5-coder:7b"
    )


def main(argv: Optional[List[str]] = None) -> int:
    _fix_stdio()
    args = build_parser().parse_args(argv)
    ui = UI()

    if args.cwd:
        try:
            os.chdir(Path(args.cwd).expanduser())
        except OSError as error:
            ui.error(f"Could not open {args.cwd}: {error}")
            return 2

    first_run = ensure_home()
    if first_run:
        ui.note(f"First run: created your configuration in {HOME_DIR} (API keys in .env, servers in mcp.json, skills/).")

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
            effort=args.effort,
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
            ui.warn("COBALT_SESSIONS=0: conversations are not saved, so there is nothing to resume.")
        else:
            try:
                resumed = sessions.load("" if args.cont else args.resume)
                agent.load_session(resumed)
            except ValueError as error:
                ui.warn(f"{error} Starting a new conversation.")
                resumed = None

    try:
        if args.one_shot:
            if not prompt_text and not sys.stdin.isatty():
                prompt_text = sys.stdin.read().strip()
            if not prompt_text:
                ui.error("The message is missing. Usage: cobalt -p \"explain this project\"")
                return 2
            try:
                agent.run_turn(prompt_text)
            except KeyboardInterrupt:
                ui.warn("Cancelled.")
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
