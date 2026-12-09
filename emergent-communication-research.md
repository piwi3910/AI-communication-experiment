# AI coder prompt: Emergent Agent Communication Laboratory

## Mission

Build a reproducible research platform that investigates whether frozen, off-the-shelf LLM agents can autonomously evolve a shared communication mechanism through programmable tools, without modifying model weights. Do not merely build a chatbot or a fixed compression library. The evolving protocol is the experimental subject.

Act as the lead architect and implementation engineer. Inspect the existing repository before making changes. Implement in incremental, tested milestones; maintain a research log, architecture decisions, and a runnable demonstration. Do not claim experimental results before measuring them.

## Research questions

- Can agents independently invent, negotiate, and improve communication conventions and executable codecs?
- Can these mechanisms outperform English, conventional serialization, and standard compression at equal task accuracy?
- Does improvement persist on unseen tasks, new agents, and different model families?
- Does the protocol develop reusable compositional semantics, or merely memorize dictionaries and task-specific shortcuts?
- Does reduced wire traffic actually reduce total inference tokens, latency, or cost?
- Where does improvement plateau, and can protocol evolution overcome that plateau without retraining?

## Architecture

Prefer Go for the backend and orchestration, React/TypeScript for the dashboard, PostgreSQL for experiment metadata, and object storage or local content-addressed storage for immutable artifacts. Integrate the existing go-ai-sdk if available; inspect its actual interfaces rather than inventing them. Support OpenAI-compatible endpoints, including local Qwen deployments, with interchangeable model adapters. Provide Docker Compose for local deployment; Kubernetes packaging is a later milestone. These are proposed implementation defaults, not research constraints.

Components:

1. Experiment controller: deterministic task generation, run scheduling, budgets, seeds, agent lifecycle, retries, and cancellation.
2. Agent runtime: isolated contexts, model adapters, structured tool calls, role prompts, and scoped persistent memory.
3. MCP communication service: exposes message transmission, protocol discovery, negotiation, and evolution tools.
4. Protocol registry: immutable versions, parent hashes, source, schemas, dictionaries, compatibility declarations, test results, and activation history.
5. Codec sandbox: executes untrusted agent-generated encoding/decoding code under strict resource limits.
6. Independent evaluator: holds hidden tasks and answers, measures outcomes, and controls promotion. Agents cannot modify it.
7. Dashboard and CLI: configure, execute, inspect, compare, replay, and export experiments.

## Agent tools

Implement MCP tools with typed JSON schemas and explicit errors:

- `send_message(recipient, protocol_version, semantic_payload)` encodes and delivers a message; the receiver sees only its permitted decoded representation or raw symbols, according to experimental mode.
- `receive_messages(cursor)` returns messages and protocol metadata scoped to the receiving agent.
- `encode(protocol_version, payload)` and `decode(protocol_version, bytes)` execute the corresponding sandboxed functions.
- `inspect_protocol(version)` returns permitted source, schema, and dictionary information.
- `propose_protocol(parent_version, source, schema, rationale)` registers an immutable candidate, never directly activates it.
- `test_protocol(candidate, public_cases)` returns public test results and resource measurements.
- `negotiate_protocol(candidate, peer, decision)` records peer acceptance or rejection; negotiation traffic is measured.
- `request_promotion(candidate)` schedules independent evaluation.
- `get_experiment_feedback()` returns only approved aggregate feedback, not hidden answers.

Agents may propose new dictionaries, grammars, symbol systems, binary encodings, compositional representations, or stateful protocols. They may not change evaluator code, scoring, sandbox permissions, or experiment budgets. Do not force a specific invented language. Support unilateral proposals and joint negotiation.

## Protocol execution and security

Use a small deterministic codec ABI, preferably WebAssembly in an isolated runtime with no ambient capabilities. Start with a reference codec and an agent-editable constrained DSL or source-to-WASM pipeline. If compilation is necessary, isolate compilation too. No network, filesystem, secrets, subprocesses, arbitrary host calls, or shared cross-agent state. Enforce fuel/time, memory, output size, and compilation limits. Reject malformed inputs and decompression bombs. Treat agent output as untrusted. Log failures and quarantine unsafe candidates.

Define explicit codec input/output types, version identifiers, maximum message size, canonical serialization, and error semantics. Test round-trip correctness for lossless modes. Semantic lossy modes are separate experiments scored by task success. Stateful codecs must have explicit bounded state, synchronization, reset, and replay semantics; count all dictionary/state transfers. Activate compatible versions atomically with rollback to a known-good version. No hidden communication through filenames, timing, logs, shared storage, or evaluator feedback; document residual channels.

## Experimental design

Use sender/receiver tasks with asymmetric information: only the sender receives the private observation, only the receiver performs the target action, and success is scored independently. Add multi-agent collaboration later. Prevent receivers from solving tasks using leaked answers or predictable identifiers.

Task families: referential games (objects with attributes), spatial navigation, compositional instructions, structured record reconstruction, multi-step planning, and distributed problem solving. Generate held-out combinations and unseen task distributions. Include no-communication controls to quantify guessing and shared priors.

Run matched experimental arms with identical tasks, models, budgets and seeds:

- A: unrestricted English.
- B: concise English under a communication budget.
- C: fixed JSON/MessagePack or CBOR; standard compression such as zstd where applicable.
- D: agent-created textual shorthand with persistent memory, no executable evolution.
- E: evolving stateless executable codecs.
- F: evolving stateful codecs and shared dictionaries.
- G: competing populations, with optional controlled protocol migration.

