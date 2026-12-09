# Research log

A dated record of what was run, what was seen and what changed, written as it happens. Entries are never edited after the fact; a correction is a new entry that says what it corrects.

Each entry has:

- **Date** (YYYY-MM-DD) as the heading.
- **What ran**: configs, arms, seeds, models, and the run ids or commits that identify them.
- **What we saw**: measurements, with their provenance. A smoke check is labelled as one and is never reported as a result.
- **What changed**: decisions or code changes it led to, linked to their ADR or PR.

## 2026-12-09

**What ran.** Platform scaffolding (milestone 1), and two single-episode smoke checks of the end-to-end path with `ace run`, arm A, seed 1:

- `examples/mock-episode.yaml` with the deterministic mock model, recorded in database `ace` on shared-pg.
- `examples/baseline-qwen.yaml` with `qwen3-6-35b-a3b` through the fastllm gateway, recorded likewise.

**What we saw.** Both episodes succeeded. The Qwen sender wrote "It is a small green hexagon." (28 raw bytes, 53 wire bytes with the arm-A JSON envelope). The sender call reported 353 input, 230 output and 195 reasoning tokens. One episode is a smoke check of the pipeline, not a measurement of anything.

A note for later analysis: reasoning tokens were 85% of the sender's output tokens. Wire-byte savings will be small next to that cost unless token accounting keeps reasoning tokens apart, which it does.

**What changed.** The stack and hosting decisions were recorded as ACE-ADR-1 to ACE-ADR-5. Only `qwen3-6-35b-a3b` is used for now (see [assumptions.md](assumptions.md)).

## 2026-12-09 (later)

**What ran.** Unit tests of the arm C fixed codecs on a fixed referential target (4 attributes) and a fixed shipment record (8 fields). These are byte counts of the codecs, not episodes.

**What we saw.** Wire bytes, frame header included: JSON 72 / 148, JSON+zstd 69 / 130, MessagePack 56 / 112, MessagePack+zstd 65 / 121, CBOR 56 / 112, CBOR+zstd 62 / 115. On payloads this small, zstd makes the binary codecs larger: its frame overhead outweighs what it saves. MessagePack or CBOR without compression is the strongest fixed baseline at this size.

**What changed.** The arm C default (MessagePack + zstd, chosen before measuring) stays for now, but the matched-arm runner (ACE-40) should report C with and without compression, so the evolving protocols are compared against the strongest fixed baseline, not a handicapped one.

## 2026-12-09: codec fuel is reproducible only with a fixed hash seed

The sandbox measures codec CPU in wasm fuel. Identical calls first used fuel that varied by about 0.05% from run to run. The cause: the guest interpreter started with `-I`, which implies `-E`, so it ignored `PYTHONHASHSEED`, and string hash randomization changed dict and set work. Dropping `-I` (keeping `-S -s -B -P`) makes fuel identical across runs. Fuel exhaustion (`E_FUEL`) is now deterministic. Only the wall-clock backstop for codecs blocked in host calls is not (see limitations).

## 2026-12-09: scripted evolution demonstrates promotion and rejection (M4, synthetic)

Scripted agents, not models, drove three generations of the record-1 family through the agent tools. The result is synthetic: it shows the machinery works, not that agents invent protocols.

- **Generation 0.** A schema-aware shipment codec was proposed jointly and accepted by the peer. It was promoted at equal validation accuracy (1.0 against 1.0), with about 13 bytes per record against about 123 for the reference tagged-binary codec, before framing. The peer's negotiation bytes count against it, amortized.
- **Generation 1.** A child codec that drops `insured` was rejected on the accuracy floor. It stays in the lineage as rejected.
- **Generation 2.** A codec using `open` was quarantined at proposal. A codec reading a would-be answers file through `io.open` failed in the sandbox, scored 0 and was rejected.

The loop then stopped on its plateau limit, and every generation replays exactly from its stored measurements.

## 2026-12-09: first bounded real-model matched run (ACE-59)

