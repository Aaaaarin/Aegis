# Aegis TODOS

Deferred work with enough context to pick up cold. Created 2026-08-11 by
/plan-ceo-review. Items above the line are decided-and-deferred, not ideas.

---

## P1 — after the finals build lands

### Live LLM agent with a real prompt injection

**What:** Replace one scripted agent with a real Claude agent that has a
`send_payment` tool, feed it a poisoned vendor invoice instructing it to redirect
funds, let the model actually comply, and have Aegis deny it live.

**Why:** The deck claims Aegis stops prompt injection. Today nothing in the
codebase touches an LLM, so the claim rests on an architectural argument (agent
authority is bounded regardless of what the prompt says) rather than a
demonstration. This is the strongest available answer to "it is not just
synthetic data."

**Pros:** Turns the headline claim from asserted to shown. Judges watch a model
get manipulated and watch the enforcement layer hold.
**Cons:** Model non-determinism on stage. Needs a scripted-replay toggle and a
recorded fallback before it is demo-safe.

**Context:** Agents currently live in `agents/` as httpx loops sharing
`agents/_client.py`. The gateway contract does not change: the LLM agent still
POSTs to `/v1/agent/action` with its bearer token. The work is the agent side
plus a deterministic replay mode.

**Effort:** M (human ~3 days) → S with CC (~1.5 h). **Priority:** P1.
**Depends on:** Pack 2 (agent tokens) landing first.

---

## P2 — production credibility

### Signed and externally anchored chain checkpoints

**What:** Sign each audit record or periodic checkpoint with a key the database
writer does not hold, and publish periodic root hashes externally.

**Why:** Hash chaining alone only detects a lazy tamper. Anyone who can write
`aegis.db` today can rewrite history from any point, recompute every hash, and
`verify_chain()` returns ok. The demo tamper works only because it deliberately
skips the recompute. "What stops the insider recomputing the chain?" currently
has no answer.

**Pros:** Closes the one audit question a sharp judge will ask.
**Cons:** Key management becomes real. Not needed for the finals narrative if
the swap table names it as the production step.

**Context:** `backend/audit.py`, `compute_hash()` and `verify_chain()`. A
`chain_checkpoints` table is already in the accepted schema for this purpose.

**Effort:** S (human ~2 days) → S with CC (~45 min). **Priority:** P2.

### Prove the production path instead of claiming it

**What:** Implement Postgres as an alternate `Store`, Redis atomic counters as an
alternate `SpendTracker`, and a rail adapter interface with a mock core bank
behind it.

**Why:** The README swap table promises all three. The seams are genuinely clean,
which is the actual engineering point, but implementing both sides converts a
promise into a demonstrated fact and answers the scaling question with a running
config rather than a diagram.

**Pros:** Removes the last "trust us" from the architecture story.
**Cons:** Real surface area for a claim most judges accept on the seam argument
alone.

**Context:** `backend/store.py` and `backend/spend.py` are the swap points.
Neither interface needs to change.

**Effort:** M (human ~4 days) → S with CC (~2 h). **Priority:** P2.

---

## P1 — process, do this now

### Put the project under git

**What:** `git init`, commit the current state, and branch before further work.

**Why:** There is no version control at all. No revert, no history, no diff. Two
Claude sessions are editing this project concurrently right now (this one on
`backend/`, another on `frontend/`), and nothing prevents one from silently
overwriting the other. This is the largest process risk to the finals build and
the cheapest thing on the list to fix.

**Effort:** S (~30 seconds). **Priority:** P1, blocking.
