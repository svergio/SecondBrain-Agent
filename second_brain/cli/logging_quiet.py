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


def strip_verbose_flag(argv: list[str]) -> tuple[bool, list[str]]:
    verbose = False
    out: list[str] = []
    for tok in argv:
        if tok == "--verbose":
            verbose = True
        else:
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