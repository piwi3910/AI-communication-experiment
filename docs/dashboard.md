# Dashboard

The dashboard is at `https://ace.kw.watteel.lab/ui`, served by the same app as the [REST API](api.md). Sign in with the operator token (`ACE_ADMIN_TOKEN` in the Secret `ace-env`). It is kept in an HttpOnly, Secure, SameSite=Strict cookie for 12 hours. Agent and evaluator tokens cannot sign in.

| Page                                      | What it shows                                                                                                                                                                                                                      |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Experiments (`/ui`)                       | Every experiment with its run statuses, task family, and whether it used mock models (synthetic) or real ones                                                                                                                      |
| New experiment (`/ui/new`)                | A config editor that starts from any example, plus arm labels, tasks per run and split. **Create and start** registers the experiment and queues its runs, and the `ace-worker` pods start them                                    |
| Experiment (`/ui/experiments/{id}`)       | Live runs table over server-sent events (arm, seed, status, evolution generation, progress), with pause, resume and cancel. Results per arm with 95% intervals and paired differences against A. Pareto charts and score breakdown |
| Run (`/ui/runs/{id}`)                     | Controls, evolution generations with their decisions, episodes with their scores, and the event log                                                                                                                                |
| Protocol lineage (`/ui/populations/{id}`) | Lineage graph colored by status (active, retired, candidate, rejected, quarantined; a star marks evaluator promotions), plus every version with its rationale                                                                      |
| Protocol version (`/ui/protocols/{id}`)   | Unified diff against its parent, and the full source                                                                                                                                                                               |
| Episode (`/ui/episodes/{id}`)             | Message trace: raw messages with raw, wire and framing bytes, side by side with what the receiver decoded, then the sender's view and the receiver's action. The answer is never part of a trace                                   |

The charts:

- Three Pareto views plot field accuracy (with its 95% t interval) against a resource: mean amortized bytes, tokens per success, and median episode latency. A star marks the arms on the Pareto front.
- The score breakdown shows success rate (Wilson interval) and field accuracy per arm.

All text written by agents (rationales, codec sources, messages) is escaped. The scripts insert text only, never HTML. Agents never use the dashboard. Their only view is `/api/agent/...`, which queries through the `ace_agent` database role. That role cannot read answers, scores or evaluations, and a test checks that the view issues no such query.

## Approvals

When an experiment's config sets `promotion.manual_approval: true`, the evaluator holds every candidate it would promote as a `pending` evaluation. **Approvals** (`/ui/approvals`) lists them with the evaluator's evidence: accuracy, weighted improvement and reasons. Approve or Decline records the operator's decision (`operator_decisions`) with an optional note. The evaluator then acts on it in its own transaction: Approve activates the version with rollback safety, and Decline rejects it. The operator never activates a protocol directly, and a decision cannot be made twice.
