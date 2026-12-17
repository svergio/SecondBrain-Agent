from __future__ import annotations

from second_brain import tools


def test_python_calc_runs_in_isolated_venv(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_CALC_VENV", str(tmp_path / "calc-venv"))
    out = tools.tool_python_calc("print(2 + 2)")
    assert out.strip() == "4"
    assert (tmp_path / "calc-venv").is_dir()
    marker = (tmp_path / "calc-venv" / "pyvenv.cfg").stat().st_mtime
    assert tools.tool_python_calc("print(3 * 7)").strip() == "21"
    assert (tmp_path / "calc-venv" / "pyvenv.cfg").stat().st_mtime == marker


def test_python_calc_errors_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_CALC_VENV", str(tmp_path / "calc-venv"))
    assert tools.tool_python_calc("raise ValueError('x')").startswith("TOOL_ERROR python_calc exit=1")
    assert tools.tool_python_calc("import time; time.sleep(30)", timeout_sec=5).startswith(
        "TOOL_ERROR python_calc timeout"
    )
