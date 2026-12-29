# Aegis

Governance control plane for financial agent fleets (first built at a 2026 hackathon).
Run everything with `run.bat` (uvicorn on 127.0.0.1:8000). `/` is the public demo, `/console` the operator console.
Strangers only ever get `backend/public_app.py`, never `main.py`.

## Design System
Always read DESIGN.md before making any visual or UI decisions.
All font choices, colors, spacing, and aesthetic direction are defined there.
Do not deviate without explicit user approval.
In QA mode, flag any code that doesn't match DESIGN.md.
