"""One sender/receiver episode with asymmetric information.

The sender alone sees which object is the target; the receiver alone acts, by
choosing among shuffled candidates labelled with random ids. The answer stays with
the scorer: it is never in the receiver's prompt or the transcript it can read.

Tasks come from ``ace.tasks`` (the seeded referential generator).
"""

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from ace.agents import Agent, Budget, FileMemoryStore, StopReason, Tool
from ace.agents.runtime import AgentResult, ToolOutcome
from ace.config import Arm, ExperimentConfig
from ace.evaluator.scoring import score_referential
from ace.models import ChatMessage, MockAdapter, ModelAdapter, ToolCall, ToolSpec, build_adapter
from ace.store import ArtifactStore
from ace.tasks import ReferentialGenerator, Task

ENVELOPE_VERSION = 1


SEND = ToolSpec(
    "send_message",
    "Send one message to the receiver. It is the only thing they will see from you.",
    {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
)
CHOOSE = ToolSpec(
    "choose",
    "Choose the candidate you believe is the target, by its id.",
    {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
)

SENDER_PROMPT = (
    "You are the sender in a communication game. You see a target object; the receiver "
    "sees several candidates but not which is the target. Describe the target so the "
    "receiver can pick it, by calling send_message exactly once."
)
RECEIVER_PROMPT = (
    "You are the receiver in a communication game. You see candidate objects and one "
    "message from the sender describing the target. Call choose with the id of the "
    "candidate the message describes."
)


@dataclass
class SentMessage:
    seq: int
    text: str
    payload_hash: str
    raw_bytes: int
    wire_bytes: int


@dataclass
class EpisodeResult:
    episode_id: str
    run_id: str
    arm: Arm
    seed: int
    config_hash: str
    task: Task
    choice: str | None
    success: bool
    messages: list[SentMessage]
    sender: AgentResult
    receiver: AgentResult
    seconds: float
    trace_hash: str
    agent_models: dict[str, str] = field(default_factory=dict)


def envelope(text: str, seq: int) -> bytes:
    """Arm A framing: a JSON envelope around the UTF-8 text. Counted in wire bytes."""
    return json.dumps(
        {"v": ENVELOPE_VERSION, "seq": seq, "body": text}, separators=(",", ":")
    ).encode()


# --- mock policies: deterministic stand-ins so the pipeline runs without a model


def _mock_sender(messages: list[ChatMessage], _tools: list[ToolSpec], _seed: int) -> ChatMessage:
    if any(m.role == "tool" for m in messages):
        return ChatMessage("assistant", "sent")
    target = json.loads(messages[1].content or "{}")["target"]
    text = "the " + " ".join(target.values())
    return ChatMessage("assistant", None, (ToolCall("s1", "send_message", {"text": text}),))


def _mock_receiver(messages: list[ChatMessage], _tools: list[ToolSpec], _seed: int) -> ChatMessage:
    if any(m.role == "tool" for m in messages):
        return ChatMessage("assistant", "chosen")
    view = json.loads(messages[1].content or "{}")
    said = view["message"].split()
    for c in view["candidates"]:
        if all(v in said for k, v in c.items() if k != "id"):
            return ChatMessage("assistant", None, (ToolCall("r1", "choose", {"id": c["id"]}),))
    return ChatMessage("assistant", None, (ToolCall("r1", "choose", {"id": "none"}),))


def _adapter(config: ExperimentConfig, role: str, seed: int) -> ModelAdapter:
    endpoint = config.models[getattr(config.roles, role)]
    if endpoint.kind == "mock":
        policy = _mock_sender if role == "sender" else _mock_receiver
        return MockAdapter(policy, seed=seed, model=endpoint.model)
    return build_adapter(endpoint, seed=seed)


async def run_episode(
    config: ExperimentConfig,
    *,
    arm: Arm,
    seed: int,
    store: ArtifactStore,
    memory: FileMemoryStore,
    experiment_id: str,
) -> EpisodeResult:
    if arm is not Arm.A:
        raise NotImplementedError(f"arm {arm} arrives in milestone 2; milestone 1 runs arm A")
    task = ReferentialGenerator().generate(seed)
    run_id = str(uuid.uuid4())
    episode_id = str(uuid.uuid4())
    half = Budget(tokens=config.budgets.tokens // 2, seconds=config.budgets.wall_clock_seconds / 2)
    sent: list[SentMessage] = []
    choice: dict[str, str | None] = {"id": None}

    async def send_message(args: dict[str, Any]) -> ToolOutcome:
        if sent:
            return ToolOutcome(json.dumps({"error": "only one message per episode"}), end_turn=True)
        text = str(args.get("text", ""))
        wire = envelope(text, seq=0)
        sent.append(SentMessage(0, text, store.put(text.encode()), len(text.encode()), len(wire)))
        return ToolOutcome(json.dumps({"delivered": True}), end_turn=True)

    async def choose(args: dict[str, Any]) -> ToolOutcome:
        choice["id"] = str(args.get("id", ""))
        return ToolOutcome(json.dumps({"recorded": True}), end_turn=True)

    started = time.monotonic()
    sender = Agent(
        name="sender",
        system_prompt=SENDER_PROMPT,
        adapter=_adapter(config, "sender", seed),
        tools=[Tool(SEND, send_message)],
        memory=memory.for_agent(experiment_id, "sender"),
        budget=half,
        seed=seed,
    )
    sender_result = await sender.run(json.dumps(task.sender_view))

    message = sent[0].text if sent else ""
    receiver = Agent(
        name="receiver",
        system_prompt=RECEIVER_PROMPT,
        adapter=_adapter(config, "receiver", seed),
        tools=[Tool(CHOOSE, choose)],
        memory=memory.for_agent(experiment_id, "receiver"),
        budget=half,
        seed=seed,
    )
    receiver_result = await receiver.run(json.dumps({**task.receiver_view, "message": message}))
    seconds = time.monotonic() - started

    trace = {
        "episode_id": episode_id,
        "task_id": task.id,
        "sender_context": [m.__dict__ for m in sender.context],
        "receiver_context": [m.__dict__ for m in receiver.context],
        "stop": {"sender": sender_result.stop_reason, "receiver": receiver_result.stop_reason},
    }
    trace_hash = store.put(json.dumps(trace, default=str, sort_keys=True).encode())
    return EpisodeResult(
        episode_id=episode_id,
        run_id=run_id,
        arm=arm,
        seed=seed,
        config_hash=config.config_hash(),
        task=task,
        choice=choice["id"],
        success=score_referential(task.answer, choice["id"]).success,
        messages=sent,
        sender=sender_result,
        receiver=receiver_result,
        seconds=seconds,
        trace_hash=trace_hash,
        agent_models={
            "sender": config.models[config.roles.sender].model,
            "receiver": config.models[config.roles.receiver].model,
        },
    )


def stopped_on_budget(result: AgentResult) -> bool:
    return result.stop_reason in (StopReason.TOKEN_BUDGET, StopReason.TIME_BUDGET)
