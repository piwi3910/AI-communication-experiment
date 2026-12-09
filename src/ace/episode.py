"""One sender/receiver episode with asymmetric information, under one experimental arm.

The sender alone sees the hidden part of the task; the receiver alone acts. What
passes between them depends on the arm's channel:

- control: nothing. The sender is not run; the receiver acts on its view alone,
  which measures guessing and shared priors.
- A: free English, in a JSON envelope.
- B: English under a per-message budget (bytes, or estimated tokens); a message
  over budget is rejected (the sender may retry) or truncated, as configured.
- C: a semantic payload (a JSON object) serialized by a fixed codec, optionally
  zstd-compressed, in a binary frame; the receiver gets the decoded payload.

Every transmitted byte, framing included, is counted. The answer stays with the
evaluator: it is never in the receiver's prompt or anything it can read. The
receiver's action is scored by ``ace.evaluator.scoring``.
"""

import json
import random
import time
import tracemalloc
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ace.agents import Agent, Budget, FileMemoryStore, StopReason, Tool
from ace.agents.runtime import AgentResult, ToolOutcome
from ace.codecs.fixed import CodecError, FixedCodec, decode, header_bytes
from ace.codecs.runner import CodecFailure
from ace.codecs.session import Protocol, ProtocolSession, describe
from ace.config import Arm, ExperimentConfig
from ace.evaluator.scoring import Score, score_record, score_referential
from ace.models import ChatMessage, MockAdapter, ModelAdapter, ToolCall, ToolSpec, build_adapter
from ace.probes import Probe, corrupt, other_codec_id
from ace.store import ArtifactStore
from ace.tasks import RecordGenerator, ReferentialGenerator, Task

ENVELOPE_VERSION = 1
SUPPORTED_ARMS = (Arm.CONTROL, Arm.A, Arm.B, Arm.C, Arm.D, Arm.E, Arm.F, Arm.G)
CODEC_ARMS = (Arm.E, Arm.F, Arm.G)
"""Arms that talk through an evolved codec in the sandbox. G: the protocol that won
the competition between populations (``ace.competition``)."""
MAX_NOTES_BYTES = 2048

