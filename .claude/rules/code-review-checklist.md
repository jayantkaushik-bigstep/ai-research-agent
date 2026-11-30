# Code / Design Review Checklist

Applies to code and to design artifacts (the plan, ADRs, diagrams).

## Verdict
Every review ends with exactly one: **APPROVED** · **APPROVED_WITH_COMMENTS** ·
**CHANGES_REQUIRED**.

## Priority
| Priority | Meaning |
| --- | --- |
| **P1** | Blocker — security hole, contract breach, uncited claim reaching a user, broken build, data loss |
| **P2** | Should fix — correctness, performance, weak/missing test, plan deviation |
| **P3** | Nice to have — style, naming, minor cleanup |

## Finding format
```
### [P1] <short title>
**Where:** path/to/file:line  (or  docs/plans/…  §section)
**Issue:** what is wrong and what it causes.
**Fix:** the specific change (with code where useful).
```

## Checklist
1. **Correctness** — does it do what the plan task (`RP-n` / `Tn`) says? Edge cases handled?
2. **Contracts** — honours the System Contracts in `CLAUDE.md`: no citation no claim; section-scoped
   edits with stable `S` labels; user isolation; web content untrusted; providers swappable.
3. **Security** — `.claude/rules/security.md`: no secrets, SSRF-safe fetch, ownership checks,
   no raw HTML, no PII in logs/traces.
4. **Boundaries** — import-linter rules hold: `agents/*` ↛ `api/*`; `api/*` ↛ `agents/*/nodes`;
   vendor SDKs only in `providers/`; SQL only in `db/repositories/`. Schema changes start in
   `app/schemas/` and the web types are regenerated.
5. **Resilience** — LLM/search/fetch failures degrade as designed (fallback, skip source,
   `unverified`, `failed` + Retry), never crash a run silently or fake success.
6. **Migrations** — reversible `downgrade()`; one-way doors (embedding dimension, hard deletes)
   flagged for sign-off.
7. **Tests** — `.claude/rules/testing.md`: risk paths covered; existing tests extended before new
   ones are added.
8. **Simplicity** — YAGNI; no building beyond the task; no duplication or dead code.

If clean: state "No blocking issues found" and the verdict.
