# Presentation storyboard — Aegis (10–12 slides)

Build this in your slide tool of choice. Each slide: the headline, the visual,
and the one line to say. Lead with the problem and the live demo; keep text thin.

---

**1 · Title**
Aegis — Governance Control Plane for Financial Agent Fleets.
Visual: shield + fleet-of-agents diagram. Say: "The safety layer that lets a
bank run autonomous agents without betting the bank."

**2 · The problem (systemic risk)**
One agent with a payment tool = contained risk. A *fleet* sharing rails,
unattended = systemic risk. A prompt injection or one compromised agent moves
real money at machine speed. Visual: 5 agent icons → shared payment rail → 💥.

**3 · The gap most solutions leave**
Everyone logs and alerts *after* the money moved. That's forensics, not
prevention. Say: "Aegis **enforces** — the bad action never happens."

**4 · Architecture (one slide)**
The control-plane/data-plane diagram from ARCHITECTURE.md. Every action routes
through the Policy Enforcement Point; fail-closed pipeline; every outcome
hash-chained and streamed. Say the pipeline order out loud.

**5 · Pillar 1 — granular permissions**
Default-deny policy per agent: action × resource under conditions + separation
of duties. Visual: the billpay policy JSON, highlighted.

**6 · Pillar 2 — real-time spend caps**
Per-txn / per-agent / per-fleet / per-MCC + velocity, atomic. Operator raises a
cap live → effective next action. Visual: spend gauges.

**7 · Pillars 3 + 4 — kill switch + tamper-evident log**
Big red button halts the fleet in ~0.01 ms. Hash-chained audit: alter one record,
the chain breaks and we point to the exact row. Visual: the audit table + verify.

**8 · LIVE DEMO (the centerpiece — 90 seconds)**
1. Fleet runs — ALLOWs stream, gauges climb, one action HELD for approval.
2. Rogue agent (prompt-injected billpay) tries 4 attacks → 4 different DENYs.
3. Operator raises a cap live → next action passes.
4. **EMERGENCY STOP** → whole fleet freezes.
5. Simulate tamper → Verify integrity → caught at the exact record.

**9 · It's measured, not hand-waved**
Enforcement overhead **p50 0.6 ms · p99 1.2 ms** per action. ~1,700 decisions/s,
one engine. 17/17 enforcement tests pass. Auditability proven by tamper test.
Visual: the benchmark bar + green test output.

**10 · Honest production path**
Same interfaces, swap the parts: PDP → OPA/Cedar · counters → Redis · audit →
Postgres/WORM · identity → mTLS/SPIFFE · one worker → gateway fleet + LB.
Say: "We built demo-first, but the seams are real."

**11 · NIST AI RMF alignment**
Govern / Map / Measure / Manage — one line each (from NIST-mapping.md). Shows we
speak the bank's risk language.

**12 · Close**
"Trustworthy agent deployment needs a control plane. This is one that enforces,
in under a millisecond, and proves it." Repo + video link.
