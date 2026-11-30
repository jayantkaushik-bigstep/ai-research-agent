# Citations & Sourcing Rules

Applies to every new idea, approach, fix, or non-obvious design suggestion — in brainstorming,
planning, reviews, and chat answers alike. This product's whole promise is that its claims are
sourced; hold our own engineering claims to the same bar.

## HARD BLOCKS (reject if violated)

1. **Every proposed idea carries a source tag** — EITHER a real cited source OR the explicit
   "no source found" disclaimer. An idea with neither is a blocking failure.
2. **Actually web-search before claiming a source or its absence** — use `WebSearch` / `WebFetch`.
   Don't assert "no source found" without searching; don't assert a source from memory. If web
   tools are unavailable, say so.
3. **Never fabricate a citation** — no invented URLs, titles, authors, or dates. A made-up
   citation is worse than an honest disclaimer.

## REQUIRED PATTERNS

- **Citation format:** `Title — publisher/author — URL (accessed YYYY-MM-DD)`, then one line on
  how it supports the idea.
- **Disclaimer (verbatim):** **"No source found — this is an AI-generated idea."**
- **Prefer primary/authoritative sources** — the library's own docs (LangGraph, LangChain, FastAPI,
  SQLAlchemy, pgvector, arq, MUI), the provider's API docs (Groq, Gemini, Tavily), the original
  paper for eval/RAG methods (e.g. RAGAS), OWASP for security — over aggregator blogs.
- **APIs change fast:** for LangGraph and provider SDKs, cite current docs, not memory.
- **Match the claim to the source** — a source about X does not justify a claim about Y.
- **Scope:** cite novel or contestable claims (methods, trade-offs, "best practice",
  security/accuracy/perf claims). Trivial syntax or restating the request needs no citation.

## SUPPRESSIONS (do NOT flag)

- Statements about THIS repo's own design (cite `docs/plans/…`, `docs/adr/…`, or `path:line`).
- Trivial language/framework syntax any reference would confirm.