Keep model weights frozen throughout the primary study. Treat learned neural communication interfaces and reinforcement-learning fine-tuning as optional future studies, not prerequisites.

## Evolution loop

For each generation: sample training tasks; run agents using the active protocol; expose permitted aggregate feedback; let agents propose mutations; validate and sandbox candidates; run public tests; negotiate compatibility; evaluate candidates on private validation tasks; promote only those meeting predefined quality and resource constraints; archive all results. Keep a final untouched test set separate from repeated promotion decisions. Use bounded generations and explicit stop conditions. Preserve lineage and allow branching, competing populations, rollback and replay. Track failed proposals as well as successes.

Use a configurable multi-objective score, with task accuracy as a hard minimum relative to baseline (for example within one percentage point, subject to confidence intervals and task-specific thresholds). Optimize wire bytes, total inference tokens, latency and compute/cost separately; present Pareto frontiers rather than hiding tradeoffs behind a single score. Include protocol development and negotiation costs in amortized results. Do not reward opacity or secrecy.

## Measurement and analysis

Record per message and per episode: raw payload bytes, actual transmitted bytes including framing/version headers, dictionary/setup/negotiation bytes, model input/output tokens, tool-call tokens, codec CPU time and memory, end-to-end latency, inference cost where known, task success, errors and retries. Record model identifier, quantization, decoding parameters, seeds, hardware, protocol hash and task generator version. Distinguish provider-reported tokens from estimates; unavailable metrics must be marked missing.

Report wire bytes per successful task, total tokens per successful task, amortized cost at different message volumes, accuracy, throughput, and latency percentiles. Use repeated seeds, paired comparisons, confidence intervals and held-out evaluations. Measure cross-agent transfer, onboarding overhead, cross-model compatibility, generalization to novel concepts, and robustness to corrupted messages or version mismatch.

Add an observer agent that attempts to infer semantics from permitted transcripts. Compare observer performance against English and conventional compression controls. Test compositionality with unseen attribute combinations and controlled symbol substitutions. Human unreadability alone is not evidence of intelligence, novelty, encryption or efficiency.

## Dashboard

Provide experiment creation with model endpoints, roles, task family, seeds, budgets, baseline arms and promotion criteria. Show live runs, generation history, protocol lineage graph, candidate diffs, message traces (raw and decoded), score breakdowns, Pareto charts, resource use, and reproducibility metadata. Allow pausing/canceling runs and manual approval of protocol promotion if configured. Export CSV/JSONL metrics and a Markdown research report. Protect private evaluation data from agent access.

## Persistence and API

Define entities: Experiment, Run, Population, Agent, Task, Episode, Message, ProtocolVersion, Proposal, Negotiation, Evaluation, Metric, Artifact. Use immutable artifact hashes, migrations, transactional promotion and idempotent job processing. Provide REST APIs for experiments, runs, protocols, traces, comparisons and exports; use SSE or WebSocket for progress. Separate agent-facing credentials from administrator and evaluator credentials. Keep local model API keys out of prompts and logs.

## Implementation milestones and acceptance criteria

1. Scaffold: repository conventions, configuration, migrations, model adapter, mock deterministic model, CLI, Compose, CI. Acceptance: fresh checkout starts and runs a mock episode.
2. Baselines: asymmetric task generator, English and fixed codecs, evaluator and metrics. Acceptance: no-communication control works, seeded task replay reproduces inputs, byte accounting verified against fixtures.
3. MCP and sandbox: tools, registry, reference codec, resource limits. Acceptance: round-trip tests, malformed payload tests, blocked network/filesystem access, bounded infinite loops and oversized output, immutable versions.
4. Evolution: proposals, negotiation, candidate evaluation, promotion, rollback, lineage. Acceptance: scripted agents demonstrate a valid improvement and a rejected regression; no candidate can access hidden answers or activate itself.
5. Real LLM experiments: configure two local or remote agents, run matched arms, track all costs. Acceptance: complete at least one bounded real-model experiment if endpoints are available; otherwise document the blocker and supply exact run instructions. Do not fabricate results.
6. Dashboard and research exports: live progress, comparisons, traces and reports. Acceptance: an operator can configure a run, inspect results, replay an episode and export its metadata and metrics.
7. Population experiments: competing protocols, transfer tests, held-out generalization, observer analysis. Acceptance: reproducible multi-seed comparison with explicit uncertainty and documented limitations.

## Engineering requirements

Use unit, integration, property-based and fuzz tests for codecs and protocol parsing. Add race/concurrency tests, evaluator isolation tests, cancellation and recovery tests. Enforce per-run token, time, storage and compute budgets. Make all external services optional for mock tests. Provide structured logs, health endpoints, and basic operational metrics. Do not silently substitute simulated measurements for real results.

## Deliverables

Working source code, README with quickstart and local Qwen configuration, architecture diagram, MCP tool specification, protocol ABI, database migrations, test suite, example experiment configs, dashboard, CLI, threat model, research methodology, and example report clearly labeled as synthetic if generated from mocks. Include a decision log and outstanding limitations.

Start by inspecting the repository, documenting assumptions, and producing an implementation plan. Then implement milestone 1 and proceed through the milestones with tests. Prioritize a scientifically valid minimal end-to-end experiment over feature breadth. The core success criterion is a platform capable of testing the hypothesis fairly, not a guarantee that a superior emergent language will be discovered.
