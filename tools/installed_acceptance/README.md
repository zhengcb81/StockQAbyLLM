# P3-01E installed acceptance driver

Builds the published wheel from an isolated source archive, installs it into a
fresh environment that cannot inherit system third-party packages, then runs
every command published in `pyproject.toml` from empty working directories
against real local ledgers. `--help` output is never treated as acceptance.

## What one run proves

1. **Isolated build** — `git archive HEAD` is extracted without VCS metadata
   and built by a throwaway build environment (pip build isolation on).
2. **Offline dependency resolution** — the wheel's declared runtime deps
   (and the selected optional extras) are downloaded once into a wheelhouse;
   the install step runs with `--no-index --find-links wheelhouse`, so every
   installed distribution provably comes from that wheelhouse. `pip check`
   must pass and every installed non-bootstrap distribution is matched back
   to a wheelhouse file.
3. **Same-version binding** — installed `StockQAbyLLM` version must equal the
   built wheel version (0.1.0); every installed file is re-hashed against the
   dist `RECORD`; an import probe from an empty directory must resolve into
   the install's `site-packages`.
4. **Launch coverage** — all 18 published commands run real behaviors from
   empty working directories: 4 core entries (local pipeline, LLM pipeline
   behind an in-process HTTP stub, full C06 cold run → warm reuse → seal),
   11 quick-scan utilities against the real installed ledger (including a
   real consumer binding + original ACK settlement), and 3 tooling commands
   (`docs-build` builds a real site, `docs-serve` serves HTTP 200 on
   loopback, `security-scan` counts installed distributions with the actual auditor and performs an offline scan of an empty package directory).
5. **F4 recovery** — a real startup failure publishes a native observation;
   `stockqa-feedback-owner` `runtime-history` proves the original run/attempt
   ids, phases, exit code and fee state; `triage` replays the original
   diagnostic; `get-action` replays the durable recorded result.
6. **Frozen original receipt** — the repo's pinned
   `tests/fixtures/c06_execution_ledger.sql` is materialized, migrated by the
   installed package, and the public execution-inspection CLI proves the
   original observation as `verified` in one native read-only snapshot.

The driver is stdlib-only and runs unchanged on Windows and Linux. It writes
one machine-readable receipt (`acceptance_receipt.json`) listing every case,
its recorded stdout/stderr tails, the wheel/wheelhouse hashes, the full
source SHA, and any discovered product or packaging defects.

## Rerun

```bash
python tools/installed_acceptance/driver.py \
    --repo-root <checkout> \
    --out-dir <empty-temp-dir> \
    [--source-sha <full-commit-sha>] \
    [--keep] \
    [--extras docs,security] \
    [--phase all]
```

- `--source-sha` pins the archived source to a specific full commit SHA
  instead of HEAD; the master controller passes the synthesized SHA here.
- The default extras, `docs,security`, install the documentation tools and the real pip-audit command used by the offline cases.
- A complete run preserves the receipt and removes its own scratch directory. Individual phases and `--keep` retain working files for replay.
- Phase-resumable: `--phase` can be repeated against the same `--out-dir`;
  state (wheel, wheelhouse, source SHA) is restored from the previous
  receipt. A single `--phase all` invocation produces the cleanest receipt.
- Network is required for the build toolchain and wheelhouse resolution only.
  All command runs are offline: a child audit hook denies any non-loopback
  socket and records every network attempt; the LLM HTTP boundary is replaced
  by an in-process synthetic stub with recorded sends.
- Exit code 0 means every case passed; the receipt then carries the complete
  evidence. Any failed case leaves its recorded outputs under
  `<out-dir>/runs/<case>/outputs/`.

## Case map (26 cases / 18 commands)

| Command | Cases |
| --- | --- |
| stockqa | basic_mode, startup_failure_f4 |
| stockqa-basic | local_pipeline |
| stockqa-with-llm | c06_cold, c06_warm_reuse, c06_seal |
| stockqa-llm | llm_pipeline |
| stockqa-execution-inspect | settled_projection, invalid_request_rejected |
| stockqa-continuation-bank | bank_bindings |
| stockqa-delivery-scope | inspect_scope |
| stockqa-delivery-control | bind_receiver, acknowledge_delivery |
| stockqa-model-policy | policy_read |
| stockqa-registered-permissions | unregistered_confirmation |
| stockqa-refresh-admission | input_locations, confirm_without_owner |
| stockqa-refresh-inspect | policy_route_inspection |
| stockqa-work-decision-inspect | owner_controls_projection, invalid_intent_rejected |
| stockqa-work-decision-apply | rejected_without_owner |
| stockqa-feedback-owner | runtime_history, triage_and_get_action |
| docs-build | real_site_build |
| docs-serve | real_http_serve |
| security-scan | installed_contract |

The pytest wrappers live at `tests/unit/test_installed_acceptance_driver.py`
(fast contracts, always on) and
`tests/integration/test_installed_acceptance.py` (full deployment tier run once on both platforms by `installed-wheel.yml`). Run this module directly with `python -m pytest -q tests/integration/test_installed_acceptance.py`. The fast CI tier continues to execute the driver contracts.
