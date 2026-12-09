# Limitations

What this platform cannot yet show, and where an agent could still pass information outside the protocol under study. Each entry says how it is handled or what would close it. Update it whenever a limitation is found or removed.

## Residual side channels

- **Message length and timing.** A receiver sees what a message says, but its length is the message itself, and the episode's duration is recorded. Neither is passed to the receiver today. If a later arm exposes timing, it is a channel and must be counted or removed.
- **Shared model.** With one model for sender and receiver (see below), both share the same priors. Success can come from a shared prior rather than a shared protocol. The no-communication control arm (ACE-36) measures how far shared priors alone get.
- **Agent memory.** Memory is scoped to one agent in one experiment, so it cannot pass information between agents. It does persist across that agent's episodes, by design for arm D.
- **Candidate identifiers.** Candidates carry random ids drawn from the task seed, so ids reveal nothing about the target. Order is shuffled.

## Open limitations

- **Same-model communication only.** Every agent uses `qwen3-6-35b-a3b`. Cross-model transfer and compatibility (milestone 7) cannot run until a second model is available.
- **Codec timeouts are not deterministic.** Codec CPU is bounded by wasm fuel, which is deterministic (ACE-ADR-6): a codec that runs out of fuel does so on every run, with the same fuel used. A codec blocked outside the interpreter burns no fuel, so a wall-clock backstop (10 s by default) kills its worker. Whether that backstop fires can vary from run to run. Every `E_TIMEOUT` is recorded, and results that depend on one are flagged as not reproducible.
- **The codec sandbox rests on wasmtime, not a kernel boundary.** Agent codecs run in CPython for WASI under wasmtime inside the app's worker processes (ACE-ADR-6). The guest gets no network, host filesystem, environment or subprocesses, but a wasmtime escape would reach the worker process. Static validation and an import guard sit in front as defense in depth. Codecs are limited to pure standard-library Python with no compression modules.
- **The milestone-1 task is minimal.** The referential task in `ace.episode` has four candidates and three attributes. The task generators of milestone 2 replace it; nothing measured on it is a result.
- **Evaluator isolation is structural, not yet enforced by credentials.** Hidden answers live in their own table (`task_answers`) and never enter an agent's context, but agents and the evaluator do not yet run under different database roles. ACE-35 adds that.
- **Arm B token budgets are estimates.** A token budget counts about four characters per token, not the model's tokenizer. Byte budgets are exact.
- **The milestone-2 control arm with the mock model guesses uniformly.** That checks the chance rate. A real model's control accuracy also measures shared priors, which is the point of the arm.
- **Mock results are synthetic.** Anything produced with the mock model shows that the pipeline works, never how a model communicates. Reports built from mock runs must be labelled synthetic.
- **Local integration testing through `kubectl port-forward` is fragile.** The tunnel drops when a connection is reset. Integration tests therefore run in CI against a PostgreSQL service; locally they run one connection pool per session.
- **Agent tools have known residual channels.** See [the MCP tool spec](mcp-tools.md#residual-channels). Message sequence numbers are per episode, so they reveal how many messages other pairs exchanged. The agent database role can read every population's messages, proposals and negotiations; the tools scope each query, but there is no row-level security yet. The tools do not run stateful codecs yet (`E_UNSUPPORTED`).
