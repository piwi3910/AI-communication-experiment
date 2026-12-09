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
