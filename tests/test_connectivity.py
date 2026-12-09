"""The pre-flight connectivity check, against a fake gateway."""

import json
from pathlib import Path

import httpx2
import pytest

from ace.cli import main
from ace.config import load_config
from ace.connectivity import check, report

QWEN = Path(__file__).parents[1] / "examples" / "baseline-qwen.yaml"
SECRET = "sk-test-not-a-real-key"


def gateway(
    models: list[str], completion: int = 200, seen: list[httpx2.Request] | None = None
) -> httpx2.Client:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(request)
        if request.headers.get("authorization") != f"Bearer {SECRET}":
            return httpx2.Response(401)
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"data": [{"id": m} for m in models]})
        body = {"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
        return httpx2.Response(completion, json=body if completion == 200 else {})

    return httpx2.Client(transport=httpx2.MockTransport(handler))


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FASTLLM_API_KEY", SECRET)


def test_a_served_model_that_answers_passes(key: None) -> None:
    seen: list[httpx2.Request] = []
    (c,) = check(load_config(QWEN), gateway(["qwen3-6-35b-a3b", "embed"], seen=seen))
    assert c.ok and c.stage == "completion" and c.latency_seconds is not None
    assert [r.url.path for r in seen] == ["/v1/models", "/v1/chat/completions"]
    assert json.loads(seen[1].content)["model"] == "qwen3-6-35b-a3b"
    assert SECRET not in json.dumps(report([c]))


def test_each_failure_names_its_stage(key: None, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_config(QWEN)
    (c,) = check(config, gateway(["qwen3.5-9b"]))
    assert (c.ok, c.stage) == (False, "listed") and "qwen3.5-9b" in c.detail
    (c,) = check(config, gateway(["qwen3-6-35b-a3b"], completion=503))
    assert (c.ok, c.stage) == (False, "completion")

    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    (c,) = check(config, httpx2.Client(transport=httpx2.MockTransport(down)))
    assert (c.ok, c.stage) == (False, "gateway")
    monkeypatch.setenv("FASTLLM_API_KEY", "wrong")
    (c,) = check(config, gateway(["qwen3-6-35b-a3b"]))
    assert (c.ok, c.stage, c.detail) == (False, "gateway", "GET /models returned 401")
    monkeypatch.delenv("FASTLLM_API_KEY")
    (c,) = check(config)
    assert (c.ok, c.stage) == (False, "key")


def test_runs_refuse_to_start_when_the_check_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("FASTLLM_API_KEY", raising=False)
    assert main(["check", str(QWEN)]) == 1
    assert main(["run", str(QWEN), "--out", str(tmp_path)]) == 3
    assert main(["matched", str(QWEN), "--out", str(tmp_path), "--no-db"]) == 3
    assert "connectivity check failed" in capsys.readouterr().err


def test_mock_models_pass_without_a_network() -> None:
    mock = Path(__file__).parents[1] / "examples" / "mock-episode.yaml"
    assert main(["check", str(mock)]) == 0
