from __future__ import annotations

import argparse
import importlib.util
import os
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.history import FileHistory

from .. import config
from ..pipelines.maintainer import apply_plan, run_maintainer
from ..pipelines.query import run_query
from ..vault_rag import search as rag_search
from .agents_list import build_agents_live, format_agents_report
from .logging_quiet import configure_sb_logging, strip_verbose_flag
from .plan_view import format_plan_plain, render_plan_rich
from .read_note import close_matches, read_note_payload, resolve_read_file
from .ui import Ui

AGENT_COMMANDS: dict[str, str] = {
    "ask": "Handbook Q&A over the vault (read-only)",
    "maintain": "Maintainer repairs with confirm-before-write",
    "read": "Print a vault note (read-only)",
    "plan": "Hybrid orchestrator checklist (read-only)",
    "agents": "Show running pipeline PID locks",
    "help": "Show agent and operator commands",
    "version": "Print package version",
}

_CTL_DESCRIPTIONS: dict[str, str] = {
    "query": "JSON vault Q&A (same handbook agent as sb ask)",
    "maintain-revisions": "List revision snapshots",
    "maintain-restore": "Restore a note from a revision",
    "maintain-rollback": "Rollback notes since a timestamp",
    "maintain-quarantine": "Quarantine or restore broken wiki pages",
    "vault-rag-status": "RAG index statistics",
    "vault-rag-search": "Semantic search over the vault",
    "status": "Pipeline health snapshot",
    "graph-lint": "Orphans, stubs, broken links report",
}


