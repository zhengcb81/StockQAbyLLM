# StockQAbyLLM Active Plan

## Route 1 Safe Simplification (2026-12-23)

1. **Wave 3 — Archive, Bloat & Retired Dead Code Cleanup** (in progress)
   - Tag baseline `archive/pre-simplification-2026-12-23`.
   - Migrate 3 pure-stdlib test helpers (`compliance_redaction`, `compliance_rollover`, `fixtures`) from `tools/anti_trick_gate_spec/` to `tests/support/`.
   - Remove `tools/`, `pilot_runs/`, `experiments/`, `.planning/`, historical `docs/{implementation,plans,handoff}`, root HTML/JS/report junk, dead one-off scripts, and retired `shared_company`/`company_agent_lab`/`llm_research_client` modules.
   - Establish clean 3-file PWF (`AGENTS.md`, `STATUS.md`, `docs/ACTIVE_PLAN.md`).
2. **Wave 4 — Break Storage/Utils Import Cycle & Simplify Over-Gates** (next)
   - Break the 23-file circular dependency across `src/storage/*` and `src/utils/quick_scan_*` to 0 Tarjan import cycles while keeping `work.sqlite` schema and all 6 IQS CLIs 100% compatible.
   - Verify offline pytest suite + `invest-quick-scan` + `investment-dashboard` cross-repo verification.
