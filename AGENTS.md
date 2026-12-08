# Coding agent instructions

Implement SPEC.md in phases. Treat it as the contract; ACCEPTANCE.md defines release gates. This is a greenfield seed, not an existing working app. Do not claim tests or integration checks passed unless actually executed. Use synthetic fixtures and generated/public-domain or explicitly authorized audio; never access the owner's accounts, production storage, or monitoring endpoint during development without explicit authorization.

1. Phase 0: verify upstream APIs and dependency versions; document exact evidence and unknowns in docs/COMPATIBILITY.md. Choose and lock compatible dependencies and base/runtime image versions. Prove synthetic metadata round trips, mount behavior and import handoff assumptions. Record real DroppedNeedle tests as pending if no instance is available.
2. Phase 1: implement configuration, CLI, SQLite schema/migrations, playlist adapter, initialization, durable discovery and deduplication. Unit test with fixtures before media integration.
3. Phase 2: implement catalog validation, metadata normalization, authorized media adapter, codec preservation, tagging and validation. Test without live accounts.
4. Phase 3: implement delivery journal/recovery, polling, signal handling, locks, bounded retry and Kuma. Build container; run fault-injection and integration tests.
5. Phase 4: operator documentation, dependency lock, reproducible build instructions, deployment smoke test, release checklist. Report limitations and unresolved live checks.

Keep Python synchronous, stdlib-first, small modules, type hints, no ORM, no HTTP server, no cron, no named volumes. Prefer clear code over frameworks. Never use shell=True or interpolate remote metadata into shell commands. Do not add secrets to fixtures, output or commits. Do not invent API fields or mark incomplete retrieval as a successful snapshot. No production deployment or pushes without owner instruction. If a spec requirement cannot be proven, fail safely and document it, rather than silently relaxing it. Preserve user-facing config/CLI contracts or document proposed changes for review.
