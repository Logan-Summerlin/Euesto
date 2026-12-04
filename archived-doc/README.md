# ARCHIVED DOC

Historical documents that are **fully implemented or superseded**. They describe past
design intent, not current behavior. Nothing in this folder is normative.

For current behavior, read `AGENTS.md`, `README.md`, and the authoritative references in
`docs/` (`ARCHITECTURE.md`, `TOOLS.md`, `LIMITS.md`, `PUBLICATION.md`, `CONTRIBUTING.md`,
`TROUBLESHOOTING.md`). Living plans are indexed in `docs/README.md`. File names here are
lowercase and hyphenated.

| Document | Status | Superseded by |
|---|---|---|
| `subagent-tool-plan.md` | Implemented in full; kept for design rationale only | `docs/TOOLS.md` (`investigate_repository`), `AGENTS.md` (Scoped investigation), `docs/ROADMAP.md` |
| `harness-fix-plan.md` | P0–P2 implemented; copy-on-write staging and the P3 product-scope items carried into `docs/ROADMAP.md` | `docs/TOOLS.md`, `docs/LIMITS.md`, `docs/PUBLICATION.md`, `docs/EGRESS.md`, `docs/ROADMAP.md` |
| `harness-qol-plan.md` | Implemented; the remaining validation-image work continued in `harness-validation-plan.md` | `docs/TOOLS.md`, `harness-validation-plan.md` |
| `harness-validation-plan.md` | Phases 1–3 and 6 done, the rest partly done; the open validation items carried into `docs/ROADMAP.md` | `docs/TESTING.md`, `scripts/validate.py`, `docs/ROADMAP.md` |
| `organization-plan.md` | Implemented; product naming and flat-test relocation carried into `docs/ROADMAP.md` | `docs/README.md`, `docs/ARCHITECTURE.md`, `docs/TESTING.md`, `docs/ROADMAP.md` |
| `simplification-plan.md` | Implemented; the findings left for a decision are carried into `docs/ROADMAP.md` | `docs/ROADMAP.md`, `CHANGELOG.md` |
| `improvement-plan.md` | Implemented or superseded item by item (disposition table at its top); formerly the root `Euesto QoL Plan.md` | `harness-fix-plan.md`, `docs/TROUBLESHOOTING.md`, `docs/TOOLS.md` |
| `context-limit-plan.md` | Implemented (§8): 150,000-token `coding` working set, 0.75 window share, 160,000-token prompt budget | `docs/LIMITS.md`, `docs/ARCHITECTURE.md` |
| `investigate-repository-summary-plan.md` | Implemented (§8): synthesis reserve, parent charge after summary, degraded-synthesis digest, `error_code` on failures | `docs/TOOLS.md`, `docs/LIMITS.md`, `docs/TROUBLESHOOTING.md` |
| `ci-validation-remediation-plan.md` | Phases 1–4 implemented; confirming Linux/Docker CI runs carried into `docs/ROADMAP.md` | `docs/TESTING.md`, `.github/workflows/`, `docs/ROADMAP.md` |
| `agentic-harness-plan.md` | Phases 0–5 implemented; the proposed Phases 6–7 carried into `docs/ROADMAP.md` | `docs/ARCHITECTURE.md`, `docs/TOOLS.md`, `docs/EGRESS.md`, `docs/ROADMAP.md` |
| `model-controls-plan.md` | Implemented: the user-set compaction threshold, the blended cost estimate, and the five thinking levels | `docs/LIMITS.md`, `docs/ARCHITECTURE.md` |
| `harness-tool-feedback-plan.md` | Implemented: read coverage, write confirmation, length-truncated calls, the compaction status handoff, and batch dedupe | `docs/TOOLS.md`, `docs/LIMITS.md` |
| `context-compaction-limits-plan.md` | Implemented: the 5–60% threshold, the fixed-context floor, and compaction before any call exceeds the mark | `docs/LIMITS.md`, `docs/ARCHITECTURE.md` |
| `codebase-simplification-plan.md` | Implemented: the Phase 1 bug fixes, dead code and duplication removal, the split gateway runtime, `src/runtime/` and QML dialogs, and the test-scaffolding consolidation; the left-out changes and reported findings carried into `docs/ROADMAP.md` | `docs/ARCHITECTURE.md`, `docs/TESTING.md`, `AGENTS.md`, `docs/ROADMAP.md`, `CHANGELOG.md` |
