import json
from pathlib import Path

import pytest

from ace.agents import FileMemoryStore
from ace.cli import main
from ace.config import Arm, load_config
from ace.episode import envelope, run_episode
from ace.recording import summary, write_local
from ace.store import FileStore
from ace.tasks import ReferentialGenerator

MOCK = Path(__file__).parent.parent / "examples" / "mock-episode.yaml"


async def _run(tmp_path: Path, seed: int = 1):  # type: ignore[no-untyped-def]
    return await run_episode(
        load_config(MOCK),
        arm=Arm.A,
        seed=seed,
        store=FileStore(tmp_path / "artifacts"),
        memory=FileMemoryStore(tmp_path / "memory"),
        experiment_id="exp",
    )


def test_task_is_reproducible_from_its_seed() -> None:
    assert ReferentialGenerator().generate(7) == ReferentialGenerator().generate(7)
    assert ReferentialGenerator().generate(7) != ReferentialGenerator().generate(8)


def test_receiver_view_does_not_reveal_the_target() -> None:
    task = ReferentialGenerator().generate(3)
    assert "target" not in task.receiver_view
    assert "answer" not in json.dumps(task.receiver_view)


async def test_mock_episode_succeeds_and_counts_bytes(tmp_path: Path) -> None:
    result = await _run(tmp_path)
    assert result.success
    (msg,) = result.messages
    assert msg.raw_bytes == len(msg.text.encode())
    assert msg.wire_bytes == len(envelope(msg.text, 0)) > msg.raw_bytes


async def test_answer_never_reaches_the_receiver(tmp_path: Path) -> None:
    result = await _run(tmp_path)
    trace = json.loads(FileStore(tmp_path / "artifacts").get(result.trace_hash))
    user_turn = json.loads(trace["receiver_context"][1]["content"])
    assert set(user_turn) == {"candidates", "message"}
    # what the receiver was given (its own replies, which may name the answer, excluded)
    receiver_text = json.dumps([m for m in trace["receiver_context"] if m["role"] != "assistant"])
    assert json.dumps(result.task.sender_view) not in receiver_text
    assert json.dumps(result.task.answer) not in receiver_text


async def test_mock_episode_is_deterministic(tmp_path: Path) -> None:
    a, b = await _run(tmp_path / "a"), await _run(tmp_path / "b")
    keep = ("success", "action", "messages", "tokens", "config_hash", "task_id")
    sa, sb = summary(a), summary(b)
    assert {k: sa[k] for k in keep} == {k: sb[k] for k in keep}


async def test_local_record_has_messages_metrics_and_config_hash(tmp_path: Path) -> None:
    result = await _run(tmp_path)
    data = json.loads(write_local(result, tmp_path).read_text())
    assert data["config_hash"] == load_config(MOCK).config_hash()
    assert data["messages"][0]["wire_bytes"] > 0
    assert data["tokens"]["sender"]["provenance"] == ["estimated"]


def test_cli_runs_the_mock_episode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACE_DATABASE_URL", raising=False)
    assert main(["run", str(MOCK), "--out", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True
    assert Path(out["recorded"]["local"]).is_file()


def test_cli_reports_a_bad_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\n")
    assert main(["run", str(bad)]) == 2
    assert "invalid config" in capsys.readouterr().err
