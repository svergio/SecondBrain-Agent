from __future__ import annotations


def test_classify_internet_down(monkeypatch) -> None:
    from second_brain import provider_health

    monkeypatch.setattr(
        provider_health,
        "probe_models",
        lambda: {"ok": False, "models_ok": False, "running_ok": False},
    )
    monkeypatch.setattr(
        provider_health,
        "probe_public_internet",
        lambda **_: {"ok": False, "hits": 0, "total": 5, "min_ok": 2, "hosts": []},
    )
    out = provider_health.classify_outage()
    assert out["reason"] == provider_health.OUTAGE_INTERNET_DOWN


def test_classify_models_unreachable(monkeypatch) -> None:
    from second_brain import provider_health

    monkeypatch.setattr(
        provider_health,
        "probe_models",
        lambda: {"ok": False, "models_ok": False, "running_ok": False},
    )
    monkeypatch.setattr(
        provider_health,
        "probe_public_internet",
        lambda **_: {"ok": True, "hits": 4, "total": 5, "min_ok": 2, "hosts": []},
    )
    out = provider_health.classify_outage()
    assert out["reason"] == provider_health.OUTAGE_MODELS_UNREACHABLE


def test_classify_ok(monkeypatch) -> None:
    from second_brain import provider_health

    monkeypatch.setattr(
        provider_health,
        "probe_models",
        lambda: {"ok": True, "models_ok": True, "running_ok": True},
    )
    out = provider_health.classify_outage()
    assert out["reason"] == provider_health.OUTAGE_OK


def test_wait_provider_burst_then_ok(monkeypatch) -> None:
    from second_brain import provider_health

    calls = {"n": 0}

    def burst(*, rounds=None, sleep_sec=None):
        calls["n"] += 1
        return True

    monkeypatch.setattr(provider_health, "burst_recover_models", burst)
    monkeypatch.setattr(provider_health, "stop_requested", lambda: False)
    blips: list[bool] = []
    assert provider_health.wait_provider_or_stop(note_blip=lambda hit: blips.append(hit)) is True
    assert calls["n"] == 1
    assert blips == [False]


def test_wait_provider_stop_in_dormant(monkeypatch) -> None:
    from second_brain import provider_health

    monkeypatch.setattr(provider_health, "burst_recover_models", lambda **_: False)
    monkeypatch.setattr(
        provider_health,
        "classify_outage",
        lambda: {"reason": provider_health.OUTAGE_INTERNET_DOWN, "net": {"hits": 0, "total": 5}, "models": {}},
    )
    states = {"stop": False}

    def stop_req():
        return states["stop"]

    def fake_sleep(_sec):
        states["stop"] = True

    monkeypatch.setattr(provider_health, "stop_requested", stop_req)
    monkeypatch.setattr(provider_health.time, "sleep", fake_sleep)
    monkeypatch.setattr(provider_health.config, "outage_dormant_ping_sec", lambda: 30.0)
    assert provider_health.wait_provider_or_stop() is False


def test_connectivity_probes_default() -> None:
    from second_brain import config

    config.invalidate_yaml_cache()
    probes = config.connectivity_probes()
    assert len(probes) == 5
