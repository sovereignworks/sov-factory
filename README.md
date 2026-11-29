# sov-factory

Lightweight, 100% Linux, zero-dependency Python 3.11+ toolkit for **durable multi-model AI workflows**.

Built around three boring, composable primitives:
1. **Durable SQLite WAL Workflows (`sov_factory.durable_flow`)** — DBOS-style checkpointed steps outside LLM memory with monotonic fencing generations, immutable run identities, content-bound human approvals, and escalation cooldowns.
2. **Multi-Vendor Broker Routing (`sov_factory.broker` + `sov_factory.council`)** — capacity-aware lane selection (big models plan/review; high-headroom lanes do grunt work), enforced different-family Author vs Reviewer separation, and Karpathy-style 3-stage blind cross-critique councils.
3. **Composable Pipelines (`sov_factory.pr_worker` + `sov_factory.publishing_pipeline` + `sov_factory.scrub_gate`)** — isolated zero-secret test sandboxes, strict `VERDICT: APPROVE` / `BLOCKS: none` gating, an example multi-step publishing pipeline, and a fail-closed public leak scanner.

## Quickstart

```bash
python3 -m unittest discover -s tests -v
python3 -m sov_factory.scrub_gate .
```

## Architecture

- `sov_factory/durable_flow.py`: Checkpointed SQLite WAL workflow runner (`WorkflowRunner`, `StepSpec`, `EscalationGuard`).
- `sov_factory/broker.py`: HTTP client and capacity-aware vendor-family router (`pick_best_lane`, `ensure_different_family`, `call`).
- `sov_factory/pr_worker.py`: Durable 3-step PR delivery workflow (`author` -> `sandbox_test` -> `different_family_review`) with scrubbed test env and path protection.
- `sov_factory/council.py`: 3-stage stateless blind cross-critique council (`run_council`, `format_markdown`).
- `sov_factory/publishing_pipeline.py`: Composable Publishing pipeline (`lint` -> `copyedit` -> `continuity_review` -> content-bound approval `package_manifest`).
- `sov_factory/scrub_gate.py`: Fail-closed leak scanner for tokens, PEM keys, private IPs, and custom deny lists (`--extra-deny-file`).

## License

MIT
