"""Cobalt terminal interface (rich): blue theme, banner, markdown, diffs and confirmations."""

from __future__ import annotations

import difflib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from rich import box
from rich.columns import Columns
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.segment import Segment
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from . import __version__


def _pick_code_theme() -> str:
    """'nord' is a bluish theme; if this Pygments version lacks it, use monokai."""
    try:
        from pygments.styles import get_style_by_name

        get_style_by_name("nord")
        return "nord"
    except Exception:
        return "monokai"


CODE_THEME = _pick_code_theme()
BORDER = "#2563eb"
BORDER_SOFT = "#1e40af"
GRADIENT = ("#1e3a8a", "#1e40af", "#1d4ed8", "#2563eb", "#3b82f6", "#60a5fa")

THEME = Theme({
    "brand": "bold #3b82f6",
    "brand.light": "#93c5fd",
    "brand.dim": "#1d4ed8",
    "accent": "#38bdf8",
    "muted": "#64748b",
    "ok": "#4ade80",
    "warn": "#fbbf24",
    "err": "bold #f87171",
    "tool": "bold #60a5fa",
    "tool.args": "#94a3b8",
    "diff.add": "#bbf7d0 on #14532d",
    "diff.del": "#fecaca on #7f1d1d",
    "diff.ctx": "#94a3b8",
    "diff.hunk": "bold #38bdf8",
    "diff.file": "bold #e2e8f0",
    "cmd.out": "#cbd5e1",
    "cmd.err": "#fca5a5",
    "markdown.h1": "bold #60a5fa",
    "markdown.h2": "bold #3b82f6",
    "markdown.h3": "bold #93c5fd",
    "markdown.h4": "bold #93c5fd",
    "markdown.code": "bold #7dd3fc",
    "markdown.link": "underline #60a5fa",
    "markdown.link_url": "#38bdf8",
    "markdown.item.bullet": "bold #3b82f6",
    "markdown.item.number": "bold #3b82f6",
    "markdown.block_quote": "italic #93c5fd",
    "markdown.hr": "#1e40af",
})

# "ANSI Shadow" style letters (6 rows each).
_LETTERS: Dict[str, List[str]] = {
    "C": [" ██████╗", "██╔════╝", "██║     ", "██║     ", "╚██████╗", " ╚═════╝"],
    "O": [" ██████╗ ", "██╔═══██╗", "██║   ██║", "██║   ██║", "╚██████╔╝", " ╚═════╝ "],
    "B": ["██████╗ ", "██╔══██╗", "██████╔╝", "██╔══██╗", "██████╔╝", "╚═════╝ "],
    "A": [" █████╗ ", "██╔══██╗", "███████║", "██╔══██║", "██║  ██║", "╚═╝  ╚═╝"],
    "L": ["██╗     ", "██║     ", "██║     ", "██║     ", "███████╗", "╚══════╝"],
    "T": ["████████╗", "╚══██╔══╝", "   ██║   ", "   ██║   ", "   ██║   ", "   ╚═╝   "],
}


def logo_lines(word: str = "COBALT") -> List[str]:
    return ["".join(_LETTERS[ch][row] for ch in word) for row in range(6)]


_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.S)
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def strip_think(text: str) -> str:
    """Remove the <think>…</think> blocks some reasoning models emit."""
    return _THINK_RE.sub("", text or "").strip()


def _bullet_row(renderable: Any, bullet: str = "●", style: str = "brand") -> Table:
    grid = Table.grid(padding=(0, 1), expand=True)
    grid.add_column(width=1, no_wrap=True)
    grid.add_column(ratio=1)
    grid.add_row(Text(bullet, style=style), renderable)
    return grid


def _short(text: str, limit: int = 100) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class _Tail:
    """Show only the last `height` lines of another renderable (live streaming)."""

    def __init__(self, renderable: Any, height: int) -> None:
        self.renderable = renderable
        self.height = max(3, height)

    def __rich_console__(self, console: Console, options: Any):
        lines = console.render_lines(self.renderable, options.reset_height(), pad=False)
        for line in lines[-self.height:]:
            yield from line
            yield Segment.line()


