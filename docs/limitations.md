# Limitations

What this platform cannot yet show, and where an agent could still pass information outside the protocol under study. Each entry says how it is handled or what would close it. Update it whenever a limitation is found or removed.

## Residual side channels

- **Message length and timing.** A receiver sees what a message says, but its length is the message itself, and the episode's duration is recorded. Neither is passed to the receiver today. If a later arm exposes timing, it is a channel and must be counted or removed.
- **Shared model.** With one model for sender and receiver (see below), both share the same priors. Success can come from a shared prior rather than a shared protocol. The no-communication control arm (ACE-36) measures how far shared priors alone get.
- **Agent memory.** Memory is scoped to one agent in one experiment, so it cannot pass information between agents. It does persist across that agent's episodes, by design for arm D.
- **Candidate identifiers.** Candidates carry random ids drawn from the task seed, so ids reveal nothing about the target. Order is shuffled.

## Open limitations

- **Same-model communication only.** Every agent uses `qwen3-6-35b-a3b`. Cross-model transfer and compatibility (milestone 7) cannot run until a second model is available.
- **Codec limits are wall-clock, not deterministic** (ACE-ADR-3). A codec near its time limit may succeed on one run and time out on another. Codec timeouts are recorded and reported.
- **The milestone-1 task is minimal.** The referential task in `ace.episode` has four candidates and three attributes. The task generators of milestone 2 replace it; nothing measured on it is a result.
- **Evaluator isolation is structural, not yet enforced by credentials.** Hidden answers live in their own table (`task_answers`) and never enter an agent's context, but agents and the evaluator do not yet run under different database roles. ACE-35 adds that.
- **Arm B token budgets are estimates.** A token budget counts about four characters per token, not the model's tokenizer. Byte budgets are exact.
- **The milestone-2 control arm with the mock model guesses uniformly.** That checks the chance rate. A real model's control accuracy also measures shared priors, which is the point of the arm.
- **Mock results are synthetic.** Anything produced with the mock model shows that the pipeline works, never how a model communicates. Reports built from mock runs must be labelled synthetic.
- **Local integration testing through `kubectl port-forward` is fragile.** The tunnel drops when a connection is reset. Integration tests therefore run in CI against a PostgreSQL service; locally they run one connection pool per session.