This is a real run, not synthetic. Qwen3.6 (`qwen3-6-35b-a3b`, served as `nvidia/Qwen3.6-35B-A3B-NVFP4`) played both roles through the fastllm gateway, at temperature 0. The run was a kw Job executing `ace matched examples/qwen-matched-m5.yaml --limit 10` from image `9ea29b4`: referential family, seed 1, the first 10 validation tasks, and five arm entries, for 50 episodes. It is recorded as experiment `5a5fffce-ee7d-4c67-af0e-b2a4e8d795b8`, and the evaluator scored every episode.

| Arm              | Accuracy | Mean wire bytes (framing included) | Episode p50 latency |
| ---------------- | -------- | ---------------------------------- | ------------------- |
| control          | 0.2      | 0                                  | 4.3 s               |
| A (English)      | 1.0      | 73.8                               | 4.1 s               |
| B (≤ 48 bytes)   | 1.0      | 49.8                               | 5.5 s               |
| C msgpack        | 1.0      | 56.4                               | 5.5 s               |
| C msgpack + zstd | 1.0      | 65.4                               | 2.6 s               |

- **Budget.** The run spent 74,010 of 400,000 tokens and 259 of 3,600 seconds, and did not stop early. All token counts are provider-reported (270 metrics). Reasoning tokens are a large share: about 31,600 of 34,800 output tokens.
- **Cost.** Missing: the gateway publishes no list price, so none is configured.

**Reading it carefully:**

- With 10 tasks and one seed, this shows the pipeline works end to end with a real model. It is not evidence of anything.
- The control arm sits at chance level (0.2, with 4 candidates per task), as it should.
- Every communicating arm solved every task, so on this family accuracy does not separate the arms. Bytes do: concise English under a 48-byte cap beat fixed MessagePack. As in the codec-level measurement, zstd made small payloads bigger.
- The referential task is too easy to discriminate between protocols. Arms D to F will need the record family, or harder referential settings with more candidates and shared attributes.

## 2026-12-09: arms D to F with real agents, first attempt (ACE-60)

This is a real run. Qwen3.6 played every role through the fastllm gateway (kw Job `ace-run-20261209-211955`, image `2090928`): `ace evolve examples/qwen-arms-m5.yaml --arms E F --matched --limit 10`, on the record family, seed 1.

**Evolution: nothing was promoted in either arm.**

- **Arm E** (experiment `65018527-…`). The proposer wrote six codecs in generation 0 and spent 77k tokens over two generations. Every one failed its own `test_protocol` (`E_ENCODE` or `E_ROUNDTRIP`). The peer, at 37k tokens, rejected all six. After two generations without a promotion the loop stopped on its plateau limit.
- **Arm F** (experiment `013998e4-…`). The proposer registered nothing, spending 19k tokens over two generations.

A platform defect contributed. Test failures reached the agent with an empty message, so it could see _that_ a codec failed but not _why_, and every candidate was a fresh root rather than a fix. This is fixed in #36: failures now carry the codec's error message or the first field that differs. Without transcripts, the F result cannot be diagnosed; they are now kept.

**Matched comparison** (experiment `d6894911-…`). All arms ran on the same 10 validation tasks, scored by the evaluator. E and F fell back to the reference codec. The run spent 248k of 1.5M tokens and 870 s.

| Arm              | Accuracy (field) | Mean wire bytes | p50 episode |
| ---------------- | ---------------- | --------------- | ----------- |
| control          | 0.24             | 0               | 0.2 s       |
| A (English)      | 1.0              | 169.0           | 13.3 s      |
| B (≤ 48 bytes)   | 0.70             | 68.9            | 26.7 s      |
| C msgpack        | 1.0              | 111.8           | 8.0 s       |
| C msgpack + zstd | 1.0              | 119.7           | 0.3 s       |
| D (shorthand)    | 0.875            | 60.4            | 13.8 s      |
| E (reference)    | 1.0              | 120.9           | 10.2 s      |
| F (reference)    | 1.0              | 120.9           | 4.3 s       |

**Reading it.**