class UI:
    def __init__(self) -> None:
        self.console = Console(theme=THEME, highlight=False)

    # ───────────── basic messages ─────────────

    def print(self, *args: Any, **kwargs: Any) -> None:
        self.console.print(*args, **kwargs)

    def note(self, message: str) -> None:
        self.console.print(Text("  " + message, style="muted"))

    def success(self, message: str) -> None:
        self.console.print(Text.assemble(("  ✓ ", "ok"), (message, "default")))

    def warn(self, message: str) -> None:
        self.console.print(Text.assemble(("  ! ", "warn"), (message, "warn")))

    def error(self, message: str) -> None:
        self.console.print(
            Panel(Text(message, style="#fecaca"), title=Text("error", style="err"),
                  title_align="left", border_style="#b91c1c", box=box.ROUNDED)
        )

    # ───────────── banner and help ─────────────

    def banner(
        self,
        provider_label: str,
        model: str,
        cwd: Path,
        auto_approve: bool,
        skills_count: int = 0,
        mcp_count: int = 0,
        memory_counts: Optional[Tuple[int, int]] = None,
        effort: str = "auto",
    ) -> None:
        if self.console.width >= 60:
            logo = Text()
            lines = logo_lines()
            for index, (color, line) in enumerate(zip(GRADIENT, lines)):
                logo.append(line, style=f"bold {color}")
                if index < len(lines) - 1:
                    logo.append("\n")
        else:
            logo = Text("◆ COBALT", style="brand")

        info = Table.grid(padding=(0, 2))
        info.add_column(style="muted", justify="right", no_wrap=True)
        info.add_column(overflow="fold")
        info.add_row("model", Text(model or "?", style="bold #bfdbfe"))
        info.add_row("provider", Text(provider_label, style="brand.light"))
        info.add_row("effort", Text(effort + ("  (model default · /effort to change)" if effort == "auto" else ""),
                                    style="brand.light"))
        info.add_row("folder", Text(str(cwd), style="brand.light"))
        info.add_row(
            "permissions",
            Text("auto (never asks)", style="warn") if auto_approve
            else Text("asks before editing files or running commands", style="brand.light"),
        )
        info.add_row(
            "skills",
            Text.assemble((str(skills_count), "brand.light"), ("  /skills", "muted")),
        )
        info.add_row(
            "mcp",
            Text.assemble(
                (f"{mcp_count} {'server' if mcp_count == 1 else 'servers'}", "brand.light"),
                (" connecting in the background" if mcp_count else "", "muted"),
                ("  /mcp", "muted"),
            ),
        )
        if memory_counts is not None:
            project, global_ = memory_counts
            info.add_row(
                "memory",
                Text.assemble(
                    (f"{project} project · {global_} global", "brand.light"),
                    ("  /memory", "muted"),
                ),
            )

        tips = Text.assemble(
            ("/help", "accent"), " commands  ·  ",
            ("/model", "accent"), " pick a model  ·  ",
            ("/effort", "accent"), " thinking  ·  ",
            ("#text", "accent"), " remember  ·  ",
            ("!cmd", "accent"), " run in your shell  ·  ",
            ("Alt+Enter", "accent"), " new line  ·  ",
            ("Ctrl+C", "accent"), " cancel  ·  ",
            ("Ctrl+D", "accent"), " quit",
            style="muted",
        )
        subtitle = Text.assemble(
            ("Autonomous coding agent", "brand.light"), ("  ·  ", "muted"), (f"v{__version__}", "muted")
        )
        body = Group(logo, Text(""), subtitle, Text(""), info, Text(""), tips)
        self.console.print(Panel(body, border_style=BORDER, box=box.ROUNDED, padding=(1, 2)))
        self.console.print()

    def help(self, commands: Dict[str, str]) -> None:
        table = Table(box=box.SIMPLE_HEAD, header_style="brand", border_style=BORDER_SOFT, pad_edge=False)
        table.add_column("Command", style="accent", no_wrap=True)
        table.add_column("What it does")
        for command, description in commands.items():
            table.add_row(command, description)
        table.add_row("", "")
        table.add_row("/<skill> [args]", "Run an installed skill (see /skills)")
        table.add_row("#<text>", "Save a memory for this project")
        table.add_row("!<command>", "Run a command in your shell and pass its output to the model")
        table.add_row("Alt+Enter", "New line inside the message")
        table.add_row("Ctrl+C", "Cancel the current answer or command")
        table.add_row("Ctrl+D", "Quit")
        self.console.print(Panel(table, title=Text("Help", style="brand"), title_align="left",
                                 border_style=BORDER, box=box.ROUNDED))

    def show_config(self, rows: Sequence[Tuple[str, str]], keys: Dict[str, bool], env_files: Sequence[Path]) -> None:
        table = Table.grid(padding=(0, 2))
        table.add_column(style="muted", justify="right", no_wrap=True)
        table.add_column(overflow="fold")
        for label, value in rows:
            table.add_row(label, Text(str(value), style="brand.light"))
        key_text = Text()
        for index, (provider, present) in enumerate(keys.items()):
            if index:
                key_text.append("  ")
            key_text.append(("✓ " if present else "✗ ") + provider, style="ok" if present else "muted")
        table.add_row("API keys", key_text)
        files = "\n".join(str(p) for p in env_files) or "none (using system environment variables)"
        table.add_row(".env loaded", Text(files, style="brand.light"))
        self.console.print(Panel(table, title=Text("Configuration", style="brand"), title_align="left",
                                 border_style=BORDER, box=box.ROUNDED))

    def list_models(self, models: Sequence[str], current: str, hint: str = "") -> None:
        """Plain list, used when there is no interactive terminal for the picker."""
        if not models:
            self.note("No models found.")
            return
        items = [Text(("● " if m == current else "  ") + m, style="brand" if m == current else "brand.light")
                 for m in models]
        body: Any = Columns(items, padding=(0, 3))
        if hint:
            body = Group(body, Text(hint, style="muted"))
        self.console.print(Panel(body, title=Text(f"Models ({len(models)})", style="brand"),
                                 title_align="left", border_style=BORDER, box=box.ROUNDED))

    def list_skills(self, skills: Sequence[Any], directories: Sequence[Tuple[Path, str]]) -> None:
        if not skills:
            body: Any = Text.assemble(
                ("No skills installed.\n", "brand.light"),
                ("Create a folder with a SKILL.md in ~/.cobalt/skills/<name>/ "
                 "or in .cobalt/skills/<name>/ inside the project.", "muted"),
            )
        else:
            table = Table(box=box.SIMPLE_HEAD, header_style="brand", border_style=BORDER_SOFT, pad_edge=False,
                          expand=True)
            table.add_column("Skill", style="accent", no_wrap=True)
            table.add_column("Source", style="muted", no_wrap=True)
            table.add_column("Description", ratio=1)
            for skill in skills:
                table.add_row("/" + skill.name, skill.source, skill.description or "")
            footer = Text("Run it with /<skill> [arguments] or let the model use it on its own.", style="muted")
            body = Group(table, footer)
        searched = Text("Folders: " + (", ".join(str(d) for d, _ in directories) or "none exists yet"),
                        style="muted")
        self.console.print(Panel(Group(body, searched), title=Text(f"Skills ({len(skills)})", style="brand"),
                                 title_align="left", border_style=BORDER, box=box.ROUNDED))

    def show_mcp(self, servers: Sequence[Any], config_files: Sequence[Path], errors: Sequence[str],
                 untrusted: Sequence[str]) -> None:
        parts: List[Any] = []
        if servers:
            table = Table(box=box.SIMPLE_HEAD, header_style="brand", border_style=BORDER_SOFT, pad_edge=False,
                          expand=True)
            table.add_column("Server", style="accent", no_wrap=True)
            table.add_column("Type", style="muted", no_wrap=True)
            table.add_column("Status", no_wrap=True)
            table.add_column("Tools", justify="right", no_wrap=True)
            table.add_column("Detail", ratio=1, overflow="fold")
            styles = {"connected": "ok", "connecting": "warn", "pending": "warn", "error": "err"}
            for server in servers:
                status = server.status
                detail = server.error if status == "error" else server.config.summary()
                table.add_row(server.name, server.config.transport,
                              Text(status, style=styles.get(status, "muted")),
                              str(len(server.tools)) if status == "connected" else "-",
                              Text(detail, style="err" if status == "error" else "muted"))
            parts.append(table)
        else:
            parts.append(Text.assemble(
                ("No MCP servers configured.\n", "brand.light"),
                ("Add them to ~/.cobalt/mcp.json (global) or to .mcp.json inside the project. "
                 "See mcp.example.json for an example.", "muted"),
            ))
        for error in errors:
            parts.append(Text("✗ " + error, style="err"))
        if untrusted:
            parts.append(Text("Not started (you did not trust this project): " + ", ".join(untrusted), style="warn"))
        files = ", ".join(str(p) for p in config_files) or "none"
        parts.append(Text(f"Configuration: {files}", style="muted"))
        parts.append(Text("/mcp tools lists the tools · /mcp reload reconnects", style="muted"))
        self.console.print(Panel(Group(*parts), title=Text("MCP servers", style="brand"), title_align="left",
                                 border_style=BORDER, box=box.ROUNDED))

    def show_mcp_tools(self, entries: Sequence[Tuple[str, str, str]]) -> None:
        if not entries:
            self.note("No MCP tools available (are the servers connected? /mcp).")
            return
        table = Table(box=box.SIMPLE_HEAD, header_style="brand", border_style=BORDER_SOFT, pad_edge=False,
                      expand=True)
        table.add_column("Server", style="muted", no_wrap=True)
        table.add_column("Tool", style="accent", no_wrap=True)
        table.add_column("Description", ratio=1)
        for server, tool, description in entries:
            table.add_row(server, tool, _short(description, 160))
        self.console.print(Panel(table, title=Text(f"MCP tools ({len(entries)})", style="brand"),
                                 title_align="left", border_style=BORDER, box=box.ROUNDED))

    def show_memory(self, project: Sequence[Any], global_: Sequence[Any], project_path: Path,
                    global_path: Path) -> None:
        parts: List[Any] = []
        for title, entries, path in (("This project", project, project_path), ("Global (all your projects)",
                                                                               global_, global_path)):
            parts.append(Text(f"{title} ({len(entries)})", style="brand"))
            if entries:
                table = Table.grid(padding=(0, 2))
                table.add_column(style="accent", no_wrap=True)
                table.add_column(ratio=1)
                table.add_column(style="muted", no_wrap=True)
                for entry in entries:
                    table.add_row(entry.id, entry.text, entry.date)
                parts.append(table)
            else:
                parts.append(Text("  (empty)", style="muted"))
            parts.append(Text(f"  {path}", style="muted"))
            parts.append(Text(""))
        parts.append(Text.assemble(
            ("#text", "accent"), " or ", ("/memory add <text>", "accent"), " saves to the project · ",
            ("/memory global <text>", "accent"), " saves globally · ", ("/memory forget P1", "accent"), " deletes",
            style="muted",
        ))
        self.console.print(Panel(Group(*parts), title=Text("Memory", style="brand"), title_align="left",
                                 border_style=BORDER, box=box.ROUNDED))

    def list_sessions(self, sessions: Sequence[Any], current_id: str) -> None:
        if not sessions:
            self.note("No saved conversations in this folder yet.")
            return
        table = Table(box=box.SIMPLE_HEAD, header_style="brand", border_style=BORDER_SOFT, pad_edge=False,
                      expand=True)
        table.add_column("#", style="accent", justify="right", no_wrap=True)
        table.add_column("Conversation", ratio=1)
        table.add_column("Messages", justify="right", style="muted", no_wrap=True)
        table.add_column("Last used", style="muted", no_wrap=True)
        for index, session in enumerate(sessions, start=1):
            title = Text(session.title, style="brand" if session.id == current_id else "default")
            if session.id == current_id:
                title.append("  (current)", style="muted")
            table.add_row(str(index), title, str(session.messages), session.updated.replace("T", " ")[:16])
        footer = Text.assemble(("/resume <number>", "accent"), " resumes one · ",
                               ("cobalt -c", "accent"), " resumes the latest on start", style="muted")
        self.console.print(Panel(Group(table, footer), title=Text("Saved conversations", style="brand"),
                                 title_align="left", border_style=BORDER, box=box.ROUNDED))

    def show_resumed(self, title: str, count: int, updated: str, last_reply: str) -> None:
        body = Text.assemble(
            ("Resuming: ", "muted"), (title, "brand.light"), "\n",
            (f"{count} messages · last used {updated.replace('T', ' ')[:16]}", "muted"),
        )
        if last_reply:
            body.append("\n\nLast answer: ", style="muted")
            body.append(_short(" ".join(last_reply.split()), 280), style="default")
        self.console.print(Panel(body, border_style=BORDER_SOFT, box=box.ROUNDED))

    def show_tool_args(self, label: str, arguments: Any, max_lines: int = 40) -> None:
        try:
            text = json.dumps(arguments, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            text = str(arguments)
        lines = text.splitlines()
        if len(lines) > max_lines:
            text = "\n".join(lines[:max_lines]) + f"\n… {len(lines) - max_lines} more lines"
        self.console.print(Panel(Syntax(text, "json", theme=CODE_THEME, word_wrap=True),
                                 title=Text(label, style="diff.file"), title_align="left",
                                 border_style=BORDER_SOFT, box=box.ROUNDED))

    def confirm(self, question: str) -> bool:
        """Yes/no question (for example, trusting the MCP servers of a project)."""
        if not sys.stdin or not sys.stdin.isatty():
            return False
        self.console.print(Panel(Text(question), border_style="#b45309", box=box.ROUNDED))
        prompt = Text.assemble(("  ", ""), ("[y/n]", "bold #60a5fa"), " › ")
        while True:
            try:
                answer = self.console.input(prompt).strip().lower()
            except (KeyboardInterrupt, EOFError):
                self.console.print()
                return False
            if answer in ("s", "si", "sí", "y", "yes"):
                return True
            if answer in ("n", "no"):
                return False
            self.console.print(Text("  Please answer y or n.", style="warn"))

    def goodbye(self) -> None:
        self.console.print(Text("\n◆ See you next time.", style="brand"))

    # ───────────── model answers ─────────────

    def assistant(self, text: str) -> None:
        text = strip_think(text)
        if not text:
            return
        self.console.print(_bullet_row(Markdown(text, code_theme=CODE_THEME)))
        self.console.print()

    def turn_stats(self, tokens: int, seconds: float) -> None:
        parts = []
        if tokens:
            parts.append(f"{tokens / 1000:.1f}k tokens" if tokens >= 1000 else f"{tokens} tokens")
        parts.append(f"{seconds:.1f}s")
        self.console.print(Text("  ◆ " + " · ".join(parts), style="muted"))
        self.console.print()

    # ───────────── tools ─────────────

    def tool_call(self, name: str, detail: str = "") -> None:
        line = Text.assemble(("● ", "accent"), (name, "tool"))
        if detail:
            line.append("(", style="muted")
            line.append(_short(detail), style="tool.args")
            line.append(")", style="muted")
        self.console.print(line)

    def tool_result(self, summary: str, ok: bool = True) -> None:
        self.console.print(Text.assemble(("  └ ", "muted"), (summary, "muted" if ok else "err")))

    def show_diff(self, rel_path: str, old: str, new: str, max_lines: int = 400) -> Tuple[int, int]:
        diff = list(difflib.unified_diff(
            old.splitlines(), new.splitlines(), fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}",
            lineterm="", n=3,
        ))
        body_lines = diff[2:]
        added = sum(1 for line in body_lines if line.startswith("+"))
        removed = sum(1 for line in body_lines if line.startswith("-"))
        body = Text()
        old_no = new_no = 0
        for index, line in enumerate(body_lines):
            if index >= max_lines:
                body.append(f"… {len(body_lines) - max_lines} more diff lines\n", style="muted")
                break
            match = _HUNK_RE.match(line)
            if match:
                old_no, new_no = int(match.group(1)), int(match.group(2))
                body.append(line + "\n", style="diff.hunk")
            elif line.startswith("+"):
                body.append(f"{new_no:>5} ", style="muted")
                body.append(line + "\n", style="diff.add")
                new_no += 1
            elif line.startswith("-"):
                body.append(f"{old_no:>5} ", style="muted")
                body.append(line + "\n", style="diff.del")
                old_no += 1
            else:
                body.append(f"{new_no:>5} ", style="muted")
                body.append(line + "\n", style="diff.ctx")
                old_no += 1
                new_no += 1
        body.rstrip()
        title = Text.assemble((rel_path, "diff.file"), "  ", (f"+{added}", "ok"), " ", (f"-{removed}", "err"))
        self.console.print(Panel(body, title=title, title_align="left", border_style=BORDER_SOFT, box=box.ROUNDED))
        return added, removed

    def show_new_file(self, rel_path: str, content: str, max_lines: int = 80) -> None:
        lines = content.splitlines()
        snippet = "\n".join(lines[:max_lines])
        try:
            lexer = Syntax.guess_lexer(rel_path, code=snippet)
        except Exception:
            lexer = "text"
        renderables: List[Any] = [
            Syntax(snippet or " ", lexer, theme=CODE_THEME, line_numbers=True, word_wrap=True)
        ]
        if len(lines) > max_lines:
            renderables.append(Text(f"… {len(lines) - max_lines} more lines", style="muted"))
        title = Text.assemble((rel_path, "diff.file"), "  ", ("new", "ok"), "  ", (f"{len(lines)} lines", "muted"))
        self.console.print(Panel(Group(*renderables), title=title, title_align="left",
                                 border_style=BORDER_SOFT, box=box.ROUNDED))

    def command_header(self, command: str, cwd_label: str, shell: str) -> None:
        text = Text.assemble(("$ ", "brand"), (command, "bold #e2e8f0"))
        self.console.print(Panel(text, title=Text(f"{shell} · {cwd_label}", style="muted"), title_align="left",
                                 border_style=BORDER_SOFT, box=box.ROUNDED))

    def command_line(self, line: str, is_err: bool) -> None:
        self.console.print(Text("  " + line, style="cmd.err" if is_err else "cmd.out"))

    def command_done(self, code: Optional[int], seconds: float, timed_out: bool, interrupted: bool) -> None:
        if interrupted:
            status, style = "interrupted", "warn"
        elif timed_out:
            status, style = "timeout", "warn"
        else:
            status, style = f"exit {code}", "ok" if code == 0 else "err"
        self.console.print(Text.assemble(("  └ ", "muted"), (status, style), (f" · {seconds:.1f}s", "muted")))

    # ───────────── confirmations ─────────────

    def ask_approval(self, question: str) -> Tuple[str, str]:
        """Return ('yes'|'no'|'auto', optional_feedback)."""
        if not sys.stdin or not sys.stdin.isatty():
            self.warn("No interactive terminal: action rejected (use --yes to approve automatically).")
            return "no", ""
        prompt = Text.assemble(("  ", ""), (question, "bold"), " ", ("[y/n/auto]", "bold #60a5fa"), " › ")
        while True:
            try:
                answer = self.console.input(prompt).strip().lower()
            except (KeyboardInterrupt, EOFError):
                self.console.print()
                return "no", ""
            if answer in ("s", "si", "sí", "y", "yes"):
                return "yes", ""
            if answer in ("a", "auto", "siempre", "always"):
                return "auto", ""
            if answer in ("n", "no"):
                try:
                    feedback = self.console.input(
                        Text("  What should I do instead? (Enter to skip) › ", style="muted")
                    ).strip()
                except (KeyboardInterrupt, EOFError):
                    self.console.print()
                    feedback = ""
                return "no", feedback
            self.console.print(Text("  Please answer y, n or auto.", style="warn"))