def _load_ctl_module():
    script = config.REPO_ROOT / "scripts" / "second_brainctl.py"
    spec = importlib.util.spec_from_file_location("second_brainctl", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _vault_path() -> Path:
    return config.vault_root().resolve()


def _session_id(prefix: str = "sb") -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{ts}"


def _print_help(ui: Ui, ctl_commands: tuple[str, ...]) -> None:
    lines = ["Agent commands:"]
    for name, desc in AGENT_COMMANDS.items():
        lines.append(f"  sb {name:<12} {desc}")
    lines.append("")
    lines.append("Operator commands (second_brainctl):")
    for cmd in ctl_commands:
        desc = _CTL_DESCRIPTIONS.get(cmd, "Pipeline / operator command")
        lines.append(f"  sb {cmd:<22} {desc}")
    ui.console.print("\n".join(lines))


def _confirm_apply(ui: Ui, n: int) -> bool:
    if n <= 0:
        return False
    if not sys.stdin.isatty():
        return False
    try:
        reply = input(f"Apply these {n} changes? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return reply in ("y", "yes")


def cmd_ask(
    ui: Ui,
    question: str,
    *,
    model: str = "",
    web: bool = False,
    session_id: str = "",
) -> int:
    vault = _vault_path()
    chosen_model = (model or config.handbook_model()).strip()

    try:
        with ui.agent_view("handbook", chosen_model) as sink:
            def on_step(ev: dict[str, Any]) -> None:
                sink.push(ev)

            result = run_query(
                vault,
                question,
                model=chosen_model,
                web=web,
                session_id=session_id,
                on_step=on_step,
            )
    except KeyboardInterrupt:
        ui.console.print("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001
        ui.error(str(exc))
        return 2
    if not result.get("ok"):
        ui.error(str(result.get("error") or "query failed"))
        return 2
    ui.answer(str(result.get("answer") or ""), list(result.get("paths") or []))
    ui.footer("handbook", chosen_model, str(vault), session_id)
    return 0


def cmd_read(ui: Ui, rel_path: str, *, full: bool = False) -> int:
    vault = _vault_path()
    try:
        path = resolve_read_file(vault, rel_path)
    except FileNotFoundError:
        ui.console.print(f"not found: {rel_path}")
        matches = close_matches(vault, rel_path)
        if matches:
            ui.console.print("close matches:")
            for m in matches:
                ui.console.print(f"  {m}")
        return 2
    except PermissionError as exc:
        ui.error(str(exc))
        return 2
    except (ValueError, OSError) as exc:
        ui.error(str(exc))
        return 2
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        ui.error(str(exc))
        return 2
    fm_line, body, extra = read_note_payload(text, full=full)
    ui.vault_read(fm_line, body, more_lines=extra)
    return 0


def cmd_plan(ui: Ui, *, watch: bool = False) -> int:
    import time

    from rich.live import Live

    vault = _vault_path()

    def snapshot() -> Any:
        if ui.plain:
            return format_plan_plain(vault=vault)
        return render_plan_rich(vault=vault)

    if watch and not ui.plain:
        try:
            with Live(snapshot(), console=ui.console, refresh_per_second=2) as live:
                while True:
                    time.sleep(2)
                    live.update(snapshot())
        except KeyboardInterrupt:
            ui.console.print()
            return 0
        except Exception as exc:  # noqa: BLE001
            ui.error(str(exc))
            return 2
    if ui.plain:
        ui.console.print(snapshot(), markup=False)
    else:
        ui.console.print(snapshot())
    return 0


def cmd_agents(ui: Ui, *, watch: bool = False) -> int:
    import time

    from rich.live import Live

    vault = _vault_path()

    if watch and not ui.plain:
        try:
            with Live(build_agents_live(vault), console=ui.console, refresh_per_second=2) as live:
                while True:
                    time.sleep(2)
                    live.update(build_agents_live(vault))
        except KeyboardInterrupt:
            ui.console.print()
            return 0
        except Exception as exc:  # noqa: BLE001
            ui.error(str(exc))
            return 2
    text = format_agents_report(vault)
    if ui.plain:
        ui.console.print(text, markup=False)
    else:
        ui.console.print(text)
    return 0


def cmd_maintain(
    ui: Ui,
    phrase: str,
    *,
    model: str = "",
    yes: bool = False,
) -> int:
    vault = _vault_path()
    chosen_model = (model or config.maintainer_model()).strip()

    try:
        with ui.agent_view("maintainer", chosen_model) as sink:
            def on_step(ev: dict[str, Any]) -> None:
                sink.push(ev)

            plan = run_maintainer(
                vault,
                phrase,
                model=chosen_model,
                on_step=on_step,
            )
    except KeyboardInterrupt:
        ui.console.print("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001
        ui.error(str(exc))
        return 2

    ui.answer(plan.answer, None)
    ui.plan(plan)
    ui.footer("maintainer", chosen_model, str(vault))

    if not plan.actions:
        return 0

    if sys.stdin.isatty():
        do_apply = _confirm_apply(ui, len(plan.actions))
    else:
        do_apply = bool(yes)
    if not do_apply:
        return 0

    if not sys.stdin.isatty() and yes and plan.actions:
        from rich.console import Console

        err_ui = Ui(console=Console(file=sys.stderr))
        err_ui.plain = True
        err_ui.plan(plan)

    try:
        with ui.spinner("Applying"):
            results = apply_plan(vault, plan)
    except KeyboardInterrupt:
        ui.console.print("interrupted")
        return 130
    ui.apply_results(results)
    return 0 if all(r.get("ok") for r in results) else 2


def _run_interactive_chat(ui: Ui, ctl_commands: tuple[str, ...]) -> int:
    from rich.console import Console

    from . import __version__

    cache = Path.home() / ".cache" / "second-brain"
    cache.mkdir(parents=True, exist_ok=True)
    history_path = cache / "sb_history"
    session = PromptSession(history=FileHistory(str(history_path)))
    session_id = _session_id()
    model = ""
    vault = _vault_path()

    ui.banner(__version__)
    ui.console.print("Handbook chat. Slash commands: /help /ask /maintain /read /plan /agents /status /rag /model /new /quit")
    ui.console.print(f"session {session_id}")

    ctl_set = set(ctl_commands)

    while True:
        try:
            line = session.prompt("sb> ").strip()
        except (EOFError, KeyboardInterrupt):
            ui.console.print()
            return 0
        if not line:
            continue
        if line.startswith("/"):
            parts = line[1:].split(maxsplit=1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""
            if cmd in ("quit", "exit", "q"):
                return 0
            if cmd == "help":
                _print_help(ui, ctl_commands)
                continue
            if cmd == "ask":
                if arg:
                    cmd_ask(ui, arg, model=model, session_id=session_id)
                continue
            if cmd == "maintain":
                if arg:
                    cmd_maintain(ui, arg, model=model)
                continue
            if cmd == "read":
                if arg:
                    cmd_read(ui, arg)
                continue
            if cmd == "plan":
                cmd_plan(ui)
                continue
            if cmd == "agents":
                cmd_agents(ui)
                continue
            if cmd == "status":
                from ..harness import health_status

                try:
                    Console().print_json(data=health_status())
                except Exception as exc:  # noqa: BLE001
                    ui.error(str(exc))
                continue
            if cmd == "rag":
                if not arg:
                    continue
                try:
                    hits = rag_search(vault, arg, k=5)
                except Exception as exc:  # noqa: BLE001
                    ui.error(str(exc))
                    continue
                from rich.table import Table

                t = Table(title=f"RAG: {arg[:60]}")
                t.add_column("Path")
                t.add_column("Score")
                for h in hits:
                    t.add_row(str(h.get("path") or ""), f"{float(h.get('score') or 0):.3f}")
                Console().print(t)
                continue
            if cmd == "model":
                if arg:
                    model = arg
                ui.console.print(f"handbook={model or config.handbook_model()} maintainer={model or config.maintainer_model()}")
                continue
            if cmd == "new":
                session_id = _session_id()
                ui.console.print(f"session {session_id}")
                continue
            ui.console.print(f"unknown slash command /{cmd}")
            continue

        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            ui.error(str(exc))
            continue
        first = tokens[0]
        if first in ctl_set and (
            len(tokens) == 1 or (len(tokens) > 1 and tokens[1].startswith("-"))
        ):
            ctl_verbose = "--verbose" in tokens
            ctl_argv = [t for t in tokens if t != "--verbose"]
            _dispatch_ctl(ctl_argv, verbose=ctl_verbose)
            continue
        if first in ("ask", "maintain", "read", "plan", "agents"):
            arg = line.split(None, 1)[1].strip() if len(tokens) > 1 else ""
            if first == "plan":
                watch = "--watch" in tokens
                cmd_plan(ui, watch=watch)
                continue
            if first == "agents":
                watch = "--watch" in tokens
                cmd_agents(ui, watch=watch)
                continue
            if first == "read":
                full = "--full" in tokens
                path_arg = arg.replace("--full", "").strip() if arg else ""
                if not path_arg and len(tokens) > 1:
                    path_arg = " ".join(t for t in tokens[1:] if t != "--full").strip()
                if path_arg:
                    cmd_read(ui, path_arg, full=full)
                else:
                    ui.error("read requires a path")
                continue
            if arg and first == "ask":
                cmd_ask(ui, arg, model=model, session_id=session_id)
            elif arg:
                cmd_maintain(ui, arg, model=model)
            else:
                ui.error(f"{first} requires text")
            continue
        if first == "help":
            _print_help(ui, ctl_commands)
            continue
        cmd_ask(ui, line, model=model, session_id=session_id)


def _dispatch_ctl(argv: list[str], *, verbose: bool = False) -> int:
    mod = _load_ctl_module()
    if hasattr(mod, "_setup_logging"):
        orig_setup = mod._setup_logging

        def _quiet_setup(vault: Path, name: str) -> None:
            orig_setup(vault, name)
            configure_sb_logging(verbose=verbose)

        mod._setup_logging = _quiet_setup
    return int(mod.main(argv))


def _ctl_value_flags() -> frozenset[str]:
    return frozenset(_load_ctl_module().value_flags()) | {"--model", "--continue"}


def _known_command_words() -> frozenset[str]:
    return frozenset(AGENT_COMMANDS) | frozenset(_ctl_commands())


def _first_command_token(argv: list[str]) -> str | None:
    value_flags = _ctl_value_flags()
    known = _known_command_words()
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--model":
            if i + 1 < len(argv):
                nxt = argv[i + 1]
                if not nxt.startswith("-") and nxt not in known:
                    i += 2
                    continue
            i += 1
            continue
        if tok in value_flags and i + 1 < len(argv):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return None


def _parse_agent_argv(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(prog="sb", add_help=False)
    parser.add_argument("--print", dest="print_mode", action="store_true")
    parser.add_argument("--model", default="")
    parser.add_argument("--web", action="store_true")
    parser.add_argument("--continue", dest="session_cont", default="")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("rest", nargs="*")
    ns = parser.parse_intermixed_args(argv)
    return ns, list(ns.rest)


def _ctl_commands() -> tuple[str, ...]:
    mod = _load_ctl_module()
    return getattr(mod, "COMMANDS", ())


def main(argv: list[str] | None = None) -> int:
    from . import __version__

    raw = list(argv if argv is not None else sys.argv[1:])
    verbose_cli, raw = strip_verbose_flag(raw)
    configure_sb_logging(verbose=verbose_cli)

    ui = Ui()

    def ctl_list() -> tuple[str, ...]:
        return _ctl_commands()

    if not raw:
        if sys.stdin.isatty():
            return _run_interactive_chat(ui, ctl_list())
        _print_help(ui, ctl_list())
        return 2

    head = _first_command_token(raw)
    if head and head in ctl_list() and head not in AGENT_COMMANDS:
        return _dispatch_ctl(raw, verbose=verbose_cli)

    opts, rest = _parse_agent_argv(raw)
    known_cmds = set(AGENT_COMMANDS) | set(ctl_list())
    if opts.print_mode:
        os.environ["NO_COLOR"] = os.environ.get("NO_COLOR", "1")
        ui.plain = True
        print_rest = list(rest)
        if print_rest and print_rest[0] == "ask" and len(print_rest) > 1:
            print_rest = print_rest[1:]
        if not print_rest or print_rest[0] not in known_cmds:
            if not print_rest:
                ui.error("--print requires a question")
                return 2
            return cmd_ask(
                ui,
                " ".join(print_rest).strip(),
                model=opts.model,
                web=opts.web,
                session_id=opts.session_cont,
            )

    if not rest:
        if sys.stdin.isatty():
            return _run_interactive_chat(ui, ctl_list())
        _print_help(ui, ctl_list())
        return 2

    sub = rest[0]
    if sub in ("-h", "--help"):
        _print_help(ui, ctl_list())
        return 0
    if sub == "help":
        _print_help(ui, ctl_list())
        return 0
    if sub == "version":
        ui.console.print(__version__)
        return 0
    if sub == "ask":
        if len(rest) < 2:
            ui.error('sb ask requires a question, e.g. sb ask "..."')
            return 2
        question = " ".join(rest[1:]).strip()
        return cmd_ask(
            ui,
            question,
            model=opts.model,
            web=opts.web,
            session_id=opts.session_cont,
        )
    if sub == "maintain":
        if len(rest) < 2:
            ui.error('sb maintain requires a phrase')
            return 2
        phrase = " ".join(rest[1:]).strip()
        return cmd_maintain(ui, phrase, model=opts.model, yes=opts.yes)
    if sub == "read":
        path_arg = " ".join(rest[1:]).strip()
        if not path_arg:
            ui.error("sb read requires a vault-relative path")
            return 2
        return cmd_read(ui, path_arg, full=opts.full)
    if sub == "plan":
        return cmd_plan(ui, watch=opts.watch)
    if sub == "agents":
        return cmd_agents(ui, watch=opts.watch)

    if sub in ctl_list():
        return _dispatch_ctl(raw, verbose=verbose_cli)

    ui.error(f"unknown command: {sub}")
    return 2