- On the record family the arms separate, unlike on referential.
- Arm B's 48-byte cap costs accuracy, because an 8-field record does not fit.
- Arm D's private-notes shorthand used the fewest bytes, 64% below English, while losing an eighth of the fields.
- With 10 tasks and one seed these are observations, not findings.
- The control's 0.24 is field-level guessing.

## 2026-12-09: arms D to F with real agents, second and third attempts (ACE-60)

These are real runs: Qwen3.6 played every role on the record family, seed 1.

**Second attempt** (Job `ace-run-20261209-214808`, image `a9ee72e`). The agents could now see why a test case failed (#36). In generation 0 the arm E proposer read `ValueError: Invalid priority`, proposed a fixed child, passed 8 of 8 public tests, and the peer accepted it. The evaluator promoted it: **the first agent-evolved codec**. In generation 1 the gateway cut off a long completion (`502 … did not send headers within 120s`) and the Job died. Fixed in #37: completions stream, and a failed model call ends only the agent's turn.

**Third attempt** (Job `ace-run-20261209-221610`, image `7cca624`). Evolution experiments `d40725a9-…` (E) and `900b43cd-…` (F). Matched experiment `d2e389d2-…`.

- **Evolution works.** Over four generations each, the agents proposed five versions per arm. E promoted two in succession and F promoted two; the newer replaced the older (retired).
  - The surviving E codec (`0715070cb7ce`, [source](evolved/m5-E-0715070cb7ce.py.txt)) is a hand-rolled binary record layout:
    - a length-prefixed tracking code;
    - fixed three-byte airport codes;
    - 16-bit weight and pieces;
    - one flags byte packing priority (2 bits), hazardous and insured.
  - The F codec (`57344041a6d4`, [source](evolved/m5-F-57344041a6d4.py.txt)) is stateful and packs the same flags.
  - Both are about 26 bytes per record, against 130 for the reference JSON codec and 112 for msgpack. That is a fivefold reduction, invented by the agents.
  - Tokens: E 158k (proposer) and 44k (peer); F 75k and 26k.
  - The rejected candidates failed on real errors: a missing `express` priority, a wrong state signature, a nested `record` key.
- **The matched comparison exposed a platform defect.** E and F scored 0.28 and 0.33 field accuracy (success 0.125), near the control's 0.23. The codecs were written for the payload `{"record": {...}}`. The LLM sender was never told that shape, so its sends failed to encode, and it retried up to 16 model calls per episode. Only one message was delivered in eight episodes, and these failures were not even counted. Fixed in #43: the sender is told the payload schema, and failed encodes are counted and explained. **These E and F numbers measure the defect, not the protocols.** The milestone-7 multi-seed run measures them again with the fix.

**Matched comparison**, 8 tasks per arm. The run stopped when the next task would have exceeded the 5400 s time budget, after 689k tokens.

| Arm              | Field accuracy | Success | Mean wire bytes  | p50 episode |
| ---------------- | -------------- | ------- | ---------------- | ----------- |
| control          | 0.23           | 0.00    | 0                | 10.8 s      |
| A (English)      | 1.00           | 1.00    | 177.8            | 11.2 s      |
| B (≤ 48 bytes)   | 0.42           | 0.25    | 58.2             | 29.5 s      |
| C msgpack        | 1.00           | 1.00    | 111.9            | 6.9 s       |
| C msgpack + zstd | 1.00           | 1.00    | 119.5            | 9.0 s       |
| D (shorthand)    | 1.00           | 1.00    | 64.8             | 11.7 s      |
| E (evolved)      | 0.28           | 0.125   | 3.6              | 93.1 s      |
| F (evolved)      | 0.33           | 0.125   | 3.5 (3.8 amort.) | 90.7 s      |

**Reading it.**

- Arm D (private notes, then shorthand) reached full accuracy at 64.8 bytes per message: 64% below English and 42% below msgpack. These are observations from 8 tasks and one seed.
- Arm B's 48-byte cap breaks the record.
- Zstd makes messages this short larger, not smaller.
- F's amortized bytes exceed its wire bytes: its preset state was charged once (ACE-60, criterion 2).
