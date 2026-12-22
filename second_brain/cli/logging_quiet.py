from __future__ import annotations

import logging
import os


_LOGGERS = (
    "httpx",
    "httpcore",
    "huggingface_hub",
    "sentence_transformers",
    "transformers",
    "urllib3",
)


_SB_COMMANDS = frozenset({"ask", "maintain", "read", "plan", "agents", "help", "version"})
_AGENT_FLAGS = frozenset({"--print", "--model", "--web", "--continue", "--yes", "--verbose", "--watch", "--full"})


def _command_token_index(argv: list[str]) -> int:
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--model" and i + 1 < len(argv):
            nxt = argv[i + 1]
            if not nxt.startswith("-") and nxt not in _SB_COMMANDS:
                i += 2
                continue
            i += 1
            continue
        if tok in _AGENT_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i
    return len(argv)


def strip_verbose_flag(argv: list[str]) -> tuple[bool, list[str]]:
    cmd_i = _command_token_index(argv)
    verbose = False
    out: list[str] = []
    for i, tok in enumerate(argv):
        if tok == "--verbose" and i < cmd_i:
            verbose = True
            continue
        out.append(tok)
    return verbose, out


def configure_sb_logging(*, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.ERROR
    root = logging.getLogger()
    root.setLevel(level)
    for handler in root.handlers:
        handler.setLevel(level)
    for name in _LOGGERS:
        logging.getLogger(name).setLevel(level)
        for handler in logging.getLogger(name).handlers:
            handler.setLevel(level)
    if verbose:
        os.environ.pop("SECOND_BRAIN_SB_QUIET", None)
        return
    os.environ["SECOND_BRAIN_SB_QUIET"] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_VERBOSITY", "error")
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")