class StreamView:
    """Spinner while the model thinks, live text while it answers."""

    def __init__(self, ui: UI, label: str = "Thinking…") -> None:
        self.ui = ui
        self.console = ui.console
        self.text = ""
        self._status = self.console.status(
            Text.assemble((label, "brand.light"), ("  ctrl+c to cancel", "muted")),
            spinner="dots", spinner_style="brand",
        )
        self._live: Optional[Live] = None
        self._last_draw = 0.0

    def __enter__(self) -> "StreamView":
        self._status.start()
        return self

    def on_delta(self, piece: str) -> None:
        self.text += piece
        visible = strip_think(self.text)
        if not visible:
            return
        if self._live is None:
            self._status.stop()
            self._live = Live(console=self.console, auto_refresh=False, transient=True)
            self._live.start()
        now = time.monotonic()
        if now - self._last_draw < 0.06:
            return
        self._last_draw = now
        height = max(3, self.console.size.height - 3)
        lines = visible.splitlines()
        keep = height * 2
        if len(lines) > keep:
            # Trim the source text so we do not re-render everything; if the cut falls inside
            # a code block, reopen the fence so it stays highlighted.
            hidden_fences = sum(1 for line in lines[:-keep] if line.lstrip().startswith("```"))
            visible = ("```\n" if hidden_fences % 2 else "") + "\n".join(lines[-keep:])
        self._live.update(_Tail(_bullet_row(Markdown(visible, code_theme=CODE_THEME)), height), refresh=True)

    def __exit__(self, *exc: Any) -> bool:
        if self._live is not None:
            self._live.stop()
        self._status.stop()
        return False
