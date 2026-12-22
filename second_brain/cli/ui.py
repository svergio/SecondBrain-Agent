from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator

from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from ..pipelines.maintainer import MaintainPlan

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_BANNER_LINES = (
    " ____  _                 _           _       ",
    "/ ___|| |__   ___  _ __ | |__   __ _| |_ ___ ",
    "\\___ \\| '_ \\ / _ \\| '_ \\| '_ \\ / _` | __/ _ \\",
    " ___) | |_) | (_) | | | | | | | (_| | ||  __/",
    "|____/|_.__/ \\___/|_| |_|_| |_|\\__,_|\\__\\___|",
)


class Ui:
    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self.plain = bool(os.environ.get("NO_COLOR")) or not sys.stdout.isatty()

    def banner(self, version: str) -> None:
        if self.plain:
            self.console.print(f"Second Brain sb {version}")
            return
        body = Text()
        for line in _BANNER_LINES:
            body.append(line + "\n", style="bold cyan")
        body.append(f"v{version}", style="dim")
        self.console.print(Panel(body, border_style="cyan", padding=(0, 1)))

    @contextmanager
    def spinner(self, label: str) -> Iterator[None]:
        if self.plain:
            yield
            return
        with self.console.status(label, spinner="dots") as status:
            _ = status
            yield

    def step(self, event: dict[str, Any]) -> None:
        if self.plain:
            return
        phase = str(event.get("phase") or "")
        if phase == "tool":
            tool = str(event.get("tool") or "")
            if tool:
                self.console.print(f"  [dim]> {tool}[/dim]")

    def answer(self, markdown: str, paths: list[str] | None = None) -> None:
        text = (markdown or "").strip()
        if self.plain:
            self.console.print(text)
            if paths:
                self.console.print("Paths: " + ", ".join(paths))
            return
        self.console.print()
        self.console.print(Markdown(text))
        if paths:
            self.console.print(Text("Paths: " + ", ".join(f"`{p}`" for p in paths), style="dim"))

    def plan(self, plan: MaintainPlan) -> None:
        if not plan.actions:
            return
        if self.plain:
            self.console.print("Planned actions:")
            for i, act in enumerate(plan.actions, 1):
                self.console.print(f"  {i}. {act.name} {act.params}")
            return
        table = Table(title="Planned actions", show_header=True, header_style="bold")
        table.add_column("#", style="dim", width=3)
        table.add_column("Action")
        table.add_column("Params")
        for i, act in enumerate(plan.actions, 1):
            table.add_row(str(i), act.name, str(act.params))
        self.console.print(table)

    def apply_results(self, results: list[dict[str, Any]]) -> None:
        if not results:
            return
        if self.plain:
            for row in results:
                name = row.get("name")
                ok = row.get("ok")
                self.console.print(f"{name}: {'ok' if ok else 'FAIL'}")
            return
        table = Table(title="Apply results", show_header=True)
        table.add_column("Action")
        table.add_column("OK")
        table.add_column("Detail")
        for row in results:
            ok = bool(row.get("ok"))
            detail = row.get("error") or str((row.get("result") or {}).get("count", ""))
            table.add_row(str(row.get("name")), "yes" if ok else "no", str(detail)[:120])
        self.console.print(table)

    def footer(self, agent: str, model: str, vault: str, session: str = "") -> None:
        parts = [f"agent={agent}", f"model={model or 'default'}", f"vault={vault}"]
        if session:
            parts.append(f"session={session}")
        line = " | ".join(parts)
        if self.plain:
            self.console.print(line)
        else:
            self.console.print(Text(line, style="dim"))

    def error(self, msg: str) -> None:
        if self.plain:
            self.console.print(f"error: {msg}", file=sys.stderr)
        else:
            self.console.print(Text(f"error: {msg}", style="bold red"))

    def markdown_block(self, text: str) -> RenderableType | str:
        if self.plain:
            return text
        return Markdown(text)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)