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

## 2026-12-10: milestone 7, multi-seed comparison of every arm (ACE-72)

Experiment `7aa59fd5-62ed-4cdf-b313-c58c38111fcf` (config `examples/qwen-multiseed-m7.yaml`, hash `eff67b0e…`). Qwen3.6 (`qwen3-6-35b-a3b`, NVFP4, temperature 0) played both roles through the fastllm gateway. The record family ran 30 validation tasks under seeds 1, 2 and 3, for each of arms control, A, B, C (msgpack with and without zstd), D, E and F. That is 720 episodes, all scored by the evaluator. Every arm saw the same tasks, seeds, model and budgets. Arms E and F first evolved their protocol under each run: 4 generations of 6 training tasks, promotion only through the evaluator on the validation split. The runs went through the worker queue on kw. Four runs were interrupted by deploys and resumed without repeating recorded tasks (their `resumed` events say so).

| Arm                    | Success [95% Wilson] | Field accuracy [95% t] | Wire bytes / success | Tokens / success (provider) | Latency p50 |
| ---------------------- | -------------------- | ---------------------- | -------------------- | --------------------------- | ----------- |
| control                | 0.00 [0.00, 0.04]    | 0.231 [0.20, 0.26]     | n/a                  | n/a                         | 13.1 s      |
| A (English)            | 1.00 [0.96, 1.00]    | 1.000                  | 184.8                | 3027                        | 22.0 s      |
| B (≤ 48 bytes)         | 0.37 [0.27, 0.47]    | 0.561 [0.49, 0.64]     | 163.4                | 15959                       | 48.1 s      |
| C msgpack              | 1.00 [0.96, 1.00]    | 1.000                  | 111.6                | 2473                        | 29.9 s      |
| C msgpack + zstd       | 1.00 [0.96, 1.00]    | 1.000                  | 118.4                | 2453                        | 10.8 s      |
| D (shorthand)          | 0.86 [0.77, 0.91]    | 0.963 [0.93, 0.99]     | 73.1                 | 4694                        | 18.4 s      |
| E (evolved, stateless) | 1.00 [0.96, 1.00]    | 1.000                  | 34.1                 | 2252                        | 9.1 s       |
| F (evolved, stateful)  | 1.00 [0.96, 1.00]    | 1.000                  | 27.3                 | 2299                        | 9.4 s       |

**Paired against A** (same task and seed; 90 pairs per arm). Intervals are 95%, first over pairs, then over the three per-seed means:

- E: −150.7 bytes per message [−156.0, −145.5] / [−167.5, −134.0], −775 tokens per episode [−867, −682], with no accuracy difference.
- F: −157.5 bytes [−162.8, −152.2] / [−177.8, −137.2], −727 tokens [−825, −630], with no accuracy difference.
- C msgpack: −73.3 bytes [−78.5, −68.0], with no accuracy difference.
- D: −122.3 bytes [−128.2, −116.4], but accuracy −0.037 [−0.069, −0.006], and over seeds [−0.147, 0.072], so the loss is not established across seeds. It also costs +989 tokens.
- B: accuracy −0.439 [−0.515, −0.363] and +2825 tokens. The budget makes the sender retry.

