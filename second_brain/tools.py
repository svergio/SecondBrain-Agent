from __future__ import annotations

import json
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from langchain.tools import tool

from . import config
from .safety import (
    assert_obsidian_writable,
    assert_planner_vault_delete,
    assert_writable,
    resolve_path,
)
from .skills import tool_list_skills, tool_load_skill
from .thinking import SequentialThinkingSession

_SSL_INSECURE = ssl._create_unverified_context()


def _ssl_context_for_url(url: str) -> ssl.SSLContext | None:
    """Insecure TLS only for local Obsidian/MCP; verify for external fetches."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
        return _SSL_INSECURE
    return None


def vault_url_path(rel_path: str, *, trailing_slash: bool = False) -> str:
    norm = rel_path.replace("\\", "/").lstrip("/")
    parts = [p for p in norm.split("/") if p]
    encoded = "/".join(urllib.parse.quote(p, safe="") for p in parts)
    if trailing_slash and encoded and not encoded.endswith("/"):
        encoded += "/"
    return encoded


def obsidian_request(
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    content_type: str | None = None,
    accept: str = "application/json",
    timeout: int = 30,
    headers: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    key = config.obsidian_api_key()
    if not key:
        raise RuntimeError("OBSIDIAN_API_KEY missing (and plugin data.json unavailable)")
    url = f"{config.obsidian_base()}{path}"
    req_headers: dict[str, str] = {"Authorization": f"Bearer {key}", "Accept": accept}
    if body is not None:
        req_headers["Content-Type"] = content_type or "text/markdown"
    if headers:
        req_headers.update(headers)
    if extra_headers:
        req_headers.update(extra_headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, context=_SSL_INSECURE, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"Obsidian HTTP {exc.code}: {detail or exc.reason}") from exc


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: int = 300) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    key = config.api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tool_read_file(path: str, offset: int | None = None, limit: int | None = None) -> str:
    p = resolve_path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max((offset or 1) - 1, 0)
    end = len(lines) if not limit else min(len(lines), start + max(limit, 1))
    chunk = lines[start:end]
    numbered = [f"{i + start + 1}:{line}" for i, line in enumerate(chunk)]
    return "\n".join(numbered) if numbered else "(empty)"


def _vault_rel_if_non_machine(p: Path) -> str | None:
    try:
        vault = config.vault_root().resolve()
        if p == vault or vault not in p.parents:
            return None
        rel = p.relative_to(vault).as_posix()
        if "/_machine/" in f"/{rel}/" or rel.startswith("_machine/"):
            return None
        return rel
    except Exception:  # noqa: BLE001
        return None


def tool_write_file(path: str, content: str) -> str:
    p = resolve_path(path)
    assert_writable(p)
    rel = _vault_rel_if_non_machine(p)
    if rel is not None:
        return tool_obsidian_put(rel, content)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"wrote {p} ({len(content)} chars)"


def tool_edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    p = resolve_path(path)
    assert_writable(p)
    text = p.read_text(encoding="utf-8")
    if old_string not in text:
        raise ValueError("old_string not found")
    count = text.count(old_string)
    if not replace_all and count > 1:
        raise ValueError(f"old_string found {count} times; set replace_all=true or make it unique")
    new_text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    rel = _vault_rel_if_non_machine(p)
    if rel is not None:
        return tool_obsidian_put(rel, new_text)
    p.write_text(new_text, encoding="utf-8")
    return f"edited {p} replacements={count if replace_all else 1}"


def tool_list_dir(path: str, glob_pat: str | None = None) -> str:
    p = resolve_path(path)
    if not p.is_dir():
        raise NotADirectoryError(str(p))
    entries = sorted(p.glob(glob_pat)) if glob_pat else sorted(p.iterdir())
    rows = [f"{'dir' if e.is_dir() else 'file'}\t{e.name}" for e in entries[:200]]
    return "\n".join(rows) if rows else "(empty)"


def tool_run_shell(command: str, timeout_sec: int = 60) -> str:
    blocked = re.compile(r"(rm\s+-rf\s+/|diskutil\s+erase|mkfs\.|dd\s+if=)")
    if blocked.search(command):
        raise PermissionError("Command blocked by safety filter")
    proc = subprocess.run(
        ["/bin/zsh", "-lc", command],
        cwd=str(config.cwd()),
        capture_output=True,
        text=True,
        timeout=max(5, min(timeout_sec, 180)),
    )
    out = (proc.stdout or "")[-8000:]
    err = (proc.stderr or "")[-4000:]
    return f"exit={proc.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{err}"


def tool_fetch_url(url: str, max_chars: int = 8000) -> str:
    """HTTP GET and return stripped text (planner scrape; no browser)."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must be http(s)")
    max_chars = max(500, min(int(max_chars or 8000), 24_000))
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "second-brain/1.0", "Accept": "text/html,application/json,text/plain"},
    )
    with urllib.request.urlopen(req, timeout=45, context=_ssl_context_for_url(url)) as resp:
        raw = resp.read(512_000).decode("utf-8", errors="replace")
    # crude tag strip + whitespace collapse
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", raw)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = raw[:max_chars]
    return text[:max_chars]


def tool_web_search(query: str, max_results: int = 5) -> str:
    max_results = max(1, min(int(max_results or 5), 10))
    params = urllib.parse.urlencode({"q": query, "format": "json", "language": "ru", "safesearch": "1"})
    url = f"{config.searx_url()}/search?{params}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "second-brain/1.0"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    rows = []
    # Fetch a few extra so JEV can drop junk without starving the agent.
    for item in data.get("results", [])[: max_results + 4]:
        rows.append(f"- {item.get('title')}\n  {item.get('url')}\n  {(item.get('content') or '')[:240]}")
    raw = "\n".join(rows) if rows else "No results"
    if raw == "No results":
        return raw
    try:
        from .link_verify import jev_filter_searx_snippets

        filtered = jev_filter_searx_snippets(query, raw, force=False)
        # Keep at most max_results blocks after filter.
        blocks: list[str] = []
        cur: list[str] = []
        for line in filtered.splitlines():
            if line.startswith("- ") and cur:
                blocks.append("\n".join(cur))
                cur = [line]
            else:
                cur.append(line)
        if cur:
            blocks.append("\n".join(cur))
        return "\n".join(blocks[:max_results]) if blocks else filtered
    except Exception:  # noqa: BLE001
        return raw


class WebSearchUnavailable(RuntimeError):
    """SearXNG down or empty — wiki-write must fail-closed, not hallucinate."""


