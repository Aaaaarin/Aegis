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
Per-txn / per-agent / per-merchant-category / per-fleet + a velocity window that
counts attempts, all normalized to USD first, all atomic, all durable. Operator
raises a cap live → effective next action. Visual: spend gauges.

**7 · Pillars 3 + 4 — kill switch + tamper-evident log**
Big red button halts the fleet in ~0.01 ms. Hash-chained audit: alter one record,
the chain breaks and we point to the exact row. Visual: the audit table + verify.

**8 · LIVE DEMO (the centerpiece — 2 minutes, no terminal)**
Everything below is a button in the console.
1. Fleet runs — ALLOWs stream, gauges climb, balances move, one action HELD.
2. Click a DENY row → the ordered control trace, PASS/FAIL, and the note that
   nothing after the first failure ran. This is the slide judges retell.
3. Rogue agent → eight attacks, eight different controls, and the fleet
   quarantines the agent by itself.
4. **EMERGENCY STOP** with a reason → then try to approve the payment already
   held. It is refused, and the refusal is in the chain. This is the beat that
   answers "does your kill switch actually stop money?"
5. Simulate tamper → the row turns red → Verify integrity names the record.
6. If there is time: halve a cap in the policy editor and Simulate first —
   "this change would have denied 2 payments totalling $8,000."

**8b · Personas (30 seconds, optional)**
Sign in as the risk officer: the approve buttons are dead. Sign in as the
approver: the cap fields are dead. Separation of duties between humans, enforced
by the server, not by convention.

**9 · It's measured, not hand-waved**
Enforcement overhead **p50 ~0.6 ms** per action, reproducible from the console.
Kill-switch flip ~0.01 ms. **89 automated tests**, and the number that matters:
an adversarial suite that replays **twelve enforcement bypasses we found in our
own build** and asserts every one is closed. Say it plainly: we attacked this
ourselves and wrote the attacks down. Visual: the benchmark bar + the adversarial
test names.

**10 · Honest production path**
Same interfaces, swap the parts: PDP → OPA/Cedar · counters → Redis · audit →
Postgres/WORM · token identity → mTLS/SPIFFE · demo logins → the bank's IdP ·
mock rail → a real one · one worker → gateway fleet + LB.
Say: "We built demo-first, but the seams are real." Then name the three things
we deliberately did NOT build: a live LLM agent, externally anchored signed
checkpoints, and a real payment rail. Naming your own gaps first is what stops a
judge finding them for you.

**10b · What happens when Aegis is down**
Agents fail closed. An operator can pre-issue a signed, bounded, time-boxed
offline grant, and every action taken under it is reconciled into the chain when
the PEP returns. One slide, because it is a top-three jury question.

**11 · NIST AI RMF alignment**
Govern / Map / Measure / Manage — one line each (from NIST-mapping.md). Shows we
speak the bank's risk language.

**12 · Close**
"Trustworthy agent deployment needs a control plane. This is one that enforces,
in under a millisecond, and proves it." Repo + video link.