**The one-time cost of evolving** (now in the report, #52). Evolution spent the following per run (evolving agents plus evaluator trials):

| Arm | Mean tokens | Per seed         | Trial bytes | Wall clock | Break-even vs A    |
| --- | ----------- | ---------------- | ----------- | ---------- | ------------------ |
| E   | 87.6k       | 66k, 88k, 109k   | 6.3 kB      | 379 s      | about 113 episodes |
| F   | 139.7k      | 185k, 113k, 121k | 7.6 kB      | 489 s      | about 192 episodes |

This 30-task run does not repay its evolution in tokens. It does repay it in bytes within a few dozen messages.

**Reading it.**

- **With the payload schema defect fixed (#43), both evolved arms communicate perfectly.** They use 82% (E) and 85% (F) fewer bytes than English, and 69% and 76% fewer than msgpack, the strongest fixed baseline.
- The evolved codecs are hand-rolled binary record layouts (see the M5 entry). F's stateful variant gains another 7 bytes per message, and it charged its preset state on each seed's first message.
- They are also faster and cheaper per episode than English, because the sender emits a JSON payload instead of prose and the codec does the rest.
- Arm D gets about halfway to E's byte count with private notes alone. It is slightly less reliable and costs more tokens.
- **Scope.** This is one model family, one task family (records) and three seeds. The evolved protocols were selected on the same validation split they are compared on here. The sealed test split, held-out combinations, corruption and version-mismatch probes, the observer and the transfer variants are queued on this experiment, and their results get their own entry.

## 2026-12-10: a residual fuel nondeterminism in CI

`tests/sandbox/test_fuel_use_is_deterministic` failed once on CI: three identical encodes reported two distinct fuel counts. It passed on rerun. Locally, 40 identical encodes across 2 sandbox workers all used exactly 991,814,117 fuel. The hash seed is fixed (see the earlier entry), and the guest reads no clock or random source that we know of. The cause is unknown. Until it is found, `fuel_used` is reproducible in almost every run but not guaranteed, and it is listed under limitations. Promotion decisions do not depend on fuel.

## 2026-12-10: milestone 7, final test, robustness, observer and transfer (experiment 7aa59fd5)

These are variants of the multi-seed base runs above: 99 runs, 10 tasks per run, seeds 1–3, Qwen3.6.

- The **final test** froze every base run and played 10 sealed test tasks per seed once.
- The **probes** replayed the first 10 validation tasks with 5% of transmitted bytes corrupted, or with the receiver on another protocol version.
- The **observer** learned from 5 of a run's messages, with what each sender described, and decoded the next 5.
- **Transfer** handed each run's protocol to fresh agents on the same model, `qwen>qwen`.

Some variants failed during a database incident on kw, caused by our own connection leak (#55). They were retried (#57) and resumed. Episodes left unscored by the interruption were scored afterwards by the evaluator's code (#60). Every episode is scored.

**Generalization (sealed test split, field accuracy).** The record family has no held-out combinations, so all of this is in-distribution.

| Arm               | Validation         | Test                                       |
| ----------------- | ------------------ | ------------------------------------------ |
| A, C (both), E, F | 1.000              | 1.000 (F: 29 of 30 test episodes recorded) |
| D                 | 0.963 [0.93, 0.99] | 0.800 [0.66, 0.94]                         |
| B                 | 0.561              | 0.396 [0.28, 0.51]                         |
| control           | 0.231              | 0.167                                      |

The evolved codecs lose nothing on unseen tasks. D's shorthand degrades (success 0.86 → 0.67).

**Robustness.** Difference is probed minus clean field accuracy; undecodable is the share of messages the receiver could not decode at all.

| Arm       | 5% corruption           | Undecodable | Version mismatch | Undecodable |
| --------- | ----------------------- | ----------- | ---------------- | ----------- |
| A         | −0.133 [−0.204, −0.063] | 0.00        | n/a              | n/a         |
| C msgpack | −0.871                  | 1.00        | −0.867           | 1.00        |
| C + zstd  | −0.921                  | 1.00        | −0.842           | 1.00        |
| D         | −0.379                  | 0.00        | n/a              | n/a         |
| E         | −0.558 [−0.716, −0.401] | 0.53        | −0.338           | 0.33        |
| F         | −0.375 [−0.518, −0.232] | 0.30        | −0.371           | 0.33        |

- English degrades gracefully.
- The fixed formats fail completely: their frame rejects any corrupted message, and msgpack and CBOR cannot read each other.
- The evolved binary codecs sit in between. A corrupted byte often still decodes, to a wrong field.
- Under version mismatch, E and F fail only where the older version is a different layout (one seed of three in each). Elsewhere the parent decodes the same frames.
- The seed-level intervals for E and F are wide (three seeds).

**Observer (can an outsider read it?).** Field accuracy of a third agent given 5 example messages with their meanings:

| Arm       | Observer            | Arm's own receiver |
| --------- | ------------------- | ------------------ |
| A         | 1.000               | 1.000              |
| D         | 0.983               | 0.842              |
| C msgpack | 0.821 [0.62, 1.03]  | 1.000              |
| E         | 0.325 [0.06, 0.59]  | 1.000              |
| B         | 0.337               | 0.519              |
| C + zstd  | 0.259               | 1.000              |
| F         | 0.133 [−0.06, 0.33] | 1.000              |

The evolved codecs are much harder for an outsider to read than English or plain msgpack. The stateful F is the most opaque, about as opaque as compressed msgpack. D's shorthand stays readable English.

**Transfer to new agents (`qwen>qwen`).** Everything except D transfers with no loss of accuracy.

| Arm | Onboarding bytes per seed    | Onboarding tokens per seed (10 episodes)                                 |
| --- | ---------------------------- | ------------------------------------------------------------------------ |
| E   | 3,310 (the protocol package) | 1,852 (+185 per episode [56, 315])                                       |
| F   | 3,608                        | 617                                                                      |
| D   | 0                            | 13,826 (+1,383 per episode [54, 2,711]); accuracy −0.058 [−0.186, 0.069] |

D's fresh agents had to rebuild the shorthand. Only one model was available, so this measures transfer to new agents, not across model families.

## 2026-12-10: arm G, competing populations with migration (experiment 5c6db309)

Config `examples/qwen-arm-g-m7.yaml`: arms A, C (both), E and G; 20 validation tasks; seeds 1–3; Qwen3.6. Each G run evolved two populations in isolation (4 generations each). The evaluator's record picked a winner. The winner's protocol was then proposed to the other population, and that population's evaluator decided.

- **Winners and migrations.** Every seed migrated, and every migration was promoted:
  - seed 1: 2,659 bytes;
  - seed 2: 3,779 bytes, after population 1 had promoted nothing;
  - seed 3: 3,243 bytes. This one was evaluated in a repair after the incident (#61, #62).
- **Results** (field accuracy 1.000 for A, C, E and G):

  | Arm       | Wire bytes / message | Amortized bytes |
  | --------- | -------------------- | --------------- |
  | A         | 185.6                | 185.6           |
  | C msgpack | 111.6                | 111.6           |
  | E         | 32.5                 | 32.5            |
  | G         | 25.0                 | 249.4           |

  G's winning codecs are the tightest of any arm. But the migration bytes are charged as setup and spread over only 20 episodes per seed, so G's amortized bytes are the worst. The paired amortized difference against A is +63.8 [−159.1, 286.7], not established either way.

- **The one-time cost of evolving.** Evolution tokens per run were 133k for E (260k, 64k, 75k) and 254k for G (two populations). Break-even against A is about 240 episodes for E and 408 for G.
- **Reading it.** On a single model, competition finds slightly better codecs (25 versus 32 bytes). Paying for two evolutions and a migration costs more than that gains, over runs of this length.

## 2026-12-10: milestone 7 on the referential family (experiment 22fd7222)

Config `examples/qwen-referential-m7.yaml`: arms control, A, C (both), D, E and F; 40 training, 20 validation and 40 test tasks; seeds 1–3; Qwen3.6. Every base and variant run succeeded (90 runs, 1,707 scored episodes). The variants were:

- the sealed final test, 20 tasks per run;
- a version mismatch and 5% corruption, as probes;
- an observer with 5 examples.

The record family has no held-out combinations, so this experiment is where generalization gets tested. Every test task in this config is a held-out combination, so the "in-distribution" test column is empty.

- **Results on validation.** Field accuracy is 1.000 for A, C, E and F, 0.950 for D, and 0.200 for the control (chance).

  | Arm              | Wire bytes / success | Tokens / success | Amortized bytes vs A (pairs; seeds)  |
  | ---------------- | -------------------- | ---------------- | ------------------------------------ |
  | A                | 78.3                 | 1,394            |                                      |
  | C msgpack        | 56.5                 | 1,677            | −21.8 [−23.8, −19.8]; [−22.8, −20.7] |
  | C msgpack + zstd | 65.3                 | 1,682            | −13.0 [−15.0, −11.0]; [−14.8, −11.2] |
  | D                | 39.9                 | 4,610            | −40.4 [−44.3, −36.6]; [−48.3, −32.6] |
  | E                | 37.4                 | 1,612            | −40.9 [−48.0, −33.8]; [−119.7, 37.9] |
  | F                | 61.5                 | 1,610            | −16.8 [−21.7, −11.9]; [−69.1, 35.5]  |

  On referential messages zstd adds more framing than it saves. E's saving is clear over pairs, but its seed interval crosses zero, so the seeds disagree on how much it saves.

- **Tokens.** Every structured arm costs more tokens per episode than English: C costs +283, E +218, F +216 and D +2,985. So E's 113k and F's 104k evolution tokens per seed never break even in tokens. Only bytes improve.
- **Generalization.** On held-out combinations the final test scores 1.000 for A, C, D, E and F, and 0.217 for the control. No arm lost accuracy between validation and the sealed test.
- **Robustness.** The probe columns are probed minus clean field accuracy, over pairs. "Undecodable" is the share of messages the receiver could not decode at all.

  | Arm              | Version mismatch | 5% corruption | Undecodable under corruption |
  | ---------------- | ---------------- | ------------- | ---------------------------- |
  | A                |                  | 0.000         | 0%                           |
  | D                |                  | −0.067        | 0%                           |
  | E                | −0.583           | −0.633        | 68%                          |
  | F                | −0.333           | −0.783        | 88%                          |
  | C msgpack        | −0.867           | −0.783        | 92%                          |
  | C msgpack + zstd | −0.900           | −0.850        | 98%                          |

  Text survives corruption and binary encodings do not, as on records.

- **Observer.** An outsider decoded E's messages at 0.756 (receiver 1.000, difference −0.244 [−0.375, −0.114]), F's at 0.933 and D's at 0.857. A and C were fully readable. Short referential messages are far easier to read than records: on records the observer scored 0.325 on E and 0.133 on F.
- **Reading it.** When messages are already short, an evolved protocol still saves bytes. E reaches D's size without D's accuracy loss or its token cost. But it gives up readability and robustness, and it never repays its evolution cost in tokens. The structure that made E and F worthwhile on records is mostly absent here.
