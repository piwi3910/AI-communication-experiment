# MCP tool specification

The tools agents use to communicate and to evolve a protocol. They are the agents' only interface to the platform. The service is `ace.mcp.server.build_server`, which wraps `ace.mcp.tools.AgentTools`. The JSON schemas that MCP clients receive are generated from the typed signatures and pydantic models there, so the code is the normative schema and this document describes it.

## Scope and identity

The controller builds one server per agent, bound to an `AgentContext`: the agent's id, its population, the current episode and the experimental mode. No tool takes the caller's identity as an argument, so an agent cannot act as another agent.

Every call is its own database transaction under the `ace_agent` role. The database refuses what agents must not do even if a tool had a bug: activating a version, writing scores, reading tasks, answers, scores, evaluations or episodes, and releasing feedback.

Protocol versions are named by their version hash (`docs/protocol-abi.md`). Agents are named by their agent id. Both must belong to the caller's population. An unknown version and a version in another population give the same error, so the tools reveal nothing about other populations.

## Errors

A failed call returns an MCP tool error whose text contains `CODE: message`. The message names nothing outside the caller's scope.

| Code                | Meaning                                                                          |
| ------------------- | -------------------------------------------------------------------------------- |
| `E_INPUT`           | An argument is malformed: bad base64, not a JSON object, a limit exceeded.       |
| `E_UNKNOWN_VERSION` | No such protocol version in the caller's population.                             |
| `E_UNKNOWN_AGENT`   | No such peer in the caller's population, or the caller itself.                   |
| `E_UNUSABLE`        | The version is quarantined or rejected, so it never runs or gets promoted.       |
| `E_UNSUPPORTED`     | A stateful codec. The tools do not run stateful codecs yet.                      |
| `E_NOT_PROPOSED`    | The named peer did not propose this version.                                     |
| `E_BUSY`            | The message could not be ordered after retries. Retry.                           |
| `E_*` (codec)       | A codec failure from the sandbox: `E_ENCODE`, `E_DECODE`, `E_FUEL` and the rest. |

A call whose arguments do not match the schema is rejected before the tool runs. For example, `decision` must be `accept` or `reject`.

## Messaging

### `send_message(recipient, protocol_version, semantic_payload) -> Delivery`

The sandbox encodes `semantic_payload`, a JSON object, with the version's codec. The platform frames the result and delivers it to `recipient` in the current episode.

The frame is a frame-version byte, a codec-id byte (`0x10` for agent codecs), the first 4 bytes of the version hash and a LEB128 body length. It is counted in `framing_bytes` and `wire_bytes`.

The result is `{seq, raw_bytes, wire_bytes, framing_bytes}`. `raw_bytes` is the canonical JSON size of the payload. The message is stored with these counts in `messages`.

### `receive_messages(cursor = 0) -> Inbox`

Returns up to 100 messages addressed to the caller in the current episode with `seq > cursor`, plus the next cursor. Each message has `seq`, `sender`, `protocol_version` and `wire_bytes`, and one of:

- **Decoded mode:** `payload`, the result of running the version's decode in the sandbox, or `error` with the decode error code.
- **Raw mode:** `symbols`, the base64 codec body. The receiver decodes it itself if it chooses.

Messages carry no timestamps, artifact hashes, file names or episode ids. The sender's own messages are not in its inbox.

## Codecs

### `encode(protocol_version, payload) -> {data, size}` and `decode(protocol_version, data) -> {payload}`

These run the version's codec in the sandbox (`CodecRunner`, ACE-ADR-6) on base64 bytes. Nothing runs outside the sandbox. A quarantined or rejected version is refused before the sandbox is reached.

### `inspect_protocol(version) -> ProtocolInfo`

Returns the version, its parent, status, ABI version, source, schema, dictionary (base64) and dictionary size, rationale, lineage (nearest first) and whether it is the population's active version.

It never returns evaluation evidence, scores, tasks, answers or event details.

## Evolution

### `propose_protocol(parent_version, source, schema, rationale) -> {version, status, created, problems}`

Registers an immutable candidate with `parent_version` as its parent, or as a root when the parent is `null`, and records a proposal.

The source is validated first. Failing source is stored as a `quarantined` version, with the reasons in `problems`, and never runs. Proposing identical content again returns the existing version with `created: false`.

Proposing never activates. The database refuses an agent that tries.

### `test_protocol(candidate, public_cases) -> TestReport`

Round-trips 1 to 64 caller-supplied public cases through the candidate in the sandbox. Each case is encoded twice to check determinism, decoded, and compared canonically.

The report gives each case's outcome, raw and encoded sizes, total fuel and seconds. It is recorded against the candidate as a `tested` event, or as a `failed` event with the first error code.

Only the cases the agent gives are used. Hidden tasks never enter this tool.

### `negotiate_protocol(candidate, peer, decision, note = "") -> {candidate, decision, traffic_bytes}`

Records the caller's `accept` or `reject` of a candidate that `peer` proposed, with an optional note of at most 1 KiB.

`traffic_bytes` is the canonical JSON size of the arguments. It is stored in `negotiations` and counted in the results as negotiation cost.

### `request_promotion(candidate) -> {candidate, scheduled}`

Asks for independent evaluation of a candidate by appending a `promotion_requested` event, which the evaluator consumes. A repeat request while one is pending is not scheduled again.

Quarantined, rejected, active or retired versions are refused. Only the evaluator decides, and only it activates.

### `get_experiment_feedback(after = 0) -> {items: [{seq, aggregates}]}`

Returns the aggregates the evaluator has released to the caller's population with `seq > after`.

Only the evaluator role can write `approved_feedback`. The evaluator releases aggregates only, never answers or per-task outcomes.

## Residual channels

Recorded in [limitations](limitations.md):

- Sandbox fuel and seconds are returned to the caller about its own calls. They are not returned about other agents' calls.
- Message `seq` reveals how many messages the episode has carried, including those to other recipients.
- The `ace_agent` role can read all rows of `messages`, `proposals` and `negotiations` across populations. The tools scope every query, but row-level security is not yet enforced.
