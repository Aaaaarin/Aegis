"""Runtime configuration.

Every knob the server reads from the environment is resolved here, in one
place, with `.env` support so a deployment sets its secrets in a file or in the
platform's environment tab and never in source. Values are read lazily (plain
functions, not module constants) so tests can redirect the database or the
secret before building an app without an import-order fight.

Variables:
    AEGIS_ENV           dev (default) | prod. Prod refuses to boot on the
                        development pepper.
    AEGIS_DATABASE_URL  postgresql://... selects the Postgres store backend.
                        Anything else is treated as a SQLite file path.
    AEGIS_DB            Legacy SQLite path override; kept because the test
                        suite and existing tooling set it.
    AEGIS_SECRET        Signing pepper for tokens, passwords, offline grants.
    AEGIS_DEMO_MODE     1 enables the scripted rehearsal scenarios. Off by
                        default: the console shows only real traffic.
    AEGIS_SIGNED_IDENTITY
                        1 (default) accepts Ed25519 signed requests (RFC 9421
                        profile) as agent identity alongside bearer tokens.
                        0 runs bearer-only.
    AEGIS_BASE_URL      Where agent processes reach the gateway.
    AEGIS_FX_LIVE       1 enables the live FX refresher. Off by default: the
                        server runs on the persisted last-known-good rates and
                        makes no network calls.
    AEGIS_FX_REFRESH_SECONDS
                        Live refresh interval in seconds (default 3600). Only
                        read when AEGIS_FX_LIVE is on.
    AEGIS_PRODUCT_NAME  The name shown on the public page (default Aegis).
    AEGIS_CONTACT_URL   https:// or mailto: target of "Talk to us". Empty hides it.
    AEGIS_TRUST_PROXY   1 reads the visitor's address from X-Forwarded-For.
    RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAYX_ACCOUNT_NUMBER
                        RazorpayX test mode for the public sandbox. Test keys
                        only; without them payments go to a pretend bank.
    ANTHROPIC_API_KEY   Read by the hackathon console's agent workers, never by the server.
    OPENAI_API_KEY      Turns on the real AI agent on the public page. The gate itself
                        never asks a model anything.
    AEGIS_AI_DAILY_USD  The most the public page's AI may spend in a day (default 1).
    AEGIS_AI_MODEL      gpt-6-luna (default) or gpt-6.2-sol.
"""
from __future__ import annotations

import math
import os
from pathlib import Path

from dotenv import load_dotenv

_BACKEND = Path(__file__).resolve().parent
_REPO = _BACKEND.parent

# Real environment variables win over .env files; backend/.env wins over the
# repo-root .env. load_dotenv never overrides an already-set variable, so load
# order encodes that precedence.
load_dotenv(_BACKEND / ".env")
load_dotenv(_REPO / ".env")

DEV_SECRET = "aegis-dev-pepper-change-me"

_TRUTHY = {"1", "true", "yes", "on"}


def ai_key() -> str:
    return os.environ.get("OPENAI_API_KEY", "").strip()


def ai_model() -> str:
    return os.environ.get("AEGIS_AI_MODEL", "").strip() or "gpt-6-luna"


def ai_daily_usd() -> float | None:
    """None when it isn't a usable number, so a typo can't become no limit."""
    try:
        value = float(os.environ.get("AEGIS_AI_DAILY_USD", "").strip().lstrip("$") or 1)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def env() -> str:
    return os.environ.get("AEGIS_ENV", "dev").strip().lower()


def is_prod() -> bool:
    return env() in ("prod", "production")


def secret() -> str:
    return os.environ.get("AEGIS_SECRET") or DEV_SECRET


def using_dev_secret() -> bool:
    return secret() == DEV_SECRET


def database_url() -> str:
    """Postgres DSN or SQLite file path. AEGIS_DATABASE_URL wins; the legacy
    AEGIS_DB SQLite override stays honored for tests and local tooling."""
    url = os.environ.get("AEGIS_DATABASE_URL", "").strip()
    if url:
        return url
    return os.environ.get("AEGIS_DB", "").strip() or str(_BACKEND / "aegis.db")


def is_postgres_url(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


def demo_mode() -> bool:
    return os.environ.get("AEGIS_DEMO_MODE", "").strip().lower() in _TRUTHY


def product_name() -> str:
    """The name on the public page, the SDK snippets and the page title. One
    value, so the product can be renamed without touching a screen."""
    return os.environ.get("AEGIS_PRODUCT_NAME", "").strip() or "Aegis"


def contact_url() -> str:
    """Where "Talk to us" goes: a LinkedIn profile, a booking page or a mailto.
    Empty hides the button, because a dead contact link is worse than none."""
    url = os.environ.get("AEGIS_CONTACT_URL", "").strip()
    return url if url.startswith(("https://", "mailto:")) else ""


def trust_proxy() -> bool:
    """Whether the last X-Forwarded-For hop is ours to believe. On for hosts that
    sit behind one proxy (Render, Railway, Fly), off when reached directly."""
    return os.environ.get("AEGIS_TRUST_PROXY", "0").strip().lower() in _TRUTHY


def base_url() -> str:
    return os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def inline_agents() -> bool:
    """Whether the journey engine may run a stage in-process when no external
    agent worker claims it. On by default so a rehearsal or an offline venue
    still runs the whole journey; the console labels which executor acted. Set
    AEGIS_INLINE_AGENTS=0 to require real workers for every action."""
    return os.environ.get("AEGIS_INLINE_AGENTS", "1").strip().lower() in _TRUTHY


def inline_grace_seconds() -> float:
    """How long a task waits for an external worker before the inline fallback
    takes it. A couple of seconds gives real workers first claim without
    stalling a demo. Non-numeric or negative values fall back to the default."""
    raw = os.environ.get("AEGIS_INLINE_GRACE_SECONDS", "").strip()
    try:
        secs = float(raw)
    except ValueError:
        return 2.0
    return secs if secs >= 0 else 2.0


def signed_identity() -> bool:
    """Whether the gateway accepts RFC 9421-style Ed25519 signed requests as an
    agent credential, alongside (never instead of) bearer tokens. On by
    default; set AEGIS_SIGNED_IDENTITY=0 to run bearer-only."""
    return os.environ.get("AEGIS_SIGNED_IDENTITY", "1").strip().lower() in _TRUTHY


def fx_live() -> bool:
    return os.environ.get("AEGIS_FX_LIVE", "0").strip().lower() in _TRUTHY


def fx_refresh_seconds() -> int:
    """Refresh interval in seconds. A missing, non-numeric or non-positive
    value falls back to one hour, so a bad env var never wedges the loop."""
    raw = os.environ.get("AEGIS_FX_REFRESH_SECONDS", "").strip()
    try:
        seconds = int(raw)
    except ValueError:
        return 3600
    return seconds if seconds > 0 else 3600


def assert_boot_safe() -> None:
    """Refuse to start a production server in a state that would betray the
    product's own claims. A warning is not enough: nobody reads a warning on a
    platform dashboard, and this server signs credentials with the pepper."""
    problems: list[str] = []
    if is_prod() and using_dev_secret():
        problems.append("AEGIS_SECRET is unset: refusing to sign credentials "
                        "with the published development pepper in prod.")
    if is_prod() and not is_postgres_url(database_url()):
        problems.append("AEGIS_DATABASE_URL is not Postgres: a prod instance "
                        "on platform-local SQLite loses its audit chain on "
                        "every redeploy.")
    if problems:
        raise SystemExit("[aegis] refusing to boot:\n  - " + "\n  - ".join(problems))
