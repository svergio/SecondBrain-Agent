from __future__ import annotations

from pathlib import Path


def test_load_packaged_yaml_config() -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    path = config.config_path()
    assert path.name == "second_brain.yaml"
    assert path.is_file()
    data = config.load_yaml_config(force=True)
    assert isinstance(data, dict)
    assert "models" in data
    assert "pipelines" in data
    assert "vault" in data


def test_env_overrides_yaml_models(monkeypatch) -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    monkeypatch.delenv("LOCAL_AGENT_MODEL", raising=False)
    monkeypatch.setenv("LOCAL_DECISION_MODEL", "env-decision-xyz")
    monkeypatch.setenv("LOCAL_TOOLS_MODEL", "env-tools-xyz")
    monkeypatch.setenv("LOCAL_VLM_MODEL", "env-vision-xyz")
    monkeypatch.setenv("LOCAL_STT_MODEL", "env-stt-xyz")
    assert config.decision_model() == "env-decision-xyz"
    assert config.agent_model() == "env-tools-xyz"
    assert config.vision_model() == "env-vision-xyz"
    assert config.stt_model() == "env-stt-xyz"


def test_stt_model_from_yaml(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    custom = tmp_path / "stt.yaml"
    custom.write_text(
        "models:\n  stt: whisper-from-yaml\n"
        "audio:\n  language: en\n  base_url: http://127.0.0.1:9000/v1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SECOND_BRAIN_CONFIG", str(custom))
    monkeypatch.delenv("LOCAL_STT_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_STT_LANG", raising=False)
    monkeypatch.delenv("LOCAL_AUDIO_BASE_URL", raising=False)
    monkeypatch.delenv("LOCAL_VLM_BASE_URL", raising=False)
    config.invalidate_yaml_cache()
    assert config.stt_model() == "whisper-from-yaml"
    assert config.stt_language() == "en"
    assert config.audio_api_base() == "http://127.0.0.1:9000/v1"


def test_llm_env_aliases(monkeypatch) -> None:
    from second_brain import config

    monkeypatch.delenv("OMLX_BASE_URL", raising=False)
    monkeypatch.delenv("OMLX_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-alias")
    assert config.api_base_primary() == "http://127.0.0.1:11434/v1"
    assert config.api_key() == "sk-test-alias"


def test_omlx_env_still_works(monkeypatch) -> None:
    from second_brain import config

    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("OMLX_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("OMLX_API_KEY", "omlx-key")
    assert config.api_base_primary() == "http://127.0.0.1:8000/v1"
    assert config.api_key() == "omlx-key"


def test_pipeline_tools_and_steps_from_yaml() -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    decide = config.pipeline_tools("curate_decide")
    assert "vault_rag" in decide
    assert "web_search" not in decide
    assert "fetch_url" not in decide
    assert config.pipeline_max_steps("curate_decide") == 16
    assert "todowrite" in decide
    assert "todoread" in decide

    stage = config.pipeline_tools("curate_stage")
    assert "vault_rag" in stage
    assert "obsidian_put" not in stage
    assert "vault_delete_safe" not in stage
    assert "todowrite" in stage
    assert config.pipeline_max_steps("curate_stage") == 8
    assert config.pipeline_max_tokens("curate_stage") == 8192

    for write_pipe in ("curate_write", "wiki_write", "thought_write"):
        tools = config.pipeline_tools(write_pipe)
        assert "delegate_to_inkling" in tools
        assert "web_search" not in tools
        assert "obsidian_put" not in tools
        assert "obsidian_patch" not in tools
        assert "obsidian_append" not in tools

    assert config.pipeline_max_steps("curate_write") == 6
    assert config.pipeline_max_tokens("curate_write") == 24576
    assert config.pipeline_max_tokens("thought_write") == 16384
    assert config.pipeline_max_tokens("wiki_write") == 12288
    assert config.pipeline_max_steps("hybrid_planner") == 24
    assert config.pipeline_max_tokens("hybrid_planner") == 4096
    assert "intake" in (config.load_yaml_config().get("pipelines") or {})
    assert "query" in (config.load_yaml_config().get("pipelines") or {})
    assert "python_calc" in config.pipeline_tools("hybrid_planner")
    assert "todowrite" in config.pipeline_tools("hybrid_planner")
    assert "plan_write_" in config.pipeline_tools("hybrid_planner")
    assert "plan_update_" in config.pipeline_tools("hybrid_planner")
    assert "plan_read_" in config.pipeline_tools("hybrid_planner")


def test_second_brain_config_override(tmp_path: Path, monkeypatch) -> None:
    from second_brain import config

    custom = tmp_path / "custom.yaml"
    custom.write_text(
        "models:\n  decision: custom-decision\n  tools: custom-tools\n"
        "pipelines:\n  curate_decide:\n    max_steps: 2\n    tools: [vault_rag]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SECOND_BRAIN_CONFIG", str(custom))
    monkeypatch.delenv("LOCAL_DECISION_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_MINI_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_AGENT_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_TOOLS_MODEL", raising=False)
    config.invalidate_yaml_cache()
    assert config.decision_model() == "custom-decision"
    assert config.agent_model() == "custom-tools"
    assert config.pipeline_max_steps("curate_decide") == 2
    assert config.pipeline_tools("curate_decide") == frozenset({"vault_rag"})


def test_prompt_model_placeholders() -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    text = config.load_prompt("orchestrate_plan.md")
    assert "{decision_model}" not in text
    assert config.decision_model() in text
    assert config.agent_model() in text
    assert config.vision_model() in text


def test_neutral_vault_default_without_env(monkeypatch) -> None:
    from second_brain import config

    monkeypatch.delenv("SECOND_BRAIN_VAULT", raising=False)
    assert config.vault_root() == (Path.home() / "SecondBrainVault").resolve()


def test_example_yaml_exists() -> None:
    example = Path(__file__).resolve().parents[1] / "config" / "second_brain.example.yaml"
    assert example.is_file()
    import yaml

    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert data["models"]["decision"]
    assert "curate_decide" in data["pipelines"]
    assert "curate_stage" in data["pipelines"]
    stage = data["pipelines"]["curate_stage"]
    assert int(stage.get("max_steps") or 0) >= 8
    write_tools = set(data["pipelines"]["wiki_write"].get("tools") or [])
    assert "web_search" not in write_tools
    assert "delegate_to_inkling" in write_tools


def test_token_budget_calculator_from_yaml():
    from second_brain import config

    assert config.calc_token_budget(source_count=1, total_chars=500) == 16384
    assert config.calc_token_budget(source_count=2, total_chars=500) == 24576
    assert config.calc_token_budget(source_count=4, total_chars=2_000_000) == 65536
    assert config.calc_token_budget(source_count=1, floor=12288) >= 12288
    assert config.snap_token_budget(100_000) == config.token_budget_max_output()


def test_token_budget_calc_tool_registered():
    from second_brain import config

    for name in ("wiki_write", "thought_write", "curate_write"):
        assert "token_budget_calc" in config.pipeline_tools(name)
