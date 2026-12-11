"""Interactive list picker for the terminal: arrow keys to move, type to filter, Enter to choose.

Used by /model, /provider and /resume. Returns the chosen value, or None when cancelled.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

Fragments = List[Tuple[str, str]]

PICKER_STYLE = {
    "picker.title": "bold #3b82f6",
    "picker.count": "#64748b",
    "picker.prompt": "#60a5fa",
    "picker.item": "#cbd5e1",
    "picker.current": "#4ade80",
    "picker.meta": "#64748b",
    "picker.selected": "bg:#1e3a8a #ffffff bold",
    "picker.selected.meta": "bg:#1e3a8a #93c5fd",
    "picker.selected.current": "bg:#1e3a8a #4ade80 bold",
    "picker.empty": "#fbbf24",
    "picker.custom": "#38bdf8",
    "picker.footer": "#64748b",
    "picker.key": "#93c5fd",
}


@dataclass
class PickItem:
    value: str
    label: str
    meta: str = ""
    current: bool = False


def can_pick() -> bool:
    """The picker needs a real interactive terminal."""
    try:
        return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _cut(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def filter_items(items: Sequence[PickItem], query: str) -> List[PickItem]:
    """Every word typed must appear in the label, value or description (case-insensitive)."""
    terms = query.lower().split()
    if not terms:
        return list(items)
    result = []
    for item in items:
        haystack = f"{item.label} {item.value} {item.meta}".lower()
        if all(term in haystack for term in terms):
            result.append(item)
    return result


def pick(
    title: str,
    items: Sequence[PickItem],
    *,
    allow_custom: bool = False,
    custom_hint: str = "use “{}”",
    note: str = "",
    query: str = "",
    max_rows: int = 14,
    input: Any = None,
    output: Any = None,
) -> Optional[str]:
    """Show the picker and return the chosen value (None if the user pressed Esc or Ctrl+C)."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.application.current import get_app
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.layout.processors import BeforeInput
    from prompt_toolkit.styles import Style

    all_items = list(items)
    state = {"filtered": filter_items(all_items, query), "index": 0, "offset": 0}
    for position, item in enumerate(state["filtered"]):
        if item.current:
            state["index"] = position
            break

    def terminal_size() -> Tuple[int, int]:
        try:
            size = get_app().output.get_size()
            return max(20, size.columns), max(8, size.rows)
        except Exception:
            return 80, 24

    def visible_rows() -> int:
        _, rows = terminal_size()
        return max(3, min(max_rows, rows - 6))

    def clamp() -> None:
        filtered = state["filtered"]
        if not filtered:
            state["index"] = state["offset"] = 0
            return
        state["index"] = max(0, min(state["index"], len(filtered) - 1))
        rows = visible_rows()
        if state["index"] < state["offset"]:
            state["offset"] = state["index"]
        elif state["index"] >= state["offset"] + rows:
            state["offset"] = state["index"] - rows + 1
        state["offset"] = max(0, min(state["offset"], max(0, len(filtered) - rows)))

    def on_change(buffer: Buffer) -> None:
        selected = state["filtered"][state["index"]] if state["filtered"] else None
        state["filtered"] = filter_items(all_items, buffer.text)
        state["index"] = 0
        if selected is not None and selected in state["filtered"] and not buffer.text.strip():
            state["index"] = state["filtered"].index(selected)
        state["offset"] = 0
        clamp()

    search = Buffer(multiline=False, on_text_changed=on_change, document=Document(query, len(query)))

    def header() -> Fragments:
        total, shown = len(all_items), len(state["filtered"])
        count = f"  {shown}/{total}" if shown != total else f"  {total}"
        return [("class:picker.title", f" {title}"), ("class:picker.count", count)]

    def body() -> Fragments:
        clamp()
        columns, _ = terminal_size()
        rows = visible_rows()
        filtered = state["filtered"]
        fragments: Fragments = []
        if not filtered:
            query = search.text.strip()
            fragments.append(("class:picker.empty", "   no matches"))
            if allow_custom and query:
                fragments.append(("class:picker.custom", "  ·  Enter to " + custom_hint.format(query)))
            fragments.append(("", "\n"))
            for _ in range(rows - 1):
                fragments.append(("", "\n"))
            return fragments
        window = filtered[state["offset"]: state["offset"] + rows]
        label_width = min(48, max(len(item.label) for item in window) + 2)
        for position, item in enumerate(window, start=state["offset"]):
            selected = position == state["index"]
            pointer = "❯ " if selected else "  "
            mark = "● " if item.current else "  "
            label = _cut(item.label, label_width - 2).ljust(label_width)
            room = columns - len(pointer) - len(mark) - label_width - 3
            meta = _cut(item.meta, room) if item.meta else ""
            if selected:
                line_style, meta_style = "class:picker.selected", "class:picker.selected.meta"
                mark_style = "class:picker.selected.current"
            else:
                line_style, meta_style, mark_style = "class:picker.item", "class:picker.meta", "class:picker.current"
            fragments.append((line_style, " " + pointer))
            fragments.append((mark_style if item.current else line_style, mark))
            fragments.append((line_style, label))
            text = (meta + " ").ljust(max(0, room + 1)) if selected else meta
            fragments.append((meta_style, text))
            fragments.append(("", "\n"))
        for _ in range(rows - len(window)):
            fragments.append(("", "\n"))
        return fragments

    def footer() -> Fragments:
        filtered = state["filtered"]
        rows = visible_rows()
        above = state["offset"]
        below = max(0, len(filtered) - state["offset"] - rows)
        fragments: Fragments = [("class:picker.footer", " ")]
        if above or below:
            fragments.append(("class:picker.footer", f"↑{above} ↓{below}  ·  "))
        for key, action in (("↑↓", "move"), ("type", "filter"), ("Enter", "select"), ("Esc", "cancel")):
            fragments.append(("class:picker.key", key))
            fragments.append(("class:picker.footer", f" {action}   "))
        if note:
            fragments.append(("class:picker.footer", f"\n {note}"))
        return fragments

    bindings = KeyBindings()

    def move(delta: int, wrap: bool = True) -> None:
        count = len(state["filtered"])
        if not count:
            return
        index = state["index"] + delta
        if wrap and abs(delta) == 1:
            index %= count
        state["index"] = max(0, min(index, count - 1))
        clamp()

    @bindings.add("up")
    @bindings.add("c-p")
    @bindings.add("s-tab")
    def _up(event: Any) -> None:
        move(-1)

    @bindings.add("down")
    @bindings.add("c-n")
    @bindings.add("tab")
    def _down(event: Any) -> None:
        move(1)

    @bindings.add("pageup")
    def _page_up(event: Any) -> None:
        move(-visible_rows(), wrap=False)

    @bindings.add("pagedown")
    def _page_down(event: Any) -> None:
        move(visible_rows(), wrap=False)

    @bindings.add("enter")
    def _enter(event: Any) -> None:
        filtered = state["filtered"]
        if filtered:
            event.app.exit(result=filtered[state["index"]].value)
        elif allow_custom and search.text.strip():
            event.app.exit(result=search.text.strip())

    @bindings.add("escape", eager=True)
    @bindings.add("c-c")
    @bindings.add("c-d")
    def _cancel(event: Any) -> None:
        event.app.exit(result=None)

    layout = Layout(
        HSplit([
            Window(FormattedTextControl(header), height=1),
            Window(
                BufferControl(search, input_processors=[BeforeInput(" ❯ ", style="class:picker.prompt")]),
                height=1,
            ),
            Window(FormattedTextControl(body), height=lambda: Dimension.exact(visible_rows()), wrap_lines=False),
            Window(FormattedTextControl(footer), height=lambda: Dimension.exact(2 if note else 1)),
        ]),
        focused_element=search,
    )
    app: Application = Application(
        layout=layout,
        key_bindings=bindings,
        style=Style.from_dict(PICKER_STYLE),
        full_screen=False,
        erase_when_done=True,
        mouse_support=False,
        input=input,
        output=output,
    )
    app.ttimeoutlen = 0.05
    app.timeoutlen = 0.05
    try:
        return app.run()
    except (KeyboardInterrupt, EOFError):
        return None
