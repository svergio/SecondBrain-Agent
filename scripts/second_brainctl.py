#!/usr/bin/env python3
"""Unified second-brain CLI on LangGraph + Obsidian REST stack."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _load_dotenv() -> None:
    """Repo-root .env only — not the host project local-llm-agent/.env."""
    import os

    path = ROOT / ".env"
    if not path.is_file():
        path = ROOT / "tools" / "second_brain" / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ[key] = val


_load_dotenv()

from second_brain import config  # noqa: E402
from second_brain.harness import health_status  # noqa: E402
from second_brain.pipelines.chat_clean import run_chat_clean  # noqa: E402
from second_brain.pipelines.chat_distill import run_chat_distill  # noqa: E402
from second_brain.pipelines.curate_repair import run_curate_repair  # noqa: E402
from second_brain.pipelines.curation import run_curate_raw  # noqa: E402
from second_brain.pipelines.dedup_cards import run_dedup_cards  # noqa: E402
from second_brain.pipelines.intake import load_state as load_raw_state  # noqa: E402
from second_brain.pipelines.intake import run_intake  # noqa: E402
from second_brain.pipelines.graph_lint import run_graph_lint  # noqa: E402
from second_brain.pipelines.hubs import run_hubs_update  # noqa: E402
from second_brain.pipelines.family_review import run_family_review  # noqa: E402
from second_brain.pipelines.maintain import (  # noqa: E402
    run_contradict_scan,
    run_maintain_mass_delete,
    run_maintain_quarantine,
    run_maintain_restore,
    run_maintain_revisions,
    run_maintain_rollback,
    run_refactor_apply,
)
from second_brain.pipelines.hybrid_orchestrate import run_hybrid_orchestrate  # noqa: E402
from second_brain.pipelines.orchestrate import run_evolve, run_orchestrate  # noqa: E402
from second_brain.pipelines.promote import (  # noqa: E402
    run_promote,
    run_promote_enqueue,
    run_promote_queued,
)
from second_brain.pipelines.user_bio import run_user_bio  # noqa: E402
from second_brain.pipelines.query import run_query  # noqa: E402
from second_brain.pipelines.thought import (  # noqa: E402
    apply_merge,
    apply_one,
    prepare_one,
    run_thought_batch,
    run_thought_write,
)
from second_brain.pipelines.audio_stt import run_audio_ingest, run_audio_loop  # noqa: E402
from second_brain.pipelines.vlm_ingest import run_vlm_ingest  # noqa: E402
from second_brain.pipelines.incoming_convert import convert_incoming  # noqa: E402
from second_brain.pipelines.wiki import load_state as load_wiki_state  # noqa: E402
from second_brain.pipelines.wiki import run_wiki_extract, run_wiki_write  # noqa: E402
from second_brain.pipelines.wiki_audit import run_wiki_audit  # noqa: E402
from second_brain.pipelines.wiki_link import run_wiki_link  # noqa: E402
from second_brain.pipelines.wiki_search import run_wiki_search  # noqa: E402
from second_brain.pipelines.notes_sanitize import run_notes_sanitize  # noqa: E402
from second_brain.pipelines.raw_drain import run_raw_drain  # noqa: E402
from second_brain.pipelines.raw_testdata import (  # noqa: E402
    run_raw_refill_exports,
    run_raw_sync_screens,
)
from second_brain.pipelines.vault_reset import run_vault_reset  # noqa: E402


def _setup_logging(vault: Path, name: str) -> None:
    log_dir = vault / "Wiki" / "_machine" if "wiki" in name else vault / "Raw" / "_machine"
    if name.startswith("thought") or name.startswith("chat_") or name.startswith("orchestrate"):
        log_dir = vault / "Raw" / "_machine"
    if name == "status" or name == "monitor":
        log_dir = vault / "Wiki" / "_machine"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{name}.log"
    root = logging.getLogger()
    if root.handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )


def cmd_status(vault: Path) -> int:
    from second_brain.omlx_models import fetch_running_models

    health = health_status()
    raw = load_raw_state(vault)
    wiki = load_wiki_state(vault)
    searx_ok = bool(health.get("searxng_ok"))
    searx_line = "ok" if searx_ok else "DOWN"
    flag = vault / "Wiki" / "_machine" / "SEARCH_DOWN.txt"
    print(f"searx={searx_line} detail={health.get('searxng_status')}")
    if not searx_ok:
        print("ALERT: SearXNG DOWN — wiki-write must not run blind (hallucination risk)")
    if flag.exists():
        print(f"SEARCH_DOWN flag present: {flag}")
        print(flag.read_text(encoding="utf-8", errors="replace")[:500])
    mainw_alive = bool(config.probe_api_base(config.api_base()))
    running = fetch_running_models() if mainw_alive else {"ok": False, "error": "api_unreachable", "ready": [], "ids": []}
    print(
        f"mainw_alive={mainw_alive} running_ready={running.get('ready') or []} "
        f"running_ids={running.get('ids') or []} err={running.get('error')}"
    )
    payload = {
        "health": health,
        "searx": searx_line,
        "mainw": {
            "alive": mainw_alive,
            "api_base": config.api_base(),
            "running": running,
        },
        "raw_stats": raw.get("stats"),
        "wiki_stats": wiki.get("stats"),
        "wiki_extract": wiki.get("extract"),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if searx_ok else 2


def cmd_monitor(vault: Path) -> int:
    from second_brain import decisions_client
    from second_brain.wiki_schema import verify_wiki_markdown

    health = health_status()
    raw = load_raw_state(vault)
    wiki = load_wiki_state(vault)
    print("== health ==")
    print(json.dumps(health, ensure_ascii=False, indent=2))
    print("\n== raw ==")
    print(json.dumps(raw.get("stats") or {}, ensure_ascii=False, indent=2))
    last = vault / "Raw" / "_machine" / "last-run.md"
    if last.exists():
        print(last.read_text(encoding="utf-8")[:1200])
    print("\n== wiki ==")
    print(json.dumps({"stats": wiki.get("stats"), "extract": wiki.get("extract")}, ensure_ascii=False, indent=2))
    backends: dict[str, int] = {}
    fail = schema_ok = schema_bad = 0
    written = 0
    for item in (wiki.get("items") or {}).values():
        b = item.get("write_backend") or "(none)"
        backends[b] = backends.get(b, 0) + 1
        st = item.get("status")
        if st == "failed":
            fail += 1
        if st == "written":
            written += 1
            page = item.get("page_path")
            if page:
                path = vault / page
                if path.exists():
                    problems = verify_wiki_markdown(item.get("kind") or "term", item.get("name") or "", path.read_text(encoding="utf-8", errors="replace"))
                    if problems:
                        schema_bad += 1
                    else:
                        schema_ok += 1
    metrics_file = vault / "Wiki" / "_machine" / "write-metrics.jsonl"
    latencies: list[float] = []
    decisions_counts: dict[str, int] = {}
    if metrics_file.exists():
        for line in metrics_file.read_text(encoding="utf-8").splitlines()[-200:]:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("latency_sec") is not None:
                latencies.append(float(row["latency_sec"]))
            jd = row.get("decisions") or row.get("jev") or "n/a"
            decisions_counts[str(jd)] = decisions_counts.get(str(jd), 0) + 1
    avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else None
    schema_total = schema_ok + schema_bad
    schema_pass_pct = round(100.0 * schema_ok / schema_total, 1) if schema_total else None
    total_items = max(1, len(wiki.get("items") or {}))
    print(
        "metrics:",
        json.dumps(
            {
                "fail_count": fail,
                "fail_rate_pct": round(100.0 * fail / total_items, 2),
                "written": written,
                "schema_pass_pct": schema_pass_pct,
                "schema_ok": schema_ok,
                "schema_bad": schema_bad,
                "avg_latency_sec_recent": avg_lat,
                "decisions_enabled": decisions_client.decisions_enabled(),
                "decisions_recent": decisions_counts,
                "write_backends": backends,
                "pid_lock": str(vault / "Wiki" / "_machine" / "wiki-write.pid"),
                "pid_lock_present": (vault / "Wiki" / "_machine" / "wiki-write.pid").exists(),
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    return 0


COMMANDS: tuple[str, ...] = (
    "curate-raw",
    "curate-repair",
    "dedup-cards",
    "intake",
    "chat-clean",
    "chat-distill",
    "wiki-extract",
    "wiki-write",
    "wiki-search",
    "wiki-link",
    "wiki-audit",
    "thought-prepare",
    "thought-apply",
    "thought-apply-merge",
    "thought-batch",
    "thought-write",
    "query",
    "hubs-update",
    "family-review",
    "contradict-scan",
    "refactor-apply",
    "maintain-revisions",
    "maintain-restore",
    "maintain-rollback",
    "maintain-mass-delete",
    "maintain-quarantine",
    "graph-lint",
    "notes-sanitize",
    "promote",
    "promote-enqueue",
    "promote-queued",
    "user-bio",
    "vlm-ingest",
    "incoming-convert",
    "audio-ingest",
    "audio-loop",
    "raw-drain",
    "vault-rag-reindex",
    "vault-rag-rebuild-vec",
    "vault-rag-search",
    "vault-rag-status",
    "eval-nav",
    "orchestrate",
    "orchestrate-hybrid",
    "evolve",
    "status",
    "monitor",
    "vault-reset",
    "raw-refill-exports",
    "raw-sync-screens",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Second-brain LangGraph/Obsidian control")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--vault-root", default=str(config.vault_root()))
    parser.add_argument(
        "--model",
        default=None,
        nargs="?",
        const="",
        help="Override executor model id. orchestrate-hybrid: use --planner-model instead.",
    )
    parser.add_argument(
        "--planner-model",
        default="",
        help="orchestrate-hybrid only: planner id (default LOCAL_PLANNER_MODEL / decision=Qwen; tools=Inkling hands)",
    )
    parser.add_argument("--max-files", type=int, default=0)
    parser.add_argument("--max-items", type=int, default=20)
    parser.add_argument(
        "--validate",
        action="store_true",
        help="vlm-ingest: text-only classify after OCR (no second image load on qwen4)",
    )
    parser.add_argument(
        "--vision-validate",
        action="store_true",
        help="vlm-ingest: DISABLED — re-sending screenshots to qwen4 after VL freezes MainW",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="orchestrate/evolve: do not clamp max_files/max_items (or set SECOND_BRAIN_FULL=1)",
    )
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--pause-ms", type=int, default=2000)
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--sleep-seconds", type=int, default=15)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="wiki-audit / family-review: judge/plan only, no writes",
    )
    parser.add_argument(
        "--family",
        default="",
        help="family-review: limit to one family folder (e.g. Startups)",
    )
    parser.add_argument(
        "--only-empty-web",
        action="store_true",
        default=True,
        help="wiki-audit: only pages with empty/marker ### Web (default on)",
    )
    parser.add_argument(
        "--all-written",
        action="store_true",
        help="wiki-audit: include written pages even if Web looks filled",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--rel", default="", help="Vault-relative note for thought/wiki-search/wiki-link")
    parser.add_argument(
        "--extra-rel",
        action="append",
        default=[],
        help="thought-apply-merge: additional Raw/ paths to delete after successful write",
    )
    parser.add_argument("--draft", default="", help="Markdown file for thought-apply")
    parser.add_argument("--path", default="", help="Destination / image path / file-back path")
    parser.add_argument(
        "--prefix",
        action="append",
        default=[],
        help="thought-batch / chat-clean / chat-distill: path prefix filter (repeatable)",
    )
    parser.add_argument(
        "--allow-model",
        action="store_true",
        help="wiki-link may ask the local model about short aliases",
    )
    parser.add_argument("--q", default="", help="query / vault-rag-search: natural-language question")
    parser.add_argument("--k", type=int, default=None, help="vault-rag-search: top-k hits (default 8); eval-nav: rag top-k (default 5)")
    parser.add_argument("--questions", default="", help="eval-nav: YAML list of {question, gold_paths}")
    parser.add_argument("--modes", default="rag,nav,hybrid", help="eval-nav: comma list of rag,nav,hybrid")
    parser.add_argument("--hops", type=int, default=2, help="eval-nav: link hops from entry pages")
    parser.add_argument("--json", action="store_true", help="eval-nav: JSON output")
    parser.add_argument("--web", action="store_true", help="query: allow searxng if vault empty")
    parser.add_argument("--file-back", default="", help="query: append answer to vault path")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="hubs-update / maintain-* / curate-repair: apply changes (default dry-run for destructive maintain)",
    )
    parser.add_argument(
        "--revert-revisions",
        nargs="*",
        default=[],
        help="curate-repair: revision timestamp prefixes (YYYYMMDDTHHMMSSZ) whose Wiki overwrites to revert",
    )
    parser.add_argument("--keep", default="", help="refactor-apply: canonical note to keep")
    parser.add_argument("--id", default="", help="maintain-restore: revision id")
    parser.add_argument(
        "--since",
        default="",
        help="maintain-revisions/rollback: ISO-ish stamp YYYYMMDDTHHMMSSZ",
    )
    parser.add_argument(
        "--filter-command",
        default="",
        help="maintain-rollback: only revisions created by this command (e.g. wiki-write)",
    )
    parser.add_argument(
        "--glob",
        action="append",
        default=[],
        help="maintain-mass-delete: vault-relative glob (repeatable)",
    )
    parser.add_argument(
        "--allow-wiki-cards",
        action="store_true",
        help="maintain-mass-delete: also allow Wiki/Concepts|Technologies|Terms",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="maintain-revisions / maintain-quarantine: max items",
    )
    parser.add_argument(
        "--quarantine-action",
        default="quarantine",
        choices=["quarantine", "list", "restore"],
        help="maintain-quarantine: scan+move | list | restore",
    )
    parser.add_argument("--enqueue", action="store_true", help="graph-lint: append Promotion/_queue")
    parser.add_argument("--once", action="store_true", help="orchestrate: single cycle (default)")
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=0,
        help="orchestrate-hybrid: max planner iterations (0 = env HYBRID_MAX_CYCLES)",
    )
    return parser


def value_flags() -> frozenset[str]:
    return frozenset(
        opt
        for action in build_parser()._actions
        if action.option_strings and action.nargs != 0
        for opt in action.option_strings
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    max_tokens_explicit = args.max_tokens
    args.max_tokens = args.max_tokens or 1600
    cli_model_explicit = args.model is not None
    if args.model is None:
        args.model = (
            ""
            if args.command == "orchestrate-hybrid"
            else config.model_for_command(args.command)
        )

    vault = Path(args.vault_root).expanduser().resolve()
    if args.command == "eval-nav":
        from second_brain.eval_nav import main as eval_nav_main

        if not args.questions:
            raise SystemExit("eval-nav requires --questions")
        nav_argv = ["--vault-root", str(vault), "--questions", args.questions, "--modes", args.modes]
        nav_argv += ["--hops", str(args.hops), "--k", str(args.k or 5)] + (["--json"] if args.json else [])
        return eval_nav_main(nav_argv)
    _setup_logging(vault, args.command.replace("-", "_"))
    if args.command == "orchestrate-hybrid":
        logging.info(
            "second_brainctl cmd=%s vault=%s planner=%s",
            args.command,
            vault,
            (args.planner_model or "").strip() or config.planner_model_preferred() or "resolve",
        )
    else:
        logging.info("second_brainctl cmd=%s vault=%s model=%s", args.command, vault, args.model)

    if args.command == "status":
        return cmd_status(vault)
    if args.command == "monitor":
        return cmd_monitor(vault)
    if args.command == "curate-raw":
        stats = run_curate_raw(
            vault,
            prefixes=args.prefix or None,
            max_files=args.max_files or 20,
            max_write_tasks=args.max_items or 5,
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "curate-repair":
        stats = run_curate_repair(
            vault,
            apply=bool(args.apply) and not bool(args.dry_run),
            revert_prefixes=list(args.revert_revisions or []),
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "dedup-cards":
        stats = run_dedup_cards(vault, apply=bool(args.apply) and not bool(args.dry_run), writer_model=args.model or "")
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "incoming-convert":
        stats = convert_incoming(vault)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "vault-reset":
        # Admin hygiene only. Prefer scripts/vault_hygiene_reset.sh
        dry = bool(args.dry_run) or not bool(args.force)
        stats = run_vault_reset(vault, dry_run=dry)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "raw-refill-exports":
        # Test data. Prefer scripts/raw_refill_from_exports.sh
        dry = not bool(args.force) or bool(args.dry_run)
        stats = run_raw_refill_exports(
            vault,
            dry_run=dry,
            max_exports=args.max_files or 0,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "raw-sync-screens":
        # Test data. Prefer scripts/raw_sync_screens.sh
        dry = not bool(args.force) or bool(args.dry_run)
        stats = run_raw_sync_screens(vault, dry_run=dry)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "intake":
        stats = run_intake(
            vault,
            model=args.model,
            max_files=args.max_files,
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            pause_ms=args.pause_ms,
            loop=args.loop,
            sleep_seconds=args.sleep_seconds,
            force=args.force,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "chat-clean":
        stats = run_chat_clean(
            vault,
            prefixes=args.prefix or None,
            max_files=args.max_files,
            force=args.force,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "chat-distill":
        stats = run_chat_distill(
            vault,
            model=args.model,
            prefixes=args.prefix or None,
            max_files=args.max_files,
            max_tokens=args.max_tokens or 1600,
            force=args.force,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "wiki-extract":
        stats = run_wiki_extract(
            vault,
            model=args.model,
            max_files=args.max_files,
            batch_size=args.batch_size,
            max_steps=args.max_steps,
            max_tokens=args.max_tokens,
            pause_ms=args.pause_ms,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "wiki-write":
        try:
            stats = run_wiki_write(
                vault,
                model=args.model,
                max_items=args.max_items,
                max_steps=args.max_steps,
                max_tokens=max_tokens_explicit,
                pause_ms=args.pause_ms,
                loop=args.loop,
                sleep_seconds=args.sleep_seconds,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "thought-prepare":
        if not args.rel:
            raise SystemExit("thought-prepare requires --rel")
        dossier = prepare_one(vault, args.rel)
        print(
            json.dumps(
                {
                    "id": dossier["id"],
                    "source_rel": dossier["source_rel"],
                    "family": dossier["family"],
                    "target_mode": dossier["target_mode"],
                    "target_path": dossier["target_path"],
                    "export_source": dossier.get("export_source"),
                    "export_cite": dossier.get("export_cite"),
                    "turns": len(dossier["turns"]),
                    "urls": len(dossier["urls"]),
                    "code_blocks": len(dossier["code_blocks"]),
                    "related": [row["path"] for row in dossier["related"]],
                    "required_links": dossier["required_links"],
                    "dossier": f"Raw/_machine/thoughts/inbox/{dossier['id']}.json",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.command == "thought-apply":
        if not args.rel or not args.draft:
            raise SystemExit("thought-apply requires --rel and --draft")
        result = apply_one(vault, args.rel, Path(args.draft), args.path or None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "thought-apply-merge":
        if not args.rel or not args.draft or not args.path:
            raise SystemExit("thought-apply-merge requires --rel, --draft, and --path")
        # Ensure primary dossier exists (prepare if missing).
        try:
            prepare_one(vault, args.rel)
        except Exception as exc:  # noqa: BLE001
            logging.warning("thought-apply-merge prepare primary: %s", exc)
        result = apply_merge(
            vault,
            args.rel,
            Path(args.draft),
            args.path,
            list(args.extra_rel or []),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "thought-batch":
        prefixes = list(args.prefix or [])
        stats = run_thought_batch(
            vault,
            model=args.model,
            prefixes=prefixes or None,
            max_items=args.max_items,
            max_tokens=args.max_tokens,
            pause_ms=args.pause_ms,
        )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("failed", 0) == 0 else 2
    if args.command == "wiki-search":
        try:
            stats = run_wiki_search(
                vault,
                model=args.model,
                rel=args.rel or None,
                # 0 = all eligible files; do not coerce to 1
                max_files=args.max_files,
                max_tokens=args.max_tokens,
                force=args.force,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "wiki-link":
        try:
            stats = run_wiki_link(
                vault,
                rel=args.rel or None,
                # 0 = all brain (+ wiki) files; do not coerce to 1
                max_files=args.max_files,
                allow_model=args.allow_model,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "wiki-audit":
        only_empty = not bool(args.all_written)
        try:
            stats = run_wiki_audit(
                vault,
                model=args.model,
                max_items=args.max_items,
                max_tokens=args.max_tokens,
                pause_ms=args.pause_ms,
                loop=args.loop,
                sleep_seconds=args.sleep_seconds,
                dry_run=bool(args.dry_run),
                only_empty_web=only_empty,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "thought-write":
        if not args.rel:
            raise SystemExit("thought-write requires --rel")
        try:
            result = run_thought_write(
                vault,
                args.rel,
                model=args.model,
                max_tokens=args.max_tokens,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "vault-rag-status":
        from second_brain import vault_rag

        print(json.dumps(vault_rag.status(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "vault-rag-reindex":
        from second_brain import vault_rag

        stats = vault_rag.reindex(vault, force=bool(args.force), limit=int(args.max_files or 0))
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if int(stats.get("failed") or 0) == 0 else 1
    if args.command == "vault-rag-rebuild-vec":
        from second_brain import vault_rag

        stats = vault_rag.rebuild_vec_index()
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0 if stats.get("ok") else 1
    if args.command == "vault-rag-search":
        from second_brain import vault_rag

        if not args.q:
            raise SystemExit("vault-rag-search requires --q")
        hits = vault_rag.search(vault, args.q, k=int(args.k or 8))
        print(json.dumps({"ok": True, "hits": hits}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "query":
        if not args.q:
            raise SystemExit("query requires --q")
        try:
            result = run_query(
                vault,
                args.q,
                model=args.model,
                max_steps=args.max_steps,
                max_tokens=args.max_tokens,
                web=bool(args.web),
                file_back=args.file_back or "",
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "hubs-update":
        try:
            result = run_hubs_update(vault, apply=bool(args.apply))
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "family-review":
        try:
            result = run_family_review(
                vault,
                family=str(args.family or "").strip(),
                max_notes=max(5, int(args.max_items or 20)),
                dry_run=bool(args.dry_run),
                model=args.model,
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "user-bio":
        try:
            result = run_user_bio(vault, dry_run=bool(args.dry_run))
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "contradict-scan":
        try:
            result = run_contradict_scan(vault, max_pairs=max(5, args.max_items))
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "refactor-apply":
        if not args.rel or not args.keep:
            raise SystemExit("refactor-apply requires --rel and --keep")
        try:
            result = run_refactor_apply(vault, args.rel, keep=args.keep)
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "maintain-revisions":
        try:
            result = run_maintain_revisions(
                vault,
                rel=args.rel or None,
                since=args.since or None,
                limit=max(1, int(args.limit or 50)),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "maintain-restore":
        if not args.id and not args.rel:
            raise SystemExit("maintain-restore requires --id or --rel")
        try:
            result = run_maintain_restore(
                vault,
                rev_id=args.id or None,
                rel=args.rel or None,
                apply=bool(args.apply),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "maintain-rollback":
        if not args.since:
            raise SystemExit("maintain-rollback requires --since YYYYMMDDTHHMMSSZ")
        try:
            result = run_maintain_rollback(
                vault,
                since=args.since,
                command=(args.filter_command or None),
                apply=bool(args.apply),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "maintain-mass-delete":
        prefixes = list(args.prefix or [])
        globs = list(args.glob or [])
        if not prefixes and not globs:
            raise SystemExit("maintain-mass-delete requires --prefix and/or --glob")
        if not args.apply and not args.dry_run:
            # Default dry-run unless --apply; --dry-run also forces dry
            pass
        try:
            result = run_maintain_mass_delete(
                vault,
                prefixes=prefixes or None,
                globs=globs or None,
                allow_wiki_cards=bool(args.allow_wiki_cards),
                apply=bool(args.apply) and not bool(args.dry_run),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "maintain-quarantine":
        try:
            result = run_maintain_quarantine(
                vault,
                action=str(args.quarantine_action or "quarantine"),
                apply=bool(args.apply) and not bool(args.dry_run),
                limit=max(1, int(args.limit or 40)),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "graph-lint":
        try:
            result = run_graph_lint(vault, enqueue=bool(args.enqueue))
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "notes-sanitize":
        prefixes = list(args.prefix or [])
        try:
            result = run_notes_sanitize(
                vault,
                prefixes=prefixes or None,
                apply=not bool(args.dry_run),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "promote":
        if not args.rel:
            raise SystemExit("promote requires --rel")
        try:
            result = run_promote(vault, args.rel, force=bool(args.force))
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "promote-enqueue":
        if not args.rel:
            raise SystemExit("promote-enqueue requires --rel")
        try:
            result = run_promote_enqueue(vault, args.rel, reason="explicit")
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "promote-queued":
        try:
            result = run_promote_queued(
                vault,
                max_items=max(1, min(args.max_items, 10)),
                force=bool(args.force),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "raw-drain":
        stats = run_raw_drain(vault, dry_run=bool(args.dry_run), force=bool(args.force))
        # JSON only on stdout (logging stays on handlers / stderr)
        sys.stdout.write(json.dumps(stats, ensure_ascii=False, indent=2) + "\n")
        acc = stats.get("acceptance") or {}
        if args.dry_run:
            return 0 if stats.get("ok") else 1
        return 0 if stats.get("ok") and acc.get("flat_bots_gone") else 1
    if args.command == "vlm-ingest":
        target = args.path or args.rel
        if not target:
            raise SystemExit("vlm-ingest requires --path or --rel to image/folder")
        try:
            result = run_vlm_ingest(
                vault,
                target,
                model=args.model if args.model != config.default_model() else "",
                max_items=min(args.max_items, 3) if args.max_items else 2,
                max_tokens=min(args.max_tokens, 600) if args.max_tokens else 600,
                validate=bool(args.validate),
                vision_validate=bool(args.vision_validate),
            )
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "audio-ingest":
        try:
            result = run_audio_ingest(vault)
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "audio-loop":
        try:
            result = run_audio_loop(
                vault,
                sleep_seconds=max(1, int(args.sleep_seconds or 5)),
                once=False,
            )
        except KeyboardInterrupt:
            print(json.dumps({"ok": True, "stopped": True}))
            return 0
        except Exception as exc:  # noqa: BLE001
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    import os

    full = bool(args.full) or os.environ.get("SECOND_BRAIN_FULL", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if args.command == "orchestrate-hybrid":
        try:
            config.invalidate_api_base_cache()
            planner_override = (args.planner_model or "").strip()
            if not planner_override and cli_model_explicit and (args.model or "").strip():
                planner_override = args.model.strip()
            result = run_hybrid_orchestrate(
                vault,
                planner_model=planner_override,
                max_cycles=int(args.max_cycles or 0),
                once=bool(args.once),
                sleep_seconds=max(3, args.sleep_seconds),
                hubs_apply=bool(args.apply),
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2
    if args.command == "orchestrate":
        try:
            max_items = args.max_items if full else min(args.max_items, 5)
            max_files = args.max_files if full else (args.max_files or 3)
            if full and max_files == 0:
                max_files = 0
            result = run_orchestrate(
                vault,
                model=args.model,
                once=not bool(args.loop),
                loop=bool(args.loop),
                sleep_seconds=args.sleep_seconds,
                max_items=max_items,
                max_files=max_files,
                hubs_apply=bool(args.apply),
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "evolve":
        try:
            max_items = args.max_items if full else min(args.max_items, 3)
            result = run_evolve(
                vault,
                model=args.model,
                sleep_seconds=max(60, args.sleep_seconds),
                max_items=max_items,
            )
        except RuntimeError as exc:
            print(str(exc))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