def searx_healthcheck(*, timeout: float = 8.0, query: str = "wikipedia") -> tuple[bool, str]:
    """Return (ok, reason). ok only if HTTP 200 and at least one search result."""
    base = config.searx_url()
    params = urllib.parse.urlencode({"q": query, "format": "json"})
    url = f"{base}/search?{params}"
    try:
        req = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": "second-brain/1.0"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
        if status != 200:
            return False, f"http={status}"
        data = json.loads(raw)
        n = len(data.get("results") or [])
        if n < 1:
            return False, "empty_results"
        return True, f"ok results={n}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def search_down_path(vault):
    from pathlib import Path

    return Path(vault) / "Wiki" / "_machine" / "SEARCH_DOWN.txt"


def set_search_down(vault, reason: str) -> None:
    import datetime as dt
    from pathlib import Path

    path = search_down_path(vault)
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    path.write_text(f"{ts}\nSEARCH_DOWN\n{reason}\n", encoding="utf-8")


def clear_search_down(vault) -> None:
    path = search_down_path(vault)
    if path.exists():
        path.unlink()


def assert_web_usable(web: str) -> str:
    """Raise WebSearchUnavailable if web blob is error/empty — do not feed LLM."""
    text = (web or "").strip()
    if not text:
        raise WebSearchUnavailable("empty web_search response")
    if text == "No results":
        raise WebSearchUnavailable("No results")
    if text.startswith("(web_search error:") or text.startswith("TOOL_ERROR"):
        raise WebSearchUnavailable(text)
    return text


def _vault_fs_path(rel: str):
    vault = config.vault_root().resolve()
    norm = rel.replace("\\", "/").lstrip("/")
    target = (vault / norm).resolve()
    if vault not in target.parents and target != vault:
        raise PermissionError(f"path outside vault: {rel}")
    return vault, target


def tool_obsidian_status() -> str:
    try:
        status, body = obsidian_request("GET", "/", accept="application/json", timeout=4)
        return f"http={status}\n{body[:2000]}"
    except Exception as exc:  # noqa: BLE001
        return (
            "http=503\n"
            + json.dumps(
                {
                    "authenticated": False,
                    "mode": "fs-fallback",
                    "rest_error": str(exc)[:120],
                }
            )
        )


def tool_obsidian_list(path: str = "") -> str:
    rel = (path or "").strip().lstrip("/")
    try:
        encoded = vault_url_path(rel, trailing_slash=bool(rel))
        if rel and not rel.endswith("/"):
            encoded = vault_url_path(rel, trailing_slash=True)
        status, body = obsidian_request("GET", f"/vault/{encoded}", accept="application/json", timeout=5)
        return f"http={status}\n{body[:6000]}"
    except Exception:  # noqa: BLE001
        _vault, target = _vault_fs_path(rel)
        if not target.is_dir():
            return "http=404\n[]"
        files = [
            f"{p.name}/" if p.is_dir() else p.name
            for p in sorted(target.iterdir())
            if not p.name.startswith(".")
        ]
        return f"http=200\n{json.dumps({'files': files[:250]}, ensure_ascii=False)}"


def tool_obsidian_get(path: str) -> str:
    rel = path.strip().lstrip("/")
    if not rel:
        raise ValueError("path is required")
    try:
        status, body = obsidian_request("GET", f"/vault/{vault_url_path(rel)}", accept="text/markdown", timeout=5)
        return f"http={status}\n{body[:12000]}"
    except Exception:  # noqa: BLE001
        _vault, target = _vault_fs_path(rel)
        if not target.is_file():
            return f"http=404\nNot found: {rel}"
        body = target.read_text(encoding="utf-8", errors="replace")
        return f"http=200\n{body[:12000]}"


def tool_obsidian_search(query: str, max_results: int = 10) -> str:
    max_results = max(1, min(int(max_results or 10), 20))
    try:
        params = urllib.parse.urlencode(
            {"query": query, "maxResults": max_results, "contextLength": 120, "maxMatchesPerFile": 5}
        )
        status, body = obsidian_request(
            "POST", f"/search/simple/?{params}", body=b"", content_type="text/plain", timeout=6
        )
        return f"http={status}\n{body[:8000]}"
    except Exception:  # noqa: BLE001
        vault = config.vault_root().resolve()
        q_low = (query or "").strip().casefold()
        hits = []
        if q_low:
            for md in vault.rglob("*.md"):
                rel = md.relative_to(vault).as_posix()
                if rel.startswith("Важно/") or "/_machine/" in f"/{rel}/":
                    continue
                try:
                    txt = md.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if q_low in rel.casefold() or q_low in txt.casefold():
                    hits.append({"filename": rel})
                    if len(hits) >= max_results:
                        break
        return f"http=200\n{json.dumps(hits, ensure_ascii=False)}"


def tool_vault_rag(query: str, k: int = 8) -> str:
    """Hybrid semantic+FTS search over the curated second-brain vault index."""
    from . import vault_rag

    hits = vault_rag.search(config.vault_root(), query, k=k)
    return vault_rag.format_hits(hits)


def tool_wiki_toc(query: str = "", kind: str = "", max_items: int = 60) -> str:
    """Read Wiki/_HOME.md concept map (generate if missing). Optional query/kind filter."""
    from .pipelines.wiki import load_state, write_wiki_home, wiki_home_path

    vault = config.vault_root()
    home = wiki_home_path(vault)
    if not home.is_file():
        try:
            write_wiki_home(vault, load_state(vault))
        except Exception as exc:  # noqa: BLE001
            return f"wiki_toc error: {exc}"
    if not home.is_file():
        return "wiki_toc: Wiki/_HOME.md missing (no written wiki pages yet)"
    text = home.read_text(encoding="utf-8", errors="replace")
    q = (query or "").strip().casefold()
    kind_s = (kind or "").strip().casefold()
    kind_map = {
        "technology": "## Technologies",
        "technologies": "## Technologies",
        "concept": "## Concepts",
        "concepts": "## Concepts",
        "term": "## Terms",
        "terms": "## Terms",
    }
    max_items = max(1, min(int(max_items or 60), 120))
    if kind_s and kind_s in kind_map:
        marker = kind_map[kind_s]
        if marker not in text:
            return f"wiki_toc: no section {marker}"
        chunk = text.split(marker, 1)[1]
        nxt = re.search(r"\n##\s+", chunk)
        section = marker + (chunk[: nxt.start()] if nxt else chunk)
        text = "\n".join(text.splitlines()[:8]) + "\n\n" + section.strip() + "\n"
    if q:
        kept: list[str] = []
        header: list[str] = []
        for line in text.splitlines():
            if line.startswith("#") or line.startswith(">") or line.startswith("updated_at") or line.startswith("written:"):
                header.append(line)
                continue
            if line.startswith("- ") and q in line.casefold():
                kept.append(line)
                if len(kept) >= max_items:
                    break
        return "\n".join(header + [""] + kept) if kept else f"wiki_toc: no matches for query={query!r}"
    # truncate long TOC to max_items bullets
    bullets = 0
    out_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("- "):
            bullets += 1
            if bullets > max_items:
                continue
        out_lines.append(line)
    if bullets > max_items:
        out_lines.append(f"\n… truncated ({bullets - max_items} more bullets; refine query/kind)")
    return "\n".join(out_lines)


