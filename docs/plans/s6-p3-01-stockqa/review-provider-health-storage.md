# S6 P3-01 provider health storage ownership

## Candidate scope

The public provider-health API still decides when an account group or a route may send and when one worker can acquire the probe. The storage repository owns the version 1 schema, SQLite row validation and the full locked transaction. The policy sees immutable cooldown values and a bounded capability for updating the same transaction. It has no raw database handle.

A runtime operation opens the already initialized ledger with SQLite requires-existing semantics. The original build created an empty replacement file when the authoritative ledger temporarily went missing. The new recovery test reproduced that behavior, restored the original bytes to their original path, and observed the original cooldown. Initialization, current schema validation, supported ledger format, fallback order, Retry-After semantics and the existing native token fence stay with their established owners.

## Evidence

- Base `7773f770ae84824d264aefe318e7fab34a84fc5b`. Implementation `44eaaaa2658867c9a3af667285c746fd7d3f2725`, tree `9e1c2b18df620069bf81a1092cdbd49852288a84`.
- RED, one new native missing-ledger recovery test, failed on the old source because an empty SQLite file had been created. Receipt `C:/Temp/s6a/qa-ph-red.xml`.
- GREEN, 27 native provider-health checks and direct caller cases, including the recovery regression, cross-process probe selection, stale token, group/route isolation and offline provider integration. Receipt `C:/Temp/s6a/qa-ph-native.xml`.
- GREEN, 21 existing source and module boundary checks. Receipt `C:/Temp/s6a/qa-ph-boundary.xml`.
- The unmodified production scanner detects zero provider-health findings. The provider-health facade loses its 45 legacy AT-07 findings. The candidate has 144 AT-07 findings remaining across production. Other M10 findings remain on the existing plan.
- The exploratory sweep of three complete unit files exceeded its 130-second local command limit. The focused checks above ran against the final code. Exact hosted full-suite validation follows integration.
- Four disposable test directories were removed. There were no paid requests or work against a shared or production ledger.

## Handoff

This slice can be applied after the terminal recovery and checkpoint composition. Review the locked repository updates and the native recovery test, then use the existing Windows and Linux standalone suite on the combined exact revision. M10 still has items outside this provider-health slice.
