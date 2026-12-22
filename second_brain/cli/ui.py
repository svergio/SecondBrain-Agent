from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .agent_steps import reduce_step_events

_SPINNER = "|/-\\"

if TYPE_CHECKING:
    from ..pipelines.maintainer import MaintainPlan

_BANNER_LINES = (
    " ____  ____  ",
    "/ ___|| __ ) ",
    "\\___ \\|  _ \\ ",
    " ___) | |_) |",
    "|____/|____/ ",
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
        body.append(f"Second Brain v{version}", style="dim")
        self.console.print(Panel(body, border_style="cyan", padding=(0, 1)))

    @contextmanager
    def spinner(self, label: str) -> Iterator[None]:
        if self.plain:
            yield
            return
        with self.console.status(label, spinner="dots") as status:
            _ = status
            yield

    def _render_agent_panel(self, agent: str, model: str, start: float, stamps: list[tuple[float, dict[str, Any]]]) -> Panel:
        elapsed_hdr = time.monotonic() - start
        header = f"{agent} / {model or 'default'} / {elapsed_hdr:.0f}s"
        rows = reduce_step_events(stamps)
        body = Text()
        frame = _SPINNER[int(time.monotonic() * 8) % len(_SPINNER)]
        for row in rows:
            step_n = int(row.get("step") or 0)
            step_max = int(row.get("max_steps") or 0)
            label = str(row.get("label") or "")
            tag = f"step {step_n}/{step_max}"
            if row.get("running"):
                body.append(f"{frame} {label}  {tag}\n", style="yellow")
            else:
                sec = float(row.get("elapsed") or 0)
                body.append(f"  {label}  {tag}  {sec:.1f}s\n", style="dim")
        return Panel(body, title=header, border_style="green")

    @contextmanager
    def agent_view(self, agent: str, model: str) -> Iterator[Any]:
        class _Noop:
            def push(self, event: dict[str, Any]) -> None:
                return None

        if self.plain:
            yield _Noop()
            return

        from rich.live import Live

        stamps: list[tuple[float, dict[str, Any]]] = []
        start = time.monotonic()

        class _LiveSink:
            def __init__(self, panel_fn: Any) -> None:
                self._panel_fn = panel_fn
                self._live: Live | None = None

            def attach(self, live: Live) -> None:
                self._live = live

            def push(self, event: dict[str, Any]) -> None:
                stamps.append((time.monotonic(), dict(event)))
                if self._live is not None:
                    self._live.update(self._panel_fn())

        def panel_fn() -> Panel:
            return self._render_agent_panel(agent, model, start, stamps)

        sink = _LiveSink(panel_fn)
        with Live(panel_fn(), console=self.console, refresh_per_second=8) as live:
            sink.attach(live)
            yield sink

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
            self.console.print(Text("Paths: " + ", ".join(paths), style="dim"))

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
                detail = row.get("error") or (row.get("result") or {}).get("rel") or ""
                self.console.print(f"{name}: {'ok' if ok else 'FAIL'} {detail}".rstrip())
            return
        table = Table(title="Apply results", show_header=True)
        table.add_column("Action")
        table.add_column("OK")
        table.add_column("Detail")
        for row in results:
            ok = bool(row.get("ok"))
            result = row.get("result") or {}
            detail = row.get("error") or result.get("rel") or result.get("count", "")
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
            sys.stderr.write(f"error: {msg}\n")
        else:
            self.console.print(Text(f"error: {msg}", style="bold red"))

    def vault_read(self, fm_line: str, markdown_body: str, *, more_lines: int = 0) -> None:
        if self.plain:
            if fm_line:
                self.console.print(fm_line)
            self.console.print(markdown_body)
            if more_lines:
                self.console.print(f"... {more_lines} more lines")
            return
        if fm_line:
            self.console.print(Text(fm_line, style="dim"))
        if markdown_body:
            self.console.print(Markdown(markdown_body))
        if more_lines:
            self.console.print(Text(f"... {more_lines} more lines", style="dim"))
