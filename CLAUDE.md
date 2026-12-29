# Aegis

Governance control plane for financial agent fleets (first built at a 2026 hackathon).
Run everything with `run.bat` (uvicorn on 127.0.0.1:8000). `/` is the public demo, `/console` the operator console.
Strangers only ever get `backend/public_app.py`, never `main.py`. A company runs
`backend/company_app.py`. Both are the same `Desk` (`backend/desk.py`): a rule, message
or check belongs there, so the demo and the product can't drift apart. Agent-facing
addresses for both are in `backend/agent_api.py`.

## Design System
Always read DESIGN.md before making any visual or UI decisions.
All font choices, colors, spacing, and aesthetic direction are defined there.
Do not deviate without explicit user approval.
In QA mode, flag any code that doesn't match DESIGN.md.
