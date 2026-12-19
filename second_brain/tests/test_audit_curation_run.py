from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path


def _load_audit():
    path = Path(__file__).resolve().parents[2] / "scripts" / "audit_curation_run.py"
    spec = importlib.util.spec_from_file_location("audit_curation_run", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_audit_log_checks_ignore_lines_before_since(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "Raw" / "_machine" / "revisions").mkdir(parents=True)
    audit = _load_audit()
    since = audit._parse_since("20261219T005725Z")
    before = (since - dt.timedelta(hours=2)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    after = (since + dt.timedelta(minutes=20)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    log = tmp_path / "hybrid.log"
    log.write_text(
        "\n".join(
            [
                f"{before},546 INFO [curate-research] model=inkling-2-mini digest_chars=0 source=trace",
                f"{before},323 INFO [curate-decide] digest mode (no tools) findings_chars=0",
                f"{after},888 INFO [curate-research] model=inkling-2-mini digest_chars=1295 source=agent",
                f"{after},958 INFO [curate-decide] digest mode (no tools) findings_chars=6940",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    report = audit.audit(vault, since, log)
    assert report["digest_chars"] == [1295]
    assert report["findings_chars"] == [6940]
    assert report["checks"]["research_digest_nonempty"] is True
    assert report["checks"]["decide_has_findings"] is True
