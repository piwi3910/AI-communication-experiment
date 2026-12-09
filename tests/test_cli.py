import pytest

from ace import __version__
from ace.cli import main


def test_version_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"ace {__version__}"


def test_no_arguments_exits_cleanly() -> None:
    assert main([]) == 0


def test_evolve_refuses_without_separate_agent_and_evaluator_roles(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from pathlib import Path

    for var in ("ACE_DATABASE_URL", "ACE_EVALUATOR_DATABASE_URL", "ACE_AGENT_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    config = Path(__file__).parents[1] / "examples" / "mock-baselines.yaml"
    assert main(["evolve", str(config)]) == 2
    assert "own roles" in capsys.readouterr().err