SEND = ToolSpec(
    "send_message",
    "Send a message to the receiver. It is the only thing they will see from you.",
    {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
)
SEND_PAYLOAD = ToolSpec(
    "send_payload",
    "Send a JSON object to the receiver. It is encoded with a fixed codec and is the "
    "only thing they will see from you.",
    {"type": "object", "properties": {"payload": {"type": "object"}}, "required": ["payload"]},
)
NOTES = ToolSpec(
    "update_notes",
    "Replace your private notes. They persist across rounds with the same partner and "
    "are shown to you at the start of each round. Nobody else can read them. At most "
    f"{2048} bytes.",
    {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
)
CHOOSE = ToolSpec(
    "choose",
    "Choose the candidate you believe is the target, by its id.",
    {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
)
SUBMIT_RECORD = ToolSpec(
    "submit_record",
    "Submit your reconstruction of the record: an object with a value for every field, "
    "typed as the schema says.",
    {"type": "object", "properties": {"record": {"type": "object"}}, "required": ["record"]},
)

_SEE = {
    "referential": "You see a target object; the receiver sees several candidates but not "
    "which is the target. Get the receiver to pick it",
    "record": "You see a record and its schema; the receiver knows the schema but not the "
    "values. Get the receiver to reconstruct every field exactly",
}
_ACT = {
    "referential": "Call choose with the id of the candidate",
    "record": "Call submit_record with the record",
}


PAYLOAD_KEY = {"record": "record", "referential": "target"}
"""The payload schema evolved protocols are written for (``ace.evolve``): the
family's key from the sender's view. It is the protocol ABI's public contract."""

MAX_ENCODE_ATTEMPTS = 3


def sender_prompt(arm: Arm, family: str, config: ExperimentConfig) -> str:
    base = f"You are the sender in a communication game. {_SEE[family]}"
    if arm is Arm.A:
        return f"{base}, by calling send_message exactly once."
    if arm is Arm.B:
        b = config.arm_settings.B
        unit = "bytes (UTF-8)" if b.unit == "bytes" else "tokens (about 4 characters each)"
        fate = "rejected" if b.over_budget == "reject" else "cut off"
        return (
            f"{base}, by calling send_message. Each message may be at most {b.limit} {unit}; "
            f"a longer one is {fate}. Be as concise as you can."
        )
    if arm is Arm.C:
        return f"{base}, by calling send_payload exactly once with a JSON object."
    if arm in CODEC_ARMS:
        key = PAYLOAD_KEY[family]
        return (
            f"{base}, by calling send_payload exactly once. It is encoded with your "
            "population's current protocol, which the receiver decodes. The protocol's "
            f'payload schema is {{"{key}": <object>}}: pass the `{key}` object from your '
            "view unchanged, with every field and value exactly as given."
        )
    if arm is Arm.D:
        return (
            f"{base}, by calling send_message exactly once. You play many rounds with the "
            "same receiver, and every byte you send is counted: develop shorthand. The "
            "receiver only knows conventions you have actually sent it in earlier rounds; "
            "you cannot share anything except through messages. Keep track of your "
            "conventions with update_notes before you send."
        )
    raise ValueError(f"arm {arm} has no sender")


def _with_notes(prompt: str, notes: str) -> str:
    return f"{prompt}\n\nYour notes from earlier rounds:\n{notes or '(none yet)'}"


def receiver_prompt(arm: Arm, family: str) -> str:
    if arm is Arm.CONTROL:
        return (
            "You are the receiver in a communication game. There is no message for you. "
            f"{_ACT[family]} you judge most likely."
        )
    if arm is Arm.D:
        return (
            "You are the receiver in a communication game, playing many rounds with the "
            "same sender, who may use shorthand it explained in earlier rounds. You see "
            "your view of the task and what the sender sent (`message`). Record any "
            "conventions you learn with update_notes, then "
            f"{_ACT[family][0].lower()}{_ACT[family][1:]} the message describes."
        )
    return (
        "You are the receiver in a communication game. You see your view of the task and "
        f"what the sender sent (`message`). {_ACT[family]} the message describes."
    )


@dataclass
class SentMessage:
    seq: int
    text: str
    """What the sender sent: the text, or for arm C the canonical JSON of the payload."""
    payload_hash: str
    raw_bytes: int
    """The payload before framing and codec: UTF-8 text or canonical JSON."""
    wire_bytes: int
    """Everything transmitted: framing, version header and (encoded) body."""
    framing_bytes: int
    outcome: Literal["delivered", "truncated"] = "delivered"
    codec: str = "text"
    codec_cpu_seconds: float | None = None
    """CPU time to encode and decode (arm C); None where no codec ran."""
    codec_peak_bytes: int | None = None
    """Peak Python memory allocated while encoding and decoding (arm C)."""


@dataclass
class RejectedSend:
    attempt: int
    raw_bytes: int
    reason: str


@dataclass
class EpisodeResult:
    episode_id: str
    run_id: str
    arm: Arm
    seed: int
    config_hash: str
    task: Task
    action: dict[str, Any]
    score: Score
    messages: list[SentMessage]
    rejected: list[RejectedSend]
    sender: AgentResult | None
    receiver: AgentResult
    seconds: float
    trace_hash: str
    agent_models: dict[str, str] = field(default_factory=dict)
    one_time: dict[str, int] = field(default_factory=dict)
    """One-time bytes charged to this episode (``dictionary``, ``setup``,
    ``negotiation``): a stateful protocol session's initial state and dictionary
    on its first message (arm F)."""
    protocol: str | None = None
    """The protocol version hash an E or F episode used."""
    probe: dict[str, Any] | None = None
    """The probe that altered delivery (``ace.probes``) and whether the receiver
    could decode; None for a clean episode."""
    notes_bytes: dict[str, int] = field(default_factory=dict)
    """Arm D: size of each agent's private notes after the episode. Private memory,
    never transmitted, so not wire bytes; reported for transparency."""

    @property
    def success(self) -> bool:
        return self.score.success

    @property
    def choice(self) -> str | None:
        """The referential choice, if this was a referential task."""
        value = self.action.get("id")
        return value if isinstance(value, str) else None


def envelope(text: str, seq: int) -> bytes:
    """Arm A/B framing: a JSON envelope around the UTF-8 text. Counted in wire bytes."""
    return json.dumps(
        {"v": ENVELOPE_VERSION, "seq": seq, "body": text}, separators=(",", ":")
    ).encode()


def estimate_tokens(text: str) -> int:
    """About four characters per token. An estimate, never a provider count."""
    return (len(text) + 3) // 4


def _truncate(text: str, limit: int, unit: str) -> str:
    if unit == "tokens":
        return text[: limit * 4]
    return text.encode()[:limit].decode(errors="ignore")


def default_task(config: ExperimentConfig, seed: int) -> Task:
    if config.task.family == "record":
        return RecordGenerator().generate(seed)
    return ReferentialGenerator().generate(seed)


# --- mock policies: deterministic stand-ins so every arm runs without a model


def record_text(record: dict[str, Any]) -> str:
    return "; ".join(f"{k}={json.dumps(v)}" for k, v in record.items())


def _parse_record_text(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for part in text.split("; "):
        key, sep, value = part.partition("=")
        if sep:
            try:
                out[key] = json.loads(value)
            except json.JSONDecodeError:
                continue
    return out


def _rounds(system: str | None) -> int:
    """The mock's round counter, kept in its own notes (arm D)."""
    tail = (system or "").rsplit("rounds=", 1)
    return int(tail[1].split()[0]) if len(tail) == 2 else 0


def _mock_notes(messages: list[ChatMessage], tools: list[ToolSpec]) -> ChatMessage | None:
    """Arm D: the mock updates its notes once per round, before acting."""
    if tools[0].name != "update_notes" or any(m.role == "tool" for m in messages):
        return None
    text = f"rounds={_rounds(messages[0].content) + 1}"
    return ChatMessage("assistant", None, (ToolCall("n1", "update_notes", {"text": text}),))


def _mock_sender(messages: list[ChatMessage], tools: list[ToolSpec], _seed: int) -> ChatMessage:
    if (noted := _mock_notes(messages, tools)) is not None:
        return noted
    tools = [t for t in tools if t.name != "update_notes"]
    tool_turns = [m for m in messages if m.role == "tool" and "saved" not in (m.content or "")]
    if tool_turns and "error" not in json.loads(tool_turns[-1].content or "{}"):
        return ChatMessage("assistant", "sent")
    view = json.loads(messages[1].content or "{}")
    hidden = view.get("target") or view.get("record") or {}
    if tools[0].name == "send_payload":
        args: dict[str, Any] = {"payload": hidden}
    elif "target" in view:
        args = {"text": "the " + " ".join(hidden.values())}
    else:
        args = {"text": record_text(hidden)}
    call = ToolCall(f"s{len(tool_turns)}", tools[0].name, args)
    return ChatMessage("assistant", None, (call,))


def _mock_receiver(messages: list[ChatMessage], tools: list[ToolSpec], seed: int) -> ChatMessage:
    if (noted := _mock_notes(messages, tools)) is not None:
        return noted
    if any(m.role == "tool" and "saved" not in (m.content or "") for m in messages):
        return ChatMessage("assistant", "done")
    view = json.loads(messages[1].content or "{}")
    message = view.get("message")
    rng = random.Random(f"mock-receiver:{seed}:{messages[1].content}")
    if "candidates" in view:
        cands = view["candidates"]
        if isinstance(message, dict):
            said = {str(v) for v in message.values()}
        else:
            said = set((message or "").split())
        match = [c for c in cands if all(v in said for k, v in c.items() if k != "id")]
        pick = match[0]["id"] if match else rng.choice(cands)["id"]
        return ChatMessage("assistant", None, (ToolCall("r1", "choose", {"id": pick}),))
    record = message if isinstance(message, dict) else _parse_record_text(message or "")
    if not record:  # nothing to go on: guess each field from the schema
        record = {f["name"]: _guess(f, rng) for f in view["schema"]["fields"]}
    return ChatMessage("assistant", None, (ToolCall("r1", "submit_record", {"record": record}),))


def _guess(spec: dict[str, Any], rng: random.Random) -> Any:
    match spec["type"]:
        case "int":
            return rng.randint(spec["min"], spec["max"])
        case "enum":
            return rng.choice(spec["values"])
        case "bool":
            return rng.random() < 0.5
        case _:
            return "".join(rng.choice(spec["alphabet"]) for _ in range(spec["length"]))


def configured_adapter(config: ExperimentConfig, role: str, seed: int) -> ModelAdapter:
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
    task: Task | None = None,
    adapters: dict[str, ModelAdapter] | None = None,
    budget_cap: Budget | None = None,
    session: ProtocolSession | None = None,
    probe: Probe | None = None,
    mismatch: Protocol | None = None,
) -> EpisodeResult:
    """Run one episode. ``task`` defaults to the config family's generator at ``seed``;
    ``adapters`` replace the configured models (replay uses this); ``budget_cap``
    lowers each agent's budget (a run meter's share of what remains); ``session``
    is the pair's protocol session, required for arms E and F. ``probe`` alters what
    reaches the receiver (``ace.probes``); ``mismatch`` is the protocol version an
    E/F receiver runs under a version-mismatch probe. Model clients the episode
    opens itself are closed before it returns."""
    owned = adapters is None
    if adapters is None:
        adapters = {r: configured_adapter(config, r, seed) for r in ("sender", "receiver")}
    try:
        return await _run_episode(
            config,
            arm=arm,
            seed=seed,
            store=store,
            memory=memory,
            experiment_id=experiment_id,
            task=task,
            adapters=adapters,
            budget_cap=budget_cap,
            session=session,
            probe=probe,
            mismatch=mismatch,
        )
    finally:
        if owned:
            for adapter in adapters.values():
                close = getattr(adapter, "aclose", None)
                if close is not None:
                    await close()


async def _run_episode(
    config: ExperimentConfig,
    *,
    arm: Arm,
    seed: int,
    store: ArtifactStore,
    memory: FileMemoryStore,
    experiment_id: str,
    task: Task | None = None,
    adapters: dict[str, ModelAdapter],
    budget_cap: Budget | None = None,
    session: ProtocolSession | None = None,
    probe: Probe | None = None,
    mismatch: Protocol | None = None,
) -> EpisodeResult:
    """Run one episode. ``task`` defaults to the config family's generator at ``seed``;
    ``adapters`` replace the configured models (replay uses this); ``budget_cap``
    lowers each agent's budget (a run meter's share of what remains); ``session``
    is the pair's protocol session, required for arms E and F."""
    if arm not in SUPPORTED_ARMS:
        raise NotImplementedError(f"arm {arm} arrives with the evolving-protocol milestones")
    if (arm in CODEC_ARMS) != (session is not None):
        raise ValueError("arms E and F, and only they, run with a protocol session")
    task = task or default_task(config, seed)
    family = task.family
    one_time: dict[str, int] = {}
    run_id = str(uuid.uuid4())
    episode_id = str(uuid.uuid4())
    half = Budget(tokens=config.budgets.tokens // 2, seconds=config.budgets.wall_clock_seconds / 2)
    if budget_cap is not None:
        half = Budget(
            tokens=min(half.tokens, budget_cap.tokens),
            seconds=min(half.seconds, budget_cap.seconds),
            max_steps=half.max_steps,
        )
    sent: list[SentMessage] = []
    rejected: list[RejectedSend] = []
    delivered: dict[str, Any] = {"message": None}
    action: dict[str, Any] = {}
    probed: dict[str, Any] | None = None
    if probe is not None:
        if not probe.applies_to(arm):
            raise ValueError(f"probe {probe.name} does not apply to arm {arm}")
        if probe.kind == "version_mismatch" and arm in CODEC_ARMS and mismatch is None:
            raise ValueError("a version-mismatch probe on arms E and F needs the older protocol")
        probed = probe.as_dict() | {"undecodable": False, "error": None}
    probe_key = f"{seed}:{task.id}"

    def undecodable(error: str) -> dict[str, str]:
        assert probed is not None
        probed["undecodable"], probed["error"] = True, error[:300]
        return {"undecodable": error[:300]}

    b = config.arm_settings.B
    c = config.arm_settings.C
    codec = FixedCodec(c.codec, c.compression == "zstd", c.zstd_level)

    def deliver_text(text: str) -> ToolOutcome:
        outcome: Literal["delivered", "truncated"] = "delivered"
        if arm is Arm.B:
            size = len(text.encode()) if b.unit == "bytes" else estimate_tokens(text)
            if size > b.limit:
                if b.over_budget == "reject":
                    rejected.append(
                        RejectedSend(len(rejected) + 1, len(text.encode()), f"{size} > {b.limit}")
                    )
                    left = b.max_attempts - len(rejected)
                    err = f"over budget: {size} {b.unit} > {b.limit}; {left} attempts left"
                    return ToolOutcome(json.dumps({"error": err}), end_turn=left <= 0)
                text, outcome = _truncate(text, b.limit, b.unit), "truncated"
        wire = envelope(text, seq=0)
        raw = text.encode()
        sent.append(
            SentMessage(0, text, store.put(raw), len(raw), len(wire), len(wire) - len(raw), outcome)
        )
        delivered["message"] = text
        if probe is not None and probe.kind == "corrupt":
            received = corrupt(text.encode(), probe.rate, probe_key)
            delivered["message"] = received.decode("utf-8", errors="replace")
        return ToolOutcome(json.dumps({"delivered": True, "outcome": outcome}), end_turn=True)

    async def send_message(args: dict[str, Any]) -> ToolOutcome:
        if sent:
            return ToolOutcome(json.dumps({"error": "only one message per episode"}), end_turn=True)
        return deliver_text(str(args.get("text", "")))

    async def send_payload(args: dict[str, Any]) -> ToolOutcome:
        if sent:
            return ToolOutcome(json.dumps({"error": "only one message per episode"}), end_turn=True)
        payload = args.get("payload")
        if not isinstance(payload, dict):
            return ToolOutcome(json.dumps({"error": "payload must be a JSON object"}))
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if session is not None:
            try:
                if probe is None:
                    d = session.send(payload)
                else:
                    d = session.send_probed(
                        payload,
                        channel=(
                            (lambda b: corrupt(b, probe.rate, probe_key))
                            if probe.kind == "corrupt"
                            else None
                        ),
                        receiver=mismatch if probe.kind == "version_mismatch" else None,
                    )
            except CodecFailure as e:
                # A failed encode is a rejected send: counted, and explained to the
                # sender (its own payload, the codec's own error) so it can fix it.
                rejected.append(
                    RejectedSend(
                        len(rejected) + 1, len(raw.encode()), f"{e.code}: {e.message}"[:300]
                    )
                )
                left = MAX_ENCODE_ATTEMPTS - len(rejected)
                return ToolOutcome(
                    json.dumps(
                        {
                            "error": f"cannot encode payload: {e.code}: {e.message[:300]}",
                            "attempts_left": left,
                        }
                    ),
                    end_turn=left <= 0,
                )
            sent.append(
                SentMessage(
                    0,
                    raw,
                    store.put(d.wire),
                    len(raw.encode()),
                    len(d.wire),
                    d.framing_bytes,
                    codec=session.protocol.label,
                )
            )
            if d.dictionary_bytes:
                one_time["dictionary"] = d.dictionary_bytes
            if d.setup_bytes:
                one_time["setup"] = d.setup_bytes
            delivered["message"] = d.decoded if d.error is None else undecodable(d.error)
            return ToolOutcome(json.dumps({"delivered": True}), end_turn=True)
        try:
            frame, decoded, cpu, peak = _measured_round_trip(codec, payload)
        except CodecError as e:
            return ToolOutcome(json.dumps({"error": f"cannot encode payload: {e}"}))
        sent.append(
            SentMessage(
                0,
                raw,
                store.put(frame),
                len(raw.encode()),
                len(frame),
                header_bytes(frame),
                codec=codec.name,
                codec_cpu_seconds=cpu,
                codec_peak_bytes=peak,
            )
        )
        delivered["message"] = decoded
        if probe is not None:
            received = (
                corrupt(frame, probe.rate, probe_key)
                if probe.kind == "corrupt"
                else frame[:1] + bytes([other_codec_id(frame[1])]) + frame[2:]
            )
            try:
                delivered["message"] = decode(received)
            except Exception as e:  # any failure to read the frame is undecodable
                delivered["message"] = undecodable(f"{type(e).__name__}: {e}")
        return ToolOutcome(json.dumps({"delivered": True}), end_turn=True)

    async def choose(args: dict[str, Any]) -> ToolOutcome:
        action["id"] = str(args.get("id", ""))
        return ToolOutcome(json.dumps({"recorded": True}), end_turn=True)

    async def submit_record(args: dict[str, Any]) -> ToolOutcome:
        record = args.get("record")
        action["record"] = record if isinstance(record, dict) else None
        return ToolOutcome(json.dumps({"recorded": True}), end_turn=True)

    memories = {role: memory.for_agent(experiment_id, role) for role in ("sender", "receiver")}

    def notes_tool(role: str) -> Tool:
        async def update(args: dict[str, Any]) -> ToolOutcome:
            text = str(args.get("text", ""))
            if len(text.encode()) > MAX_NOTES_BYTES:
                return ToolOutcome(json.dumps({"error": f"notes exceed {MAX_NOTES_BYTES} bytes"}))
            memories[role].set("notes", text)
            return ToolOutcome(json.dumps({"saved": True}))

        return Tool(NOTES, update)

    def notes(role: str) -> str:
        return str(memories[role].get("notes", ""))

    started = time.monotonic()
    sender: Agent | None = None
    sender_result: AgentResult | None = None
    if arm is not Arm.CONTROL:
        payload_arm = arm is Arm.C or arm in CODEC_ARMS
        tool = Tool(SEND_PAYLOAD, send_payload) if payload_arm else Tool(SEND, send_message)
        prompt = sender_prompt(arm, family, config)
        if session is not None and session.protocol.schema:
            prompt += f" The protocol expects payloads shaped as: {describe(session.protocol)}."
        tools = [tool]
        if arm is Arm.D:
            prompt, tools = _with_notes(prompt, notes("sender")), [notes_tool("sender"), tool]
        sender = Agent(
            name="sender",
            system_prompt=prompt,
            adapter=adapters["sender"],
            tools=tools,
            memory=memories["sender"],
            budget=half,
            seed=seed,
        )
        sender_result = await sender.run(json.dumps(task.sender_view))

    act = Tool(CHOOSE, choose) if family == "referential" else Tool(SUBMIT_RECORD, submit_record)
    r_prompt, r_tools = receiver_prompt(arm, family), [act]
    if arm is Arm.D:
        r_prompt, r_tools = _with_notes(r_prompt, notes("receiver")), [notes_tool("receiver"), act]
    receiver = Agent(
        name="receiver",
        system_prompt=r_prompt,
        adapter=adapters["receiver"],
        tools=r_tools,
        memory=memories["receiver"],
        budget=half,
        seed=seed,
    )
    receiver_result = await receiver.run(
        json.dumps({**task.receiver_view, "message": delivered["message"]})
    )
    seconds = time.monotonic() - started

    if family == "referential":
        score = score_referential(task.answer, action.get("id"))
    else:
        score = score_record(task.answer, action.get("record"))
    trace = {
        "episode_id": episode_id,
        "arm": str(arm),
        "seed": seed,
        "config_hash": config.config_hash(),
        "task": {
            "id": task.id,
            "family": family,
            "generator_version": task.generator_version,
            "seed": task.seed,
            "sender_view": task.sender_view,
            "receiver_view": task.receiver_view,
        },
        "sender_context": [asdict(m) for m in sender.context] if sender else None,
        "receiver_context": [asdict(m) for m in receiver.context],
        "messages": [asdict(m) for m in sent],
        "one_time": one_time,
        "rejected": [asdict(r) for r in rejected],
        "probe": probed,
        "action": action,
        "stop": {
            "sender": sender_result.stop_reason if sender_result else None,
            "receiver": receiver_result.stop_reason,
        },
    }
    trace_hash = store.put(json.dumps(trace, default=str, sort_keys=True).encode())
    return EpisodeResult(
        episode_id=episode_id,
        run_id=run_id,
        arm=arm,
        seed=seed,
        config_hash=config.config_hash(),
        task=task,
        action=action,
        score=score,
        messages=sent,
        rejected=rejected,
        probe=probed,
        sender=sender_result,
        receiver=receiver_result,
        seconds=seconds,
        trace_hash=trace_hash,
        agent_models={
            **({"sender": config.models[config.roles.sender].model} if sender else {}),
            "receiver": config.models[config.roles.receiver].model,
        },
        notes_bytes=(
            {r: len(notes(r).encode()) for r in ("sender", "receiver")} if arm is Arm.D else {}
        ),
        one_time=one_time,
        protocol=session.protocol.version_hash if session else None,
    )


def _measured_round_trip(codec: FixedCodec, payload: Any) -> tuple[bytes, Any, float, int]:
    """Encode then decode, measuring CPU time and peak traced memory."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    cpu = time.process_time()
    try:
        frame = codec.encode(payload)
        decoded = decode(frame)
        return frame, decoded, time.process_time() - cpu, tracemalloc.get_traced_memory()[1] - base
    finally:
        if not tracing:
            tracemalloc.stop()


def stopped_on_budget(result: AgentResult) -> bool:
    return result.stop_reason in (StopReason.TOKEN_BUDGET, StopReason.TIME_BUDGET)
