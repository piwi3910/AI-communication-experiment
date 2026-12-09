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
