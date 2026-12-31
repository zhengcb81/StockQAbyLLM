# StockQAbyLLM (Archived / Retired)

**Status**: Retired on `2026-12-31` during the full-ecosystem structural slimming.

All background and interactive InvestQuickScan LLM execution has been replaced by the direct high-concurrency engine in `invest-quick-scan`:

- Direct runner: `invest-quick-scan/scripts/iqs_scan/workbench/fast_runner.py`
- Canonical StockWiki writer: `StockWiki/stockwiki/quick_scan_fast_ingest_cli.py`

## Full Historical Snapshot

The complete pre-retirement repository (158,655 lines of code and tests) is preserved intact at git tag:

```bash
git checkout archive/pre-full-slim-2026-12-31
```
