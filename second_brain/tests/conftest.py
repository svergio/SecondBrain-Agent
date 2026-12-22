from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_sqlite_dbs(tmp_path, monkeypatch):
    # reindex() drops every indexed path missing from the given vault; a tmp vault must never touch the real index.
    monkeypatch.setenv("VAULT_RAG_DB", str(tmp_path / "vault-rag-test.db"))
    monkeypatch.setenv("AGENT_SESSIONS_DB", str(tmp_path / "agent-sessions-test.db"))
