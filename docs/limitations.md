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
- **Evaluator isolation rests on database roles.** Hidden answers live in `task_answers`, readable only by the evaluator role (`ace_evaluator`). Agent tools and agent API views run as `ace_agent`, which is refused answers, scores and evaluations. The owner role (`ace`), which the controller uses, can read everything: a bug in controller code could leak an answer into a prompt. Tests check that prompts and traces never contain answers, but there is no role-level barrier inside the controller.
- **Arm B token budgets are estimates.** A token budget counts about four characters per token, not the model's tokenizer. Byte budgets are exact.
- **The milestone-2 control arm with the mock model guesses uniformly.** That checks the chance rate. A real model's control accuracy also measures shared priors, which is the point of the arm.
- **Mock results are synthetic.** Anything produced with the mock model shows that the pipeline works, never how a model communicates. Reports built from mock runs must be labelled synthetic.
- **Local integration testing through `kubectl port-forward` is fragile.** The tunnel drops when a connection is reset. Integration tests therefore run in CI against a PostgreSQL service; locally they run one connection pool per session.
- **Agent tools have known residual channels.** See [the MCP tool spec](mcp-tools.md#residual-channels). Message sequence numbers are per episode, so they reveal how many messages other pairs exchanged. The agent database role can read every population's messages, proposals and negotiations; the tools scope each query, but there is no row-level security yet. The tools do not run stateful codecs yet (`E_UNSUPPORTED`).
- **The matched comparison reuses the validation split that promoted E and F.** `ace evolve --matched` promotes E and F codecs on validation tasks, then compares all arms on validation tasks. The evolved arms are therefore measured on tasks that informed their selection, an optimistic bias. The final test split stays sealed for the evaluator (milestone 7). Until then, E and F accuracy is a selection-biased estimate. Their wire bytes are less affected, because evaluation trials and matched episodes measure the same codec.
- **Codec evaluation trials do not use the LLM receiver.** During evolution, the evaluator measures a candidate by running its codec on the task payload with a deterministic receiver (`CodecTrials`): it tests the protocol, not the agents. The matched comparison then runs real LLM senders and receivers with the evolved protocol.
- **The peer learns of new candidates from the platform.** In `ace evolve` the loop passes the proposer's new version hashes to the peer as a notification. This is the only information that reaches the peer outside the tools.
- **Artifacts of runs before 2026-12-10 are not in the durable store.** Since migration `d2f6b8c0e4a7`, artifacts (traces, codec sources) go to PostgreSQL (`artifact_blobs`), so the app can read what Jobs and workers wrote. Earlier kw Jobs (milestone 5's runs) wrote artifacts to scratch volumes that are gone. Their rows keep every hash, and the evolved sources survive in the Jobs' JSON output and the research log, but the dashboard cannot show their traces or diffs.
- **A run can overshoot its token budget by one model call.** An agent checks its token cap after each completion, so the last call of a run may cross the limit by up to its own size.

## Study limitations (statistics and design)

These apply to every comparison the platform reports (`ace report`, the dashboard, `/api/experiments/{id}/comparison`).

- **Few seeds and few tasks.** A comparison covers the configured seeds (one to three so far) and, per seed, the tasks of one split (10 to 30). Intervals are wide, and a difference whose interval excludes zero on 30 pairs is still a small-sample result. The seed-level interval (a t interval over per-seed means) needs at least two seeds; with two it is very wide by construction.
- **Paired tests assume independent pairs.** The pair-level interval and p-values treat each (task, seed) pair as independent. Episodes within one seed share a model state, agent memory (arm D) and a stateful codec session (arm F), so they are correlated. The seed-level interval respects that clustering and is the one to trust. With few seeds it is often unavailable or uninformative.
- **No correction for multiple comparisons.** Each arm is compared with arm A on four metrics, and p-values are reported uncorrected. Read them as descriptive. Pre-register a primary comparison (for example arm F against C on amortized bytes per success at equal accuracy) before drawing conclusions.
- **Field accuracy and success differ.** Success means the whole answer is right, and field accuracy is the mean per field. On the record family an arm can keep high field accuracy while rarely succeeding (arm B's byte cap). Both are reported, with their own intervals.
- **Model serving is not deterministic.** Temperature is 0 and seeds are passed, but the gateway batches requests on shared hardware, so the same prompt can produce different completions. Repeating a seed is not an exact replay. Replays from stored traces (`/api/episodes/{id}/replay`) are exact, because they feed the recorded replies.
- **Latency is measured under contention.** Workers run several runs in parallel against one gateway, and other users share it too. Latency percentiles therefore include queueing, and differ between runs that overlapped and runs that did not. Compare latency within one experiment, never across experiments.
- **Budgets are per run.** A launched run (one arm and one seed) gets the configured budget. A run that hits its budget stops early and plays fewer tasks. Its comparison is then marked incomplete if a seed is missing; if only some tasks are missing, its pairs are fewer.
- **The final test split is not yet used for reported comparisons.** Matched comparisons run on the validation split, the one that promoted E and F (see above). Held-out generalization (ACE-71) and the sealed test split are reported separately when used.
- **One model family.** Every result is for `qwen3-6-35b-a3b`. Nothing here says how other models communicate, or whether an evolved protocol transfers to them.
- **A resumed run loses in-memory state.** When a worker dies, its run resumes on another worker without repeating recorded tasks. Some state did not survive the worker:
  - arm D's private notes (they start empty again);
  - arm F's stateful codec session (the dictionary is set up again and charged again);
  - an evolution interrupted mid-generation (its promoted protocol is kept, and the remaining generations are not run).

  The run's `resumed` event records what was kept.

- **Probes are synthetic channel faults.** Corruption flips uniformly random bytes and a version mismatch swaps one decoder. Real channels fail in other ways (bursts, truncation, reordering), so these probes measure sensitivity, not field reliability.
- **Arm G is a small competition.** Populations evolve one after another inside one run, all with the same model (qwen3.6, the only one available), so the run budget covers every population and they differ only by memory scope and stochastic sampling. The winner is chosen by the evaluator's record of each population's promoted version: validation accuracy, then mean wire bytes. A population that promoted nothing cannot win. Migration copies only the winner's protocol, never its agents' memory. Its bytes (source plus dictionary, per target population) are charged to arm G as setup.