def tool_vault_links(path: str) -> str:
    """Outgoing wikilinks, backlinks, and source_notes chain for a vault note."""
    from .pipelines.wiki_link import collect_vault_links

    rel = (path or "").strip()
    if not rel:
        raise ValueError("path required")
    payload = collect_vault_links(config.vault_root(), rel)
    return json.dumps(payload, ensure_ascii=False, indent=2)[:20_000]


def tool_vault_grep(pattern: str, path: str = "", max_hits: int = 40) -> str:
    """Exact/regex text search across vault markdown (skip Важно and _machine)."""
    pat = (pattern or "").strip()
    if not pat:
        raise ValueError("pattern required")
    max_hits = max(1, min(int(max_hits or 40), 120))
    vault = config.vault_root().resolve()
    rel_root = (path or "").strip().lstrip("/")
    root = (vault / rel_root).resolve() if rel_root else vault
    if vault not in root.parents and root != vault:
        raise PermissionError(f"path outside vault: {path}")
    if not root.exists():
        return "(no matches: path missing)"
    try:
        rx = re.compile(pat, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regex: {exc}") from exc
    rows: list[str] = []
    files = root.rglob("*.md") if root.is_dir() else [root]
    for md in files:
        if not md.is_file():
            continue
        try:
            rel = md.relative_to(vault).as_posix()
        except ValueError:
            continue
        if rel.startswith("Важно/") or "/_machine/" in f"/{rel}/":
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                rows.append(f"{rel}:{i}:{line.strip()[:240]}")
                if len(rows) >= max_hits:
                    return "\n".join(rows)
    return "\n".join(rows) if rows else "(no matches)"


def tool_calendar_now() -> str:
    """Current local/UTC datetime for diaries and periodic notes."""
    import datetime as dt

    local = dt.datetime.now().astimezone()
    utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    return (
        f"local={local.isoformat(timespec='seconds')}\n"
        f"utc={utc.isoformat()}\n"
        f"weekday={local.strftime('%A')}\n"
        f"date={local.date().isoformat()}"
    )


def tool_vision_peek(image_rel: str = "", prompt: str = "") -> str:
    """Describe a vault screenshot/attachment via local VLM (planner vision peek)."""
    from .pipelines.planner_vision import run_planner_vision_peek

    vault = config.vault_root()
    res = run_planner_vision_peek(
        vault,
        image_rel=image_rel or "",
        prompt=(prompt or "Опиши изображение кратко для второго мозга.").strip(),
        max_tokens=500,
        validate=False,
    )
    if not res.get("ok"):
        return f"vision_peek error: {res.get('error')}"
    text = str(res.get("text") or "")[:4000]
    return f"image={res.get('image')} model={res.get('model')}\n{text}"


def tool_transcribe_audio(path: str) -> str:
    """Transcribe an audio file via local STT (OpenAI-compatible /audio/transcriptions)."""
    from .gpu_lock import acquire_gpu
    from .pipelines.audio_stt import AUDIO_EXTS, stt_model, transcribe_audio

    raw = (path or "").strip()
    if not raw:
        return "transcribe_audio error: empty path"
    vault = config.vault_root().resolve()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        under_vault = (vault / candidate).resolve()
        if under_vault.is_file():
            candidate = under_vault
        else:
            candidate = resolve_path(raw)
    else:
        candidate = resolve_path(raw)
    if candidate.suffix.lower() not in AUDIO_EXTS:
        return f"transcribe_audio error: unsupported_ext:{candidate.suffix} allowed={sorted(AUDIO_EXTS)}"
    if not candidate.is_file():
        return f"transcribe_audio error: not a file: {candidate}"
    lock = acquire_gpu(vault, "audio-stt")
    try:
        text = transcribe_audio(candidate)
    except Exception as exc:  # noqa: BLE001
        return f"transcribe_audio error: {exc}"
    finally:
        lock.release()
    text = (text or "").strip()
    if not text:
        return f"transcribe_audio error: stt_empty path={candidate.name} model={stt_model()}"
    return f"path={candidate}\nmodel={stt_model()}\n{text[:8000]}"


def tool_scrape_site(url: str, css_selector: str = "", max_chars: int = 8000) -> str:
    """Fetch a page via Scrapling MCP when live, else urllib+selector fallback."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must be http(s)")
    max_chars = max(500, min(int(max_chars or 8000), 24_000))
    selector = (css_selector or "").strip()
    mcp_text = _scrapling_mcp_fetch(url, selector=selector, max_chars=max_chars)
    if mcp_text is not None:
        return mcp_text
    raw = tool_fetch_url(url, max_chars=max(max_chars, 12_000))
    if not selector:
        return raw[:max_chars]
    # crude CSS id/class / tag filter on stripped text is weak; prefer HTML slice
    try:
        html = _http_get_raw(url, max_bytes=512_000)
    except Exception:  # noqa: BLE001
        return raw[:max_chars]
    picked = _css_select_text(html, selector)
    return (picked or raw)[:max_chars]


def _http_get_raw(url: str, *, max_bytes: int = 512_000) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "second-brain/1.0", "Accept": "text/html,application/json,text/plain"},
    )
    with urllib.request.urlopen(req, timeout=45, context=_ssl_context_for_url(url)) as resp:
        return resp.read(max_bytes).decode("utf-8", errors="replace")


def _css_select_text(html: str, selector: str) -> str:
    sel = (selector or "").strip()
    if not sel:
        return ""
    # minimal: #id, .class, tag — extract matching element inner text
    chunks: list[str] = []
    if sel.startswith("#"):
        ident = re.escape(sel[1:])
        rx = re.compile(rf'(?is)<([a-z0-9]+)[^>]*\bid=["\']{ident}["\'][^>]*>(.*?)</\1>', re.I)
    elif sel.startswith("."):
        cls = re.escape(sel[1:])
        rx = re.compile(
            rf'(?is)<([a-z0-9]+)[^>]*\bclass=["\'][^"\']*\b{cls}\b[^"\']*["\'][^>]*>(.*?)</\1>',
            re.I,
        )
    else:
        tag = re.escape(sel.split()[0].split("[")[0])
        rx = re.compile(rf"(?is)<({tag})(?:\s[^>]*)?>(.*?)</\1>", re.I)
    for m in rx.finditer(html):
        inner = m.group(2)
        text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", inner)
        text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
        text = re.sub(r"(?is)<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            chunks.append(text)
        if sum(len(c) for c in chunks) > 24_000:
            break
    return "\n".join(chunks)


def _scrapling_mcp_fetch(url: str, *, selector: str = "", max_chars: int = 8000) -> str | None:
    base = (config.env("SCRAPLING_MCP_URL", "http://127.0.0.1:8042/mcp") or "").rstrip("/")
    token = config.env("SCRAPLING_MCP_AUTH_TOKEN", "")
    if not base:
        return None
    # quick liveness
    try:
        probe = urllib.request.Request(base, method="GET", headers={"Accept": "application/json"})
        if token:
            probe.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(probe, timeout=2.5) as resp:
            if int(getattr(resp, "status", 200) or 200) >= 500:
                return None
    except Exception:  # noqa: BLE001
        return None
    args: dict[str, Any] = {"url": url}
    if selector:
        args["css_selector"] = selector
        args["extraction_type"] = "markdown"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "make_request", "arguments": args},
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(base, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=60, context=_SSL_INSECURE) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None
    text = raw
    if "data:" in raw:
        parts = []
        for line in raw.splitlines():
            if line.startswith("data:"):
                parts.append(line[5:].strip())
        if parts:
            text = parts[-1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text[:max_chars] if text.strip() else None
    if isinstance(data, dict) and data.get("error"):
        return None
    result = data.get("result") if isinstance(data, dict) else data
    if isinstance(result, dict):
        content = result.get("content") or result.get("structuredContent") or result
        if isinstance(content, list):
            bits = []
            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    bits.append(str(item["text"]))
                else:
                    bits.append(str(item))
            out = "\n".join(bits)
        else:
            out = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    else:
        out = str(result)
    return (out or "")[:max_chars] or None


def _best_effort_snapshot(rel: str, *, op: str, command: str) -> None:
    try:
        from . import revisions

        revisions.snapshot_before_write(config.vault_root(), rel, op=op, command=command)
    except Exception:  # noqa: BLE001
        pass


def _best_effort_vault_rag_upsert(rel: str) -> None:
    try:
        from . import vault_rag

        vault = config.vault_root()
        local = vault / rel
        if local.is_file():
            vault_rag.upsert_path(vault, local, force=True)
    except Exception:  # noqa: BLE001
        pass


def _apply_heading_patch_fs(existing: str, operation: str, target_type: str, target: str, content: str) -> str:
    op = (operation or "append").strip().lower()
    ttype = (target_type or "heading").strip().lower()
    tgt = (target or "").strip()
    if ttype == "heading" and tgt:
        heading_leaf = tgt.split("::")[-1].strip().lstrip("#").strip()
        lines = existing.splitlines(keepends=True)
        match_idx = -1
        match_level = 0
        for idx, line in enumerate(lines):
            m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line.rstrip("\r\n"))
            if m and m.group(2).strip().casefold() == heading_leaf.casefold():
                match_idx = idx
                match_level = len(m.group(1))
                break
        if match_idx >= 0:
            end_idx = len(lines)
            for idx in range(match_idx + 1, len(lines)):
                m = re.match(r"^(#{1,6})\s+", lines[idx])
                if m and len(m.group(1)) <= match_level:
                    end_idx = idx
                    break
            patch_body = content if content.endswith("\n") else content + "\n"
            if op == "replace":
                new_lines = lines[: match_idx + 1] + ["\n", patch_body] + lines[end_idx:]
            elif op == "prepend":
                new_lines = lines[: match_idx + 1] + ["\n", patch_body] + lines[match_idx + 1 :]
            else:
                new_lines = lines[:end_idx] + (["\n"] if end_idx > match_idx + 1 else []) + [patch_body] + lines[end_idx:]
            return "".join(new_lines)
    if op == "prepend":
        return content + ("\n" if not content.endswith("\n") else "") + existing
    if op == "replace":
        return content if content.endswith("\n") else content + "\n"
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    return existing + sep + content


def tool_obsidian_append(path: str, content: str) -> str:
    rel = path.strip().lstrip("/")
    assert_obsidian_writable(rel)
    _best_effort_snapshot(rel, op="append", command="obsidian_append")
    try:
        status, body = obsidian_request(
            "POST",
            f"/vault/{vault_url_path(rel)}",
            body=content.encode("utf-8"),
            content_type="text/markdown",
            accept="application/json",
            timeout=6,
        )
        _best_effort_vault_rag_upsert(rel)
        return f"appended http={status} path={rel} chars={len(content)} {body[:200]}"
    except Exception:  # noqa: BLE001
        _vault, target = _vault_fs_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        target.write_text(existing + content, encoding="utf-8")
        _best_effort_vault_rag_upsert(rel)
        return f"appended http=200 path={rel} chars={len(content)} fs-fallback"


def tool_obsidian_patch(
    path: str,
    operation: str = "append",
    target_type: str = "heading",
    target: str = "",
    content: str = "",
) -> str:
    rel = path.strip().lstrip("/")
    assert_obsidian_writable(rel)
    _best_effort_snapshot(rel, op="patch", command="obsidian_patch")
    op_norm = (operation or "append").strip().lower()
    ttype_norm = (target_type or "heading").strip().lower()
    try:
        status, body = obsidian_request(
            "PATCH",
            f"/vault/{vault_url_path(rel)}",
            body=content.encode("utf-8"),
            content_type="text/markdown",
            accept="application/json",
            timeout=6,
            headers={
                "Operation": op_norm,
                "Target-Type": ttype_norm,
                "Target": urllib.parse.quote(target or "", safe=""),
            },
        )
    except Exception:  # noqa: BLE001
        _vault, fs_target = _vault_fs_path(rel)
        fs_target.parent.mkdir(parents=True, exist_ok=True)
        existing = fs_target.read_text(encoding="utf-8", errors="replace") if fs_target.is_file() else ""
        updated = _apply_heading_patch_fs(existing, op_norm, ttype_norm, target, content)
        fs_target.write_text(updated, encoding="utf-8")
        status, body = 200, "fs-fallback"
    if 200 <= int(status) < 300:
        _best_effort_vault_rag_upsert(rel)
    return f"patched http={status} path={rel} op={op_norm} target={target} chars={len(content)} {body[:200]}"


def tool_vault_delete_safe(path: str) -> str:
    """Delete a vault note file (planner/curator allowlist). Directories not allowed."""
    from .safety import _normalize_vault_rel

    rel = _normalize_vault_rel(path.strip().lstrip("/"))
    assert_planner_vault_delete(rel)
    assert_obsidian_writable(rel)
    _vault, local = _vault_fs_path(rel)
    if local.is_dir():
        raise PermissionError("vault_delete_safe: directories not supported")
    _best_effort_snapshot(rel, op="delete", command="vault_delete_safe")
    try:
        status, _body = obsidian_request(
            "DELETE",
            f"/vault/{vault_url_path(rel)}",
            timeout=6,
        )
        return f"deleted http={status} path={rel}"
    except Exception:  # noqa: BLE001
        if not local.exists():
            return f"deleted: already missing path={rel}"
        local.unlink()
        return f"deleted path={rel} fs-fallback"


def tool_obsidian_put(path: str, content: str) -> str:
    from .chat_slots import vault_write_lock

    rel = path.strip().lstrip("/")
    assert_obsidian_writable(rel)
    with vault_write_lock():
        _best_effort_snapshot(rel, op="overwrite", command="obsidian_put")
        try:
            status, body = obsidian_request(
                "PUT",
                f"/vault/{vault_url_path(rel)}",
                body=content.encode("utf-8"),
                content_type="text/markdown",
                accept="application/json",
                timeout=6,
            )
        except Exception:  # noqa: BLE001
            _vault, target = _vault_fs_path(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            status, body = 204, "fs-fallback"
        if 200 <= int(status) < 300:
            _best_effort_vault_rag_upsert(rel)
        return f"wrote http={status} path={rel} chars={len(content)} {body[:200]}"


def _todos_dir(vault: Path | None = None) -> Path:
    root = Path(vault) if vault is not None else config.vault_root()
    return root / "Raw" / "_machine" / "agent_todos"


def _todo_path(scope: str, vault: Path | None = None) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", (scope or "global-tandem").strip()).strip("-._") or "global-tandem"
    return _todos_dir(vault) / f"{safe[:120]}.json"


def tool_plan_read_() -> str:
    from .hybrid_checklist import format_checklist

    return format_checklist()


def tool_plan_write_(steps: list[str] | str, task: str = "") -> str:
    from .hybrid_checklist import format_checklist, parse_steps_arg, plan_write

    try:
        plan = plan_write(parse_steps_arg(steps), task=task)
    except ValueError as exc:
        return f"TOOL_ERROR plan_write_: {exc}"
    return format_checklist(plan)


def tool_plan_update_(step_id: int, status: str, evidence: str = "") -> str:
    from .hybrid_checklist import format_checklist, plan_update

    plan = plan_update(int(step_id), status, evidence=evidence)
    if not plan:
        return "TOOL_ERROR plan_update_: no active checklist (call plan_write_ first)"
    return format_checklist(plan)


def tool_todoread(scope: str = "global-tandem") -> str:
    """Read the persistent agent todo board for this session/pipeline scope."""
    path = _todo_path(scope)
    if not path.is_file():
        return f"# Todos ({scope})\n\n(empty)\n"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return f"TOOL_ERROR todos: {exc}"
    todos = list(data.get("todos") or [])
    lines = [f"# Todos ({scope})", ""]
    for t in todos:
        st = str(t.get("status") or "pending")
        mark = {"completed": "[x]", "cancelled": "[-]", "in_progress": "[~]"}.get(st, "[ ]")
        owner = str(t.get("owner") or "")
        oid = str(t.get("id") or "")
        content = str(t.get("content") or "")
        lines.append(f"- {mark} {oid}: {content}" + (f" ({owner})" if owner else ""))
    return "\n".join(lines) + "\n"


def tool_todowrite(todos_json: str, scope: str = "global-tandem") -> str:
    """Replace/update the todo board. Pass a JSON list of {id,content,status,owner}."""
    raw = (todos_json or "").strip()
    try:
        payload = json.loads(raw) if raw.startswith("[") or raw.startswith("{") else json.loads(f"[{raw}]")
    except json.JSONDecodeError as exc:
        return f"TOOL_ERROR todowrite: invalid JSON ({exc})"
    if isinstance(payload, dict) and "todos" in payload:
        items = list(payload.get("todos") or [])
    elif isinstance(payload, list):
        items = payload
    else:
        return "TOOL_ERROR todowrite: expected JSON list of todos"
    cleaned: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        cleaned.append(
            {
                "id": str(item.get("id") or f"t{i+1}"),
                "content": str(item.get("content") or "").strip(),
                "status": str(item.get("status") or "pending").strip().lower(),
                "owner": str(item.get("owner") or "").strip().lower(),
            }
        )
    path = _todo_path(scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"scope": scope, "todos": cleaned}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return tool_todoread(scope)


def gc_agent_todos(vault: Path | None = None) -> dict[str, Any]:
    """Prune completed/cancelled todos; keep pending/in_progress."""
    root = _todos_dir(vault)
    if not root.is_dir():
        return {"ok": True, "pruned": 0}
    pruned = 0
    for path in root.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            todos = list(data.get("todos") or [])
            active = [t for t in todos if str(t.get("status") or "") in {"pending", "in_progress"}]
            done_n = len(todos) - len(active)
            if done_n <= 0:
                continue
            data["todos"] = active
            data["completed_pruned"] = int(data.get("completed_pruned") or 0) + done_n
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            pruned += done_n
        except Exception:  # noqa: BLE001
            continue
    return {"ok": True, "pruned": pruned}


def _mcp_http_call(
    base_url: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: int = 60,
) -> str:
    """Streamable-HTTP MCP tools/call with initialize handshake."""
    base = (base_url or "").rstrip("/")
    if not base:
        raise RuntimeError("mcp base_url required")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    session_id = ""

    def _post(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        nonlocal session_id
        body = json.dumps(payload).encode("utf-8")
        req_headers = dict(headers)
        if session_id:
            req_headers["Mcp-Session-Id"] = session_id
        req = urllib.request.Request(base, data=body, headers=req_headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_INSECURE) as resp:
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or ""
            if sid:
                session_id = sid
            raw = resp.read().decode("utf-8", errors="replace")
        text = raw
        if "data:" in raw:
            parts = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
            if parts:
                text = parts[-1]
        try:
            data = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            data = {"raw": text}
        return data if isinstance(data, dict) else {"result": data}, session_id

    _post(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "second-brain", "version": "1.0"},
            },
        }
    )
    try:
        _post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    except Exception:  # noqa: BLE001
        pass
    data, _ = _post(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments or {}},
        }
    )
    if data.get("error"):
        return f"TOOL_ERROR mcp:{tool_name}: {json.dumps(data['error'], ensure_ascii=False)[:800]}"
    result = data.get("result") if isinstance(data, dict) else data
    if isinstance(result, dict):
        content = result.get("content") or result.get("structuredContent") or result
        if isinstance(content, list):
            bits = []
            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    bits.append(str(item["text"]))
                else:
                    bits.append(json.dumps(item, ensure_ascii=False) if not isinstance(item, str) else item)
            return "\n".join(bits)[:50_000]
        if isinstance(content, str):
            return content[:50_000]
        return json.dumps(content, ensure_ascii=False)[:50_000]
    return str(result)[:50_000]


def _duckdb_url() -> str:
    return (config.env("DUCKDB_MCP_URL", "http://127.0.0.1:4041/mcp") or "http://127.0.0.1:4041/mcp").rstrip("/")


def _jupyter_url() -> str:
    return (config.env("JUPYTER_MCP_URL", "http://127.0.0.1:4040/mcp") or "http://127.0.0.1:4040/mcp").rstrip("/")


def _duckdb_local_fallback(sql: str) -> str:
    try:
        import duckdb  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return f"TOOL_ERROR duckdb unavailable: {exc}"
    db_path = config.env("DUCKDB_PATH", "") or str(config.vault_root() / "Raw" / "_machine" / "analytics.duckdb")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(db_path)
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(200)
        if not cols:
            return f"ok rows={cur.rowcount if cur.rowcount is not None else 0}"
        lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
        for row in rows:
            lines.append("| " + " | ".join(str(x) for x in row) + " |")
        return "\n".join(lines)
    finally:
        con.close()


def tool_duckdb_query(sql: str) -> str:
    """Execute analytical SQL via duckdb-mcp (Excel replacement). Falls back to local duckdb."""
    sql_s = (sql or "").strip()
    if not sql_s:
        raise ValueError("sql required")
    try:
        return _mcp_http_call(_duckdb_url(), "execute_query", {"sql": sql_s}, timeout=90)
    except Exception as exc:  # noqa: BLE001
        fb = _duckdb_local_fallback(sql_s)
        if fb.startswith("TOOL_ERROR"):
            return f"TOOL_ERROR duckdb_query mcp={exc}; fallback={fb}"
        return f"(duckdb local fallback after mcp error: {exc})\n{fb}"


def tool_duckdb_schema(action: str = "list_tables", table: str = "") -> str:
    """Inspect analytics.duckdb schema via duckdb-mcp (list_tables / list_columns)."""
    act = (action or "list_tables").strip().lower()
    try:
        if act == "list_columns":
            return _mcp_http_call(
                _duckdb_url(),
                "list_columns",
                {"table_name": (table or "").strip() or "main"},
                timeout=60,
            )
        return _mcp_http_call(_duckdb_url(), "list_tables", {}, timeout=60)
    except Exception as exc:  # noqa: BLE001
        if act == "list_columns" and table:
            return _duckdb_local_fallback(f"DESCRIBE {table}")
        return _duckdb_local_fallback("SHOW TABLES")


def tool_jupyter_exec(code: str, timeout_sec: int = 30) -> str:
    """Execute Python in jupyter-mcp kernel; local python -c only if explicitly enabled."""
    code_s = (code or "").strip()
    if not code_s:
        raise ValueError("code required")
    timeout = max(5, min(int(timeout_sec or 30), 180))
    try:
        return _mcp_http_call(
            _jupyter_url(),
            "execute_code",
            {"code": code_s, "timeout": timeout},
            timeout=timeout + 15,
        )
    except Exception as exc:  # noqa: BLE001
        allow_local = (config.env("SECOND_BRAIN_JUPYTER_LOCAL_FALLBACK", "0") or "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not allow_local:
            return f"TOOL_ERROR jupyter_exec mcp={exc}; local fallback disabled"
        try:
            proc = subprocess.run(
                ["python3", "-c", code_s],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(config.REPO_ROOT),
            )
            out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            return f"(jupyter local fallback after mcp error: {exc})\n{out[:20_000]}"
        except Exception as exc2:  # noqa: BLE001
            return f"TOOL_ERROR jupyter_exec mcp={exc}; local={exc2}"


def _normalize_guard_rel(raw_path: str) -> str | None:
    """Normalize a write path to vault-relative posix, or None if outside the vault."""
    raw = (raw_path or "").strip()
    if not raw:
        return None
    vault = config.vault_root().resolve()
    p_in = Path(raw).expanduser()
    if not p_in.is_absolute():
        rel_raw = raw.replace("\\", "/").lstrip("/")
        try:
            return (vault / rel_raw).resolve().relative_to(vault).as_posix()
        except ValueError:
            return None
    try:
        return p_in.resolve().relative_to(vault).as_posix()
    except ValueError:
        return None
    except Exception:  # noqa: BLE001
        return None


def _is_intake_alternate_rel(rel: str) -> bool:
    r = (rel or "").replace("\\", "/").lstrip("/")
    return r.startswith("Raw/_machine/reviews/") or r.startswith("Raw/_machine/failures/")


def _is_ignored_machine_write(rel: str) -> bool:
    """Most _machine paths are infra; reviews/failures count as real single-note outputs."""
    r = (rel or "").replace("\\", "/").lstrip("/")
    if _is_intake_alternate_rel(r):
        return False
    return "/_machine/" in f"/{r}/" or r.startswith("_machine/")


def build_tools(
    thinking: SequentialThinkingSession,
    on_tool: Callable[[str], None] | None = None,
    *,
    include: set[str] | None = None,
    extra_tools: list[Any] | None = None,
    broker: Any | None = None,
    enable_delegate: bool = False,
    parent_model: str = "",
    session_id: str = "",
    target_note: str = "",
    allowed_write_paths: set[str] | None = None,
    max_written_notes: int = 1,
) -> list[Any]:
    written_vault_notes: set[str] = set()
    target_note_s = (target_note or "").replace("\\", "/").strip().lstrip("/")
    allowed_norm: set[str] = set()
    if allowed_write_paths:
        for p in allowed_write_paths:
            n = _normalize_guard_rel(str(p)) or str(p).replace("\\", "/").strip().lstrip("/")
            if n:
                allowed_norm.add(n)
    if target_note_s:
        allowed_norm.add(target_note_s)
    scope_active = bool(target_note_s) or bool(allowed_write_paths)

    def _check_single_note_write(raw_path: str) -> None:
        rel = _normalize_guard_rel(raw_path)
        if rel is None:
            return
        if _is_ignored_machine_write(rel):
            return
        if scope_active and rel not in allowed_norm and not _is_intake_alternate_rel(rel):
            scope_label = target_note_s or sorted(allowed_norm)
            raise PermissionError(
                f"SingleNoteScopeError: task is locked to target note '{scope_label}'; "
                f"modifying '{rel}' is forbidden."
            )
        if (
            int(max_written_notes) >= 1
            and rel not in written_vault_notes
            and len(written_vault_notes) >= int(max_written_notes)
        ):
            raise PermissionError(
                f"SingleNoteScopeError: agent may only modify {max_written_notes} note(s) per task; "
                f"already modified {sorted(written_vault_notes)}, refusing second note '{rel}'."
            )
        written_vault_notes.add(rel)

    def _wrap(name: str, fn: Callable[..., str]) -> Callable[..., str]:
        def inner(**kwargs: Any) -> str:
            if on_tool:
                on_tool(name)
            try:
                return fn(**kwargs)
            except Exception as exc:  # noqa: BLE001
                return f"TOOL_ERROR {type(exc).__name__}: {exc}"

        inner.__name__ = name
        inner.__doc__ = fn.__doc__ or name
        return inner

    @tool
    def read_file(path: str, offset: int = 0, limit: int = 0) -> str:
        """Read a UTF-8 text file within allowed roots."""
        return _wrap("read_file", lambda **_: tool_read_file(path, offset or None, limit or None))()

    @tool
    def write_file(path: str, content: str) -> str:
        """Create/overwrite a UTF-8 text file. Never write Важно. Prefer obsidian_put for vault notes."""

        def _do(**_: Any) -> str:
            _check_single_note_write(path)
            return tool_write_file(path, content)

        return _wrap("write_file", _do)()

    @tool
    def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        """Replace exact old_string with new_string in a file."""

        def _do(**_: Any) -> str:
            _check_single_note_write(path)
            return tool_edit_file(path, old_string, new_string, replace_all)

        return _wrap("edit_file", _do)()
    @tool
    def list_dir(path: str, glob: str = "") -> str:
        """List directory entries. Optional glob like *.md."""
        return _wrap("list_dir", lambda **_: tool_list_dir(path, glob or None))()

    @tool
    def run_shell(command: str, timeout_sec: int = 60) -> str:
        """Run a shell command under LOCAL_MINI_CWD."""
        return _wrap("run_shell", lambda **_: tool_run_shell(command, timeout_sec))()

    @tool
    def web_search(query: str, max_results: int = 5) -> str:
        """Search the web via local SearXNG."""
        return _wrap("web_search", lambda **_: tool_web_search(query, max_results))()

    @tool
    def fetch_url(url: str, max_chars: int = 8000) -> str:
        """Fetch a URL and return stripped text (planner scrape)."""
        return _wrap("fetch_url", lambda **_: tool_fetch_url(url, max_chars))()

    @tool
    def obsidian_status() -> str:
        """Check Obsidian Local REST API health."""
        return _wrap("obsidian_status", lambda **_: tool_obsidian_status())()

    @tool
    def obsidian_list(path: str = "") -> str:
        """List files/folders in the Obsidian vault (vault-relative path)."""
        return _wrap("obsidian_list", lambda **_: tool_obsidian_list(path))()

    @tool
    def obsidian_get(path: str) -> str:
        """Read a note from the Obsidian vault."""
        return _wrap("obsidian_get", lambda **_: tool_obsidian_get(path))()

    @tool
    def obsidian_search(query: str, max_results: int = 10) -> str:
        """Lexical Obsidian Local REST search (keyword). Prefer vault_rag for meaning."""
        return _wrap("obsidian_search", lambda **_: tool_obsidian_search(query, max_results))()

    @tool
    def vault_rag(query: str, k: int = 8) -> str:
        """Hybrid FTS+embedding search over curated second-brain notes (families/Wiki/distilled)."""
        return _wrap("vault_rag", lambda **_: tool_vault_rag(query, k))()

    @tool
    def wiki_toc(query: str = "", kind: str = "", max_items: int = 60) -> str:
        """Wiki/_HOME.md concept map. Prefer before vault_rag for multi-hop / cross-topic questions."""
        return _wrap("wiki_toc", lambda **_: tool_wiki_toc(query, kind, max_items))()

    @tool
    def vault_links(path: str) -> str:
        """Outgoing links, backlinks, and source_notes (Wiki→family→chat export) for one note."""
        return _wrap("vault_links", lambda **_: tool_vault_links(path))()

    @tool
    def vault_grep(pattern: str, path: str = "", max_hits: int = 40) -> str:
        """Exact/regex grep over vault markdown (skip Важно/_machine)."""
        return _wrap("vault_grep", lambda **_: tool_vault_grep(pattern, path, max_hits))()

    @tool
    def calendar_now() -> str:
        """Current local and UTC datetime for diaries/periodics."""
        return _wrap("calendar_now", lambda **_: tool_calendar_now())()

    @tool
    def vision_peek(image_rel: str = "", prompt: str = "") -> str:
        """Peek a vault image/screenshot with local VLM."""
        return _wrap("vision_peek", lambda **_: tool_vision_peek(image_rel, prompt))()

    @tool
    def transcribe_audio(path: str) -> str:
        """Transcribe vault/local audio (.ogg/.mp3/.wav/…) via STT."""
        return _wrap("transcribe_audio", lambda **_: tool_transcribe_audio(path))()

    @tool
    def scrape_site(url: str, css_selector: str = "", max_chars: int = 8000) -> str:
        """Scrape a site (Scrapling MCP if up, else urllib+selector)."""
        return _wrap("scrape_site", lambda **_: tool_scrape_site(url, css_selector, max_chars))()

    @tool
    def obsidian_append(path: str, content: str) -> str:
        """Append markdown to a vault note. Forbidden for Важно/."""

        def _do(**_: Any) -> str:
            _check_single_note_write(path)
            return tool_obsidian_append(path, content)

        return _wrap("obsidian_append", _do)()

    @tool
    def obsidian_patch(
        path: str,
        operation: str = "append",
        target_type: str = "heading",
        target: str = "",
        content: str = "",
    ) -> str:
        """Patch a vault note under a heading/block/frontmatter via Obsidian MCP/REST (or FS fallback)."""

        def _do(**_: Any) -> str:
            _check_single_note_write(path)
            return tool_obsidian_patch(path, operation, target_type, target, content)

        return _wrap("obsidian_patch", _do)()

    @tool
    def obsidian_put(path: str, content: str) -> str:
        """Create/overwrite a vault note. Forbidden for Важно/."""

        def _do(**_: Any) -> str:
            _check_single_note_write(path)
            return tool_obsidian_put(path, content)

        return _wrap("obsidian_put", _do)()
    @tool
    def vault_delete_safe(path: str) -> str:
        """Delete allowlisted draft/duplicate vault files (not Важно)."""
        return _wrap("vault_delete_safe", lambda **_: tool_vault_delete_safe(path))()

    @tool
    def sequentialthinking(
        thought: str,
        nextThoughtNeeded: bool,
        thoughtNumber: int,
        totalThoughts: int,
        isRevision: bool = False,
        revisesThought: int = 0,
        branchFromThought: int = 0,
        branchId: str = "",
        needsMoreThoughts: bool = False,
    ) -> str:
        """Reflective multi-step thinking. Use before complex vault edits."""
        payload = {
            "thought": thought,
            "nextThoughtNeeded": nextThoughtNeeded,
            "thoughtNumber": thoughtNumber,
            "totalThoughts": totalThoughts,
            "isRevision": isRevision,
            "revisesThought": revisesThought or None,
            "branchFromThought": branchFromThought or None,
            "branchId": branchId or None,
            "needsMoreThoughts": needsMoreThoughts,
        }
        return _wrap("sequentialthinking", lambda **_: thinking.process(payload))()

    @tool
    def list_skills() -> str:
        """List agent skills under .agents/skills (name + description)."""
        return _wrap("list_skills", lambda **_: tool_list_skills())()

    @tool
    def load_skill(name: str, ref: str = "") -> str:
        """Load an agent SKILL.md (or references/<ref>) by name. Use before OFM/bases/canvas writes."""
        return _wrap("load_skill", lambda **_: tool_load_skill(name, ref))()

    todo_scope = (session_id or "global-tandem").strip() or "global-tandem"

    @tool
    def todoread(scope: str = "") -> str:
        """Read the persistent agent todo board (working plan across model rotations)."""
        return _wrap("todoread", lambda **_: tool_todoread(scope or todo_scope))()

    @tool
    def todowrite(todos_json: str, scope: str = "") -> str:
        """Create/update the todo board. Pass JSON list of {id,content,status,owner}."""
        return _wrap("todowrite", lambda **_: tool_todowrite(todos_json, scope or todo_scope))()

    @tool
    def plan_read_() -> str:
        """Read the hybrid orchestrator checkbox checklist ([ ]/[~]/[x]/[!])."""
        return _wrap("plan_read_", lambda **_: tool_plan_read_())()

    @tool
    def plan_write_(steps: list[str] | str, task: str = "") -> str:
        """Create/replace hybrid checkbox steps (vault actions), not meta process fluff."""
        return _wrap("plan_write_", lambda **_: tool_plan_write_(steps, task=task))()

    @tool
    def plan_update_(step_id: int, status: str, evidence: str = "") -> str:
        """Mark checklist step pending|in_progress|done|failed with short evidence."""
        return _wrap(
            "plan_update_",
            lambda **_: tool_plan_update_(int(step_id), status, evidence=evidence),
        )()

    @tool
    def duckdb_query(sql: str) -> str:
        """Run analytical SQL on analytics.duckdb (replaces Excel). Prefer for tables/aggregations."""
        return _wrap("duckdb_query", lambda **_: tool_duckdb_query(sql))()

    @tool
    def duckdb_schema(action: str = "list_tables", table: str = "") -> str:
        """Inspect DuckDB tables/columns (list_tables or list_columns)."""
        return _wrap("duckdb_schema", lambda **_: tool_duckdb_schema(action, table))()

    @tool
    def jupyter_exec(code: str, timeout_sec: int = 30) -> str:
        """Execute Python in the Jupyter kernel for exact math/scripts."""
        return _wrap("jupyter_exec", lambda **_: tool_jupyter_exec(code, timeout_sec))()

    tools = [
        read_file,
        write_file,
        edit_file,
        list_dir,
        run_shell,
        web_search,
        fetch_url,
        scrape_site,
        calendar_now,
        vision_peek,
        transcribe_audio,
        obsidian_status,
        obsidian_list,
        obsidian_get,
        vault_rag,
        wiki_toc,
        vault_links,
        vault_grep,
        obsidian_search,
        obsidian_append,
        obsidian_patch,
        obsidian_put,
        vault_delete_safe,
        sequentialthinking,
        list_skills,
        load_skill,
        todoread,
        todowrite,
        plan_read_,
        plan_write_,
        plan_update_,
        duckdb_query,
        duckdb_schema,
        jupyter_exec,
    ]

    if enable_delegate and broker is not None:
        parent_target_note = target_note_s

        @tool
        def delegate_to_inkling(task: str, target_note: str = "", questions: str = "") -> str:
            """Delegate open-web deep research to the Inkling subagent for ONE specific target note.

            Pass a Cursor-style task brief:
            - task: concrete research objective and known context from the source chat
            - target_note: exact single vault note path being authored (e.g. 'Работа-DWH/Название.md')
            - questions: specific technical facts/URLs/CLI details to verify
            Returns a verified Research Dossier for that single note only.
            If target_note is empty, falls back to the parent agent target_note.
            """
            from .model_broker import run_inkling_delegate

            resolved = (target_note or "").strip() or parent_target_note
            return _wrap(
                "delegate_to_inkling",
                lambda **_: run_inkling_delegate(
                    broker,
                    task,
                    return_model=parent_model or config.decision_model(),
                    mode="web",
                    target_note=resolved,
                    questions=questions,
                ),
            )()

        @tool
        def vault_deep_search(query: str, target_note: str = "", scope_families: str = "") -> str:
            """Delegate multi-hop vault search to the Inkling subagent for ONE specific target note.

            Pass:
            - query: exact facts, entities, or overlaps to locate in the vault
            - target_note: exact single vault note path being authored (never ask for 2 notes at once)
            - scope_families: optional comma-separated family folders or Wiki subtrees to prioritize
            Returns [[wikilinks]] and verbatim excerpts scoped to that single note.
            If target_note is empty, falls back to the parent agent target_note.
            """
            from .model_broker import run_inkling_delegate

            resolved = (target_note or "").strip() or parent_target_note
            return _wrap(
                "vault_deep_search",
                lambda **_: run_inkling_delegate(
                    broker,
                    query,
                    return_model=parent_model or config.decision_model(),
                    mode="vault",
                    max_steps=16,
                    target_note=resolved,
                    scope_families=scope_families,
                ),
            )()

        tools.append(delegate_to_inkling)
        tools.append(vault_deep_search)
    if include is not None:
        tools = [t for t in tools if getattr(t, "name", None) in include]
    if extra_tools:
        tools.extend(extra_tools)
    return tools
