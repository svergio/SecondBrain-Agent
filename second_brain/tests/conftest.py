from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_vault_rag_db(tmp_path, monkeypatch):
    # reindex() drops every indexed path missing from the given vault; a tmp vault must never touch the real index.
    monkeypatch.setenv("VAULT_RAG_DB", str(tmp_path / "vault-rag-test.db"))
