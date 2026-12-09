# Assumptions

What the project takes as given, and when it was checked. Update an entry when it stops being true.

## Reading the brief

Recorded 2026-12-09, from `emergent-communication-research.md`.

- The brief's stack (Go, React/TypeScript, WebAssembly, Docker Compose) is a set of defaults, not research constraints, as it says. It was replaced by ACE-ADR-1 to ACE-ADR-5.
- "Frozen" means no weight updates of any kind: no fine-tuning, LoRA or RL. Prompting, tools and persistent memory are allowed.
- The primary study uses sender/receiver pairs. Multi-agent collaboration and competing populations come later (milestone 7).
- Arms are compared on identical tasks, models, budgets and seeds. A comparison that breaks this is not reported.
- Accuracy is a hard floor relative to the baseline: an arm that saves bytes but loses accuracy beyond the configured tolerance has not improved.
- Wire bytes count everything sent: framing, version headers, dictionaries, state and negotiation, amortized over the messages that use them.
- The core success criterion is a platform that tests the hypothesis fairly. A null result (no protocol beats the baselines) is a valid outcome.

## Model gateway

Checked 2026-12-09.

- Models are reached only through the fastllm proxy's OpenAI-compatible gateway at `http://192.168.10.125/v1` (ACE-ADR-4). `fastllm.kw.watteel.lab` is the proxy's admin API, not the gateway.
- The experiment has its own fastllm principal, `ai-communication-experiment`. It is a service account with the `local-models` role, which grants only the local models, never a paid remote one. Its budget is 20,000,000 tokens per weekly window.
- Its key, named `ai-communication-experiment`, expires one year after 2026-12-09. It is stored in the macOS keychain, never in the repository. Load it into the environment with:

  ```sh
  export FASTLLM_API_KEY="$(security find-generic-password -s fastllm -a ai-communication-experiment -w)"
  ```

## Models served

`GET /v1/models` with the experiment's key, 2026-12-09:

| Gateway id        | Serves                         | Quantization | Context      | Status on 2026-12-09                                                           |
| ----------------- | ------------------------------ | ------------ | ------------ | ------------------------------------------------------------------------------ |
| `qwen3-6-35b-a3b` | `nvidia/Qwen3.6-35B-A3B-NVFP4` | NVFP4        | 262,144      | Answers. It is a reasoning model: 132 of 136 completion tokens were reasoning. |
| `qwen3.5-9b`      | not reported                   | not reported | not reported | Listed but refused with 503 `model_unavailable`: no target serving.            |
| `bge-m3`, `embed` | bge-m3 embeddings              | not reported | 8,192        | Not a chat model.                                                              |

## Model in use

Decided 2026-12-09: every agent uses `qwen3-6-35b-a3b` (Qwen3.6 35B A3B) for now. No other model is configured, including `qwen3.5-9b`, until this is revisited.

## Risks

- **One model means no cross-model results.** With every agent on `qwen3-6-35b-a3b`, sender and receiver share a model, so the experiments measure same-model communication only. Cross-model transfer and compatibility (M7) need a second model before they can run.
- **Reasoning tokens dominate output.** The 35B model spends most completion tokens on reasoning. Token metrics must record reasoning tokens separately from message tokens, or wire-traffic savings will be swamped by reasoning cost.
