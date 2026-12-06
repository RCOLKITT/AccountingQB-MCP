"""
QuickBooks Online MCP Server — Production Edition

A comprehensive MCP server for sole proprietors and small businesses.
Covers all QuickBooks Online entity types: transactions (purchases, deposits,
transfers, journal entries, bills, payments), reports (P&L, balance sheet,
cash flow, general ledger, AP/AR aging, trial balance), and entity management
(vendors, customers, accounts, items).

Built with FastMCP using flat parameters (required for Claude Desktop compatibility).
"""

import asyncio
import functools
import json
import logging
import os
import time
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP

try:
    from . import tax_tables as _tt
    from .context import QBContext, _default_ctx, get_ctx
    from .tax_tables import (  # noqa: F401 — the tax-data registry (L2)
        _280F_LIMITS,
        _1099_NEC_THRESHOLD,
        _AII_FIRST_YEAR_FACTOR,
        _AII_START_YEAR,
        _CA_BPA_APPROX,
        _CA_FED_BRACKETS_APPROX,
        _CA_PROV_FLAT_APPROX,
        _CA_PROVINCIAL_AGENCY_HINTS,
        _CA_SALES_TAX_REGIME,
        _CCA_CLASSES,
        _CLASS_10_1_CEILING,
        _CLASS_54_ZEV_CEILING,
        _CPP2_RATE_SELF,
        _CPP_BASIC_EXEMPTION,
        _CPP_PARAMS,
        _CPP_RATE_SELF,
        _CRA_INSTALMENT_DATES,
        _CRA_INSTALMENT_THRESHOLD,
        _FED_BRACKETS,
        _GST_QUICK_METHOD_CREDIT_BASE,
        _GST_QUICK_METHOD_LIMIT,
        _GST_WORKPAPER_FOOTER,
        _HOME_OFFICE_SIMPLIFIED,
        _MACRS_5YR,
        _MEALS_ITC_FACTOR,
        _QUICK_METHOD_REMITTANCE,
        _RATES,
        _RETIREMENT_LIMITS,
        _SE_MEDICARE_RATE,
        _SE_NET_EARNINGS_FACTOR,
        _SE_SS_RATE,
        _SEC_179_LIMITS,
        _SEC_195,
        _SS_WAGE_BASE,
        _STD_MILEAGE_CENTS,
        _SUV_179_CAP,
        _SYSTEM_EQUITY_SUBTYPES,
        _T4A_ADMIN_THRESHOLD,
        _TCJA_PHASE_DOWN,
        _US_STATE_TAX,
        TABLES,
        TAX_DATA_VERIFIED,
        TAX_DATA_VERSION,
        TaxDataError,
        _ca_agency_is_provincial,
        _ca_regime,
        _ca_regime_describe,
        classify_account,
        is_home_office_account,
        is_home_office_subtype,
        line_limitation,
        load_ledger,
        tax_data_footer,
        tax_value,
        tax_value_or_latest,
        verify_ledger_chain,
    )
except ImportError:  # pragma: no cover — direct script execution (no package)
    import tax_tables as _tt
    from context import QBContext, _default_ctx, get_ctx
    from tax_tables import (  # noqa: F401
        _280F_LIMITS,
        _1099_NEC_THRESHOLD,
        _AII_FIRST_YEAR_FACTOR,
        _AII_START_YEAR,
        _CA_BPA_APPROX,
        _CA_FED_BRACKETS_APPROX,
        _CA_PROV_FLAT_APPROX,
        _CA_PROVINCIAL_AGENCY_HINTS,
        _CA_SALES_TAX_REGIME,
        _CCA_CLASSES,
        _CLASS_10_1_CEILING,
        _CLASS_54_ZEV_CEILING,
        _CPP2_RATE_SELF,
        _CPP_BASIC_EXEMPTION,
        _CPP_PARAMS,
        _CPP_RATE_SELF,
        _CRA_INSTALMENT_DATES,
        _CRA_INSTALMENT_THRESHOLD,
        _FED_BRACKETS,
        _GST_QUICK_METHOD_CREDIT_BASE,
        _GST_QUICK_METHOD_LIMIT,
        _GST_WORKPAPER_FOOTER,
        _HOME_OFFICE_SIMPLIFIED,
        _MACRS_5YR,
        _MEALS_ITC_FACTOR,
        _QUICK_METHOD_REMITTANCE,
        _RATES,
        _RETIREMENT_LIMITS,
        _SE_MEDICARE_RATE,
        _SE_NET_EARNINGS_FACTOR,
        _SE_SS_RATE,
        _SEC_179_LIMITS,
        _SEC_195,
        _SS_WAGE_BASE,
        _STD_MILEAGE_CENTS,
        _SUV_179_CAP,
        _SYSTEM_EQUITY_SUBTYPES,
        _T4A_ADMIN_THRESHOLD,
        _TCJA_PHASE_DOWN,
        _US_STATE_TAX,
        TABLES,
        TAX_DATA_VERIFIED,
        TAX_DATA_VERSION,
        TaxDataError,
        _ca_agency_is_provincial,
        _ca_regime,
        _ca_regime_describe,
        classify_account,
        is_home_office_account,
        is_home_office_subtype,
        line_limitation,
        load_ledger,
        tax_data_footer,
        tax_value,
        tax_value_or_latest,
        verify_ledger_chain,
    )

mcp = FastMCP("quickbooks")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("quickbooks-mcp")

# Quiet the HTTP client loggers: at INFO, httpx logs every outbound request URL,
# which for QuickBooks calls includes the realm id and the /query SQL string
# (account names, filters). We never want customer data or realm ids in logs.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Set True by remote.py when this process is the hosted connector. It is a
# STATIC property of the deployment — qb_server_info reports it unconditionally,
# never inferring "local vs hosted" from the (mutable) QuickBooks session state.
_HOSTED_CONNECTOR = False

# ---------------------------------------------------------------------------
# Encrypted Credential Storage
# ---------------------------------------------------------------------------
# Tokens at rest are encrypted with a machine-derived key. The key is
# generated once per installation and stored alongside the data directory.
# This prevents tokens from being readable if the file is copied to another
# machine or leaked.

_DATA_DIR = Path(
    os.environ.get(
        "QB_DATA_DIR",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".qb_data"),
    )
)
_DATA_DIR.mkdir(parents=True, exist_ok=True)


def _get_or_create_key() -> bytes:
    """Get or create a machine-local encryption key (Fernet-compatible)."""
    key_file = _DATA_DIR / ".key"
    if key_file.exists():
        try:
            return key_file.read_bytes().strip()
        except OSError:
            pass
    # Generate a new key from machine identity + random salt
    try:
        from cryptography.fernet import Fernet

        key = Fernet.generate_key()
    except ImportError:
        # Fallback: base64-encoded random bytes (still Fernet-compatible)
        import base64
        import secrets

        key = base64.urlsafe_b64encode(secrets.token_bytes(32))
    try:
        key_file.write_bytes(key)
        os.chmod(str(key_file), 0o600)  # owner-only read
    except OSError:
        pass
    return key


def _encrypt_token(token: str) -> str:
    """Encrypt a token string for storage at rest."""
    try:
        from cryptography.fernet import Fernet

        f = Fernet(_get_or_create_key())
        return f.encrypt(token.encode()).decode()
    except ImportError:
        logger.warning("cryptography not installed — tokens stored in plaintext")
        return token


def _decrypt_token(encrypted: str) -> str:
    """Decrypt a stored token. Falls back to plaintext if decryption fails."""
    try:
        from cryptography.fernet import Fernet

        f = Fernet(_get_or_create_key())
        return f.decrypt(encrypted.encode()).decode()
    except ImportError:
        return encrypted
    except Exception:
        # Likely a plaintext token from before encryption was enabled
        return encrypted


def _save_token(token: str, filename: str = "refresh_token.enc") -> None:
    """Encrypt and persist a token to disk."""
    token_path = _DATA_DIR / filename
    try:
        encrypted = _encrypt_token(token)
        token_path.write_text(encrypted)
        os.chmod(str(token_path), 0o600)
    except OSError as e:
        logger.warning(f"Could not save token: {e}")


def _load_token(filename: str = "refresh_token.enc") -> Optional[str]:
    """Load and decrypt a persisted token."""
    token_path = _DATA_DIR / filename
    if not token_path.exists():
        return None
    try:
        encrypted = token_path.read_text().strip()
        if encrypted:
            return _decrypt_token(encrypted)
    except OSError as e:
        logger.warning(f"Could not load token: {e}")
    return None


# ---------------------------------------------------------------------------
# Rate Limiting
# ---------------------------------------------------------------------------
# QuickBooks API allows ~500 requests per minute per realm. We enforce a
# conservative local limit to prevent accidental flooding.

_RATE_LIMIT_MAX = int(os.environ.get("QB_RATE_LIMIT", "200"))  # per minute
_RATE_LIMIT_WINDOW = 60  # seconds
_request_timestamps: list[float] = []


def _check_rate_limit() -> None:
    """Raise an error if we're making too many API calls."""
    now = time.time()
    cutoff = now - _RATE_LIMIT_WINDOW
    # Prune old timestamps
    while _request_timestamps and _request_timestamps[0] < cutoff:
        _request_timestamps.pop(0)
    if len(_request_timestamps) >= _RATE_LIMIT_MAX:
        raise RuntimeError(
            f"Rate limit exceeded: {_RATE_LIMIT_MAX} requests per minute. "
            "Please wait before making additional requests."
        )
    _request_timestamps.append(now)


# ---------------------------------------------------------------------------
# License Gating
# ---------------------------------------------------------------------------
# When distributed as a paid product, tools are split into FREE (always
# available) and PAID (requires valid license). During development and
# self-hosted use, all tools are unlocked by default.

LICENSE_KEY = os.environ.get("QB_LICENSE_KEY", "")
_LICENSE_VALIDATION_URL = os.environ.get(
    # Gated BY DEFAULT: every build of the connector (hosted, .mcpb extension,
    # desktop app, raw PyPI/self-host) validates licenses against the hosted
    # broker unless QB_LICENSE_URL is explicitly set. Set it to "" to disable
    # enforcement for local development. Defaulting this (rather than relying on
    # each distribution to set the env) is what closes the "forgot to wire it →
    # free product" hole; see tests/test_enforcement_wired.py.
    "QB_LICENSE_URL",
    "https://accountingqb.com/api/validate",
)
_license_cache: dict = {}  # {key: {valid, tier, validated_at, expires}}
# Re-validate hourly so trial-expiry / cancellation is enforced within the hour
# (not the 90-day refresh-token lifetime).
_LICENSE_CACHE_TTL = 3600  # 1 hour
# Backend-unreachable grace: keep the last CONFIRMED verdict this long, then
# fail closed. Protects paying users through an outage without an open bypass.
_LICENSE_GRACE_SECONDS = 72 * 3600  # 72 hours

# Tool classification: FREE tools are always available; PAID require a valid,
# ACTIVE license (trialing within window, or subscribed). The free set is
# deliberately tiny — connectivity + connection-management ONLY, with NO
# financial-reporting value — so the product's value (reports, lists, tax,
# bookkeeping, writes) sits entirely behind an active trial/subscription and
# shuts off cleanly at trial expiry. An expired user can still see their company
# is connected and manage/reconnect it (to then subscribe), but gets no books.
FREE_TOOLS = {
    "qb_server_info",  # diagnostic: version/tool count, NO QuickBooks data at all
    "qb_company_info",  # connectivity proof + a connected-company name; no books
    "qb_list_companies",  # pick which connected company (metadata only)
    "qb_switch_company",  # switch active company (metadata only)
    "qb_refresh_connection",  # silent hosted reconnect (no books)
}


def _effective_license_key() -> str:
    """License key for the current connection.

    Single-tenant deployments use the QB_LICENSE_KEY environment value; the
    remote multi-tenant service sets QBContext.license_key per request from
    the verified JWT claim, which takes precedence.
    """
    return get_ctx().license_key or LICENSE_KEY


async def _validate_license(key: str) -> dict:
    """Validate a license key against the remote API.

    Re-checks hourly (``_LICENSE_CACHE_TTL``) so a trial that expires or a
    subscription that cancels stops working within the cache window — NOT the
    90-day refresh-token lifetime. When the backend is unreachable we fall back
    to the last SUCCESSFUL result for a bounded grace window
    (``_LICENSE_GRACE_SECONDS``) so a real paying user rides out an outage, then
    we FAIL CLOSED — an indefinite "offline = valid" was an open door
    (block the network → free forever). The grace only extends the last known
    verdict; it never invents a valid result that was never confirmed.
    """
    if not key:
        return {"valid": False, "tier": "free", "reason": "no_key"}

    now = time.time()
    cached = _license_cache.get(key)
    # Fresh cache (verified within the last hour) — trust it.
    if cached and cached.get("expires", 0) > now:
        return cached

    # If no validation URL configured, treat any key as valid (dev mode). This
    # is the master switch: prod enforcement turns ON by setting QB_LICENSE_URL,
    # and OFF (instant rollback) by unsetting it.
    if not _LICENSE_VALIDATION_URL:
        return {
            "valid": True,
            "tier": "pro",
            "reason": "dev_mode",
            "expires": now + _LICENSE_CACHE_TTL,
            "validated_at": now,
        }

    def _grace_or_closed(reason: str) -> dict:
        """Backend unreachable: extend the last CONFIRMED verdict for a bounded
        window, else refuse. Never upgrades an unknown key to valid."""
        if cached and now - cached.get("validated_at", 0) <= _LICENSE_GRACE_SECONDS:
            return {**cached, "reason": f"grace_{reason}"}
        return {"valid": False, "tier": "free", "reason": f"unvalidated_{reason}"}

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(_LICENSE_VALIDATION_URL, json={"key": key})
        if resp.status_code == 200:
            result = resp.json()
            result["validated_at"] = now  # last CONFIRMED check (grace anchor)
            result["expires"] = now + _LICENSE_CACHE_TTL
            _license_cache[key] = result
            return result
        # Non-200 (5xx/4xx from our own API): treat as unreachable → bounded grace.
        return _grace_or_closed(f"http_{resp.status_code}")
    except Exception as e:
        logger.warning(f"License validation failed: {e}")
        return _grace_or_closed("offline")


def require_license(func):
    """Decorator that gates a tool behind license validation.
    Free tools (in FREE_TOOLS set) always pass through.
    When no license system is configured, all tools are unlocked (dev mode)."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        tool_name = func.__name__
        # Free tools always allowed
        if tool_name in FREE_TOOLS:
            return await func(*args, **kwargs)
        # No license system configured = dev/self-hosted mode = all unlocked
        if not _effective_license_key() and not _LICENSE_VALIDATION_URL:
            return await func(*args, **kwargs)
        # Validate license
        result = await _validate_license(_effective_license_key())
        if result.get("valid"):
            return await func(*args, **kwargs)
        return (
            f"⚠️ This tool ({tool_name}) requires a paid license.\n\n"
            f"Your current plan: **{result.get('tier', 'free')}**\n"
            f"Upgrade at: https://accountingqb.com/pricing\n\n"
            f"Free tools available: {', '.join(sorted(FREE_TOOLS))}"
        )

    return wrapper


# ---------------------------------------------------------------------------
# Usage Tracking
# ---------------------------------------------------------------------------
# Reports tool invocations to AccountingQB API for analytics and "time saved"
# calculations. This is non-blocking and fire-and-forget — tool execution is
# never interrupted by tracking failures.

# Strong references to in-flight tracking tasks. asyncio only holds a weak
# reference to tasks created with create_task(), so without this set a
# fire-and-forget task can be garbage-collected before its POST completes.
_usage_tasks: set = set()


async def _track_usage(tool_name: str, license_key: str, realm_id: str | None) -> None:
    """Report tool usage to AccountingQB API (non-blocking, fire-and-forget).
    Silently fails if license key is not set or API is unreachable.

    license_key and realm_id are captured synchronously at call time (see
    track_usage) rather than re-read from the request context here — in the
    stateless-HTTP remote server the request context may already be torn down
    by the time this background task runs."""
    if not license_key:
        return

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                USAGE_API_URL,
                json={
                    "licenseKey": license_key,
                    "toolName": tool_name,
                    "realmId": realm_id or None,
                },
            )
    except Exception as e:
        # Non-blocking — don't interrupt tool execution for tracking failures
        logger.debug(f"Usage tracking failed for {tool_name}: {e}")


def track_usage(func):
    """Decorator that tracks tool usage after successful execution.
    Runs tracking in background task to avoid blocking tool response."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        result = await func(*args, **kwargs)
        # Capture the effective license + realm NOW, while the request context
        # is live (single-tenant: QB_LICENSE_KEY; remote: per-request JWT claim).
        license_key = _effective_license_key()
        if license_key:
            try:
                realm_id = get_ctx().realm_id
                task = asyncio.create_task(
                    _track_usage(func.__name__, license_key, realm_id)
                )
                _usage_tasks.add(task)
                task.add_done_callback(_usage_tasks.discard)
            except RuntimeError:
                # No running event loop — skip tracking rather than crash.
                pass
        return result

    return wrapper


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
QB_CLIENT_ID = os.environ.get("QB_CLIENT_ID", "")
QB_CLIENT_SECRET = os.environ.get("QB_CLIENT_SECRET", "")
QB_REDIRECT_URI = os.environ.get("QB_REDIRECT_URI", "http://localhost:8080/callback")
QB_REALM_ID = os.environ.get("QB_REALM_ID", "")
QB_REFRESH_TOKEN = os.environ.get("QB_REFRESH_TOKEN", "")

# Hosted mode: fetch tokens from AccountingQB API instead of local storage.
# Per-connection state (tokens, active realm, company list) lives in
# QBContext (see context.py); only configuration inputs stay module-level.
QB_API_URL = os.environ.get("QB_API_URL", "https://accountingqb.com")

# Usage tracking: report tool invocations back to AccountingQB for analytics
USAGE_API_URL = os.environ.get("QB_USAGE_API_URL", f"{QB_API_URL}/api/usage/track")

# Friendly error for hosted users whose license has no connected company yet.
_NO_COMPANY_CONNECTED_MSG = (
    "No QuickBooks company is connected to your AccountingQB account yet. "
    "Connect one at https://accountingqb.com/dashboard, then run "
    "qb_refresh_connection."
)


def _utcnow() -> datetime:
    """Timezone-aware UTC now. All token-expiry math uses aware datetimes."""
    return datetime.now(timezone.utc)


def _as_aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Coerce a datetime to timezone-aware UTC (naive values are assumed UTC)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_token_expiry(expires_at: Optional[str]) -> datetime:
    """Parse the broker's ISO-8601 expiresAt into aware UTC (1h fallback)."""
    if expires_at:
        try:
            parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            return _as_aware_utc(parsed)
        except ValueError:
            logger.warning(f"Unparseable token expiry {expires_at!r}; assuming 1h")
    return _utcnow() + timedelta(hours=1)


def _adopt_hosted_companies(ctx: "QBContext", companies: list) -> None:
    """Install a freshly fetched hosted-company list into the context.

    PRESERVES the active company: if ctx.realm_id is already set and still in
    the fetched list, it stays active — a token refresh or qb_refresh_connection
    must never silently switch the user's company (user-reported: after an
    expiry the active company reset from their working file to the FIRST
    connected company, and later calls ran against the wrong books — a
    wrong-company-write risk). Falls back to the first company only when no
    realm is set or the previous realm is no longer connected.
    """
    ctx.hosted_companies = companies
    ctx.hosted_mode = True
    ctx.hosted_loaded = True
    active = next(
        (c for c in companies if c["realmId"] == ctx.realm_id),
        None,
    )
    if active is None:
        active = companies[0]
        ctx.realm_id = active["realmId"]
    ctx.refresh_token = active["refreshToken"]
    if ctx.persist_tokens:
        # Cache tokens locally for offline resilience
        _save_hosted_tokens(companies)


def _fetch_hosted_tokens(ctx: Optional["QBContext"] = None) -> bool:
    """Fetch OAuth tokens from AccountingQB API using license key.
    Returns True if successful, False otherwise."""
    if ctx is None:
        ctx = get_ctx()

    license_key = ctx.license_key or LICENSE_KEY
    if not license_key:
        return False

    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                f"{QB_API_URL}/api/oauth/token", json={"licenseKey": license_key}
            )
            if resp.status_code == 200:
                data = resp.json()
                companies = data.get("companies", [])
                if companies:
                    _adopt_hosted_companies(ctx, companies)
                    logger.info(
                        f"Loaded {len(companies)} company(s) from AccountingQB API (hosted mode)"
                    )
                    return True
                ctx.hosted_loaded = True  # broker reachable; simply no companies
            elif resp.status_code == 404:
                ctx.hosted_loaded = True
                logger.info("No QuickBooks companies connected yet")
            else:
                logger.warning(f"Failed to fetch tokens from API: {resp.status_code}")
    except Exception as e:
        logger.warning(f"Could not fetch hosted tokens: {e}")
        # Try loading cached hosted tokens
        if _load_hosted_tokens(ctx):
            return True
    return False


def _save_hosted_tokens(companies: list) -> None:
    """Cache hosted tokens locally for offline use."""
    cache_path = _DATA_DIR / "hosted_tokens.json"
    try:
        # Encrypt the entire payload
        payload = json.dumps(companies)
        encrypted = _encrypt_token(payload)
        cache_path.write_text(encrypted)
        os.chmod(str(cache_path), 0o600)
    except Exception as e:
        logger.warning(f"Could not cache hosted tokens: {e}")


def _load_hosted_tokens(ctx: Optional["QBContext"] = None) -> bool:
    """Load cached hosted tokens for offline resilience."""
    if ctx is None:
        ctx = get_ctx()
    if not ctx.persist_tokens:
        return False

    cache_path = _DATA_DIR / "hosted_tokens.json"
    if not cache_path.exists():
        return False
    try:
        encrypted = cache_path.read_text().strip()
        decrypted = _decrypt_token(encrypted)
        companies = json.loads(decrypted)
        if companies:
            ctx.hosted_companies = companies
            ctx.hosted_mode = True
            ctx.hosted_loaded = True
            # Preserve the active company (same contract as
            # _adopt_hosted_companies) — offline fallback must not switch files.
            active = next((c for c in companies if c["realmId"] == ctx.realm_id), None)
            if active is None:
                active = companies[0]
                ctx.realm_id = active["realmId"]
            ctx.refresh_token = active["refreshToken"]
            logger.info(f"Loaded {len(companies)} cached company(s) (offline mode)")
            return True
    except Exception as e:
        logger.warning(f"Could not load cached hosted tokens: {e}")
    return False


# ---------------------------------------------------------------------------
# Default context initialization (single-tenant startup)
# ---------------------------------------------------------------------------
# The default QBContext is seeded from the environment. Hosted mode is now
# LAZY: no network calls happen at import time — the first tool call that
# needs a token fetches the company list from the AccountingQB API.

_default_ctx.realm_id = QB_REALM_ID
_default_ctx.refresh_token = QB_REFRESH_TOKEN

_key_upper = LICENSE_KEY.upper()
_IS_DEMO_KEY = _key_upper == "DEMO" or _key_upper.startswith("LK-DEMO-")

# STATIC deployment signal, captured ONCE at import. Hosted-broker mode is a
# CONFIG property (a license key, no local refresh token), not a session state —
# so qb_server_info reports it from THIS, never from the mutable
# ctx.hosted_mode, which _load_hosted_tokens() flips to True when cached tokens
# load. That mutation is what made the deployment mode "change after a refresh"
# on the same build (the recurring P3).
_HOSTED_BROKER_CONFIG = bool(LICENSE_KEY and not QB_REFRESH_TOKEN and not _IS_DEMO_KEY)

if _HOSTED_BROKER_CONFIG:
    # Hosted mode: tokens are brokered by the AccountingQB API (lazily).
    _default_ctx.hosted_mode = True
else:
    # Fallback: Prefer persisted encrypted token, then legacy plaintext, then env var
    _encrypted_token = _load_token("refresh_token.enc")
    if _encrypted_token:
        _default_ctx.refresh_token = _encrypted_token
        logger.info("Loaded encrypted refresh token from disk")
    else:
        # Check for legacy plaintext token file and migrate it
        _legacy_token_file = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), ".qb_refresh_token"
        )
        if os.path.exists(_legacy_token_file):
            try:
                with open(_legacy_token_file) as _f:
                    _saved = _f.read().strip()
                if _saved:
                    _default_ctx.refresh_token = _saved
                    # Migrate to encrypted storage
                    _save_token(_saved)
                    logger.info("Migrated legacy token to encrypted storage")
                    try:
                        os.remove(_legacy_token_file)
                    except OSError:
                        pass
            except OSError:
                pass

QB_ENVIRONMENT = os.environ.get("QB_ENVIRONMENT", "production")

# Intuit is migrating all report responses to a modernized service on
# Aug 31, 2026. Setting QB_REPORTS_V2_TEST=1 routes report requests
# through it today (via Intuit's temporary _testing_migration parameter)
# so parsing drift can be caught before the forced cutover.
QB_REPORTS_V2_TEST = os.environ.get("QB_REPORTS_V2_TEST", "").lower() in (
    "1",
    "true",
    "yes",
)

BASE_URL = (
    "https://quickbooks.api.intuit.com"
    if QB_ENVIRONMENT == "production"
    else "https://sandbox-quickbooks.api.intuit.com"
)
AUTH_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

# ---------------------------------------------------------------------------
# Demo Mode
# ---------------------------------------------------------------------------
# Demo mode returns mock data for reviewers who don't have QuickBooks access.
# Activated by license keys starting with "LK-DEMO-" or the exact key "DEMO".


def _is_demo_mode() -> bool:
    """Check if we're running in demo mode (for reviewers without QuickBooks)."""
    if not LICENSE_KEY:
        return False
    key_upper = LICENSE_KEY.upper()
    return key_upper == "DEMO" or key_upper.startswith("LK-DEMO-")


_DEMO_MODE = _is_demo_mode()


def _demo_active() -> bool:
    """Per-request demo check. Local mode: the QB_LICENSE_KEY env var
    (module-level _DEMO_MODE). Hosted mode: the per-request ctx.license_key
    set by remote.py — a reviewer signing in with an LK-DEMO- license gets
    demo-mode mock data through the remote connector too."""
    if _DEMO_MODE:
        return True
    key = (getattr(get_ctx(), "license_key", "") or "").upper()
    return key == "DEMO" or key.startswith("LK-DEMO-")


# Demo company info
DEMO_COMPANY = {
    "CompanyName": "Acme Consulting LLC",
    "LegalName": "Acme Consulting LLC",
    "CompanyAddr": {
        "Line1": "123 Main Street",
        "City": "San Francisco",
        "CountrySubDivisionCode": "CA",
        "PostalCode": "94102",
    },
    "Email": {"Address": "hello@acmeconsulting.com"},
    "PrimaryPhone": {"FreeFormNumber": "(415) 555-0123"},
    "FiscalYearStartMonth": "January",
    "Country": "US",
    "EmployerId": "12-3456789",
}

# Demo vendors
DEMO_VENDORS = [
    {
        "Id": "1",
        "DisplayName": "Amazon Web Services",
        "Balance": 2847.50,
        "Active": True,
    },
    {"Id": "2", "DisplayName": "Google Workspace", "Balance": 0, "Active": True},
    {"Id": "3", "DisplayName": "WeWork", "Balance": 1500.00, "Active": True},
    {
        "Id": "4",
        "DisplayName": "Zoom Communications",
        "Balance": 149.90,
        "Active": True,
    },
    {"Id": "5", "DisplayName": "Staples Office Supplies", "Balance": 0, "Active": True},
    {"Id": "6", "DisplayName": "United Airlines", "Balance": 0, "Active": True},
    {"Id": "7", "DisplayName": "Uber for Business", "Balance": 0, "Active": True},
    {
        "Id": "8",
        "DisplayName": "Adobe Creative Cloud",
        "Balance": 599.88,
        "Active": True,
    },
]

# Demo customers
DEMO_CUSTOMERS = [
    {
        "Id": "1",
        "DisplayName": "TechStart Inc",
        "Balance": 15000.00,
        "Active": True,
        "PrimaryEmailAddr": {"Address": "ap@techstart.io"},
    },
    {
        "Id": "2",
        "DisplayName": "Green Valley Farms",
        "Balance": 7500.00,
        "Active": True,
        "PrimaryEmailAddr": {"Address": "billing@greenvalley.com"},
    },
    {
        "Id": "3",
        "DisplayName": "Metro Legal Services",
        "Balance": 0,
        "Active": True,
        "PrimaryEmailAddr": {"Address": "accounts@metrolegal.com"},
    },
    {
        "Id": "4",
        "DisplayName": "Sunrise Healthcare",
        "Balance": 22500.00,
        "Active": True,
        "PrimaryEmailAddr": {"Address": "finance@sunrisehc.org"},
    },
    {
        "Id": "5",
        "DisplayName": "Blue Ocean Media",
        "Balance": 4200.00,
        "Active": True,
        "PrimaryEmailAddr": {"Address": "pay@blueocean.media"},
    },
]

# Demo accounts (Chart of Accounts)
DEMO_ACCOUNTS = [
    {
        "Id": "1",
        "Name": "Checking",
        "AccountType": "Bank",
        "AccountSubType": "Checking",
        "CurrentBalance": 47523.84,
        "Active": True,
        "FullyQualifiedName": "Checking",
    },
    {
        "Id": "2",
        "Name": "Savings",
        "AccountType": "Bank",
        "AccountSubType": "Savings",
        "CurrentBalance": 125000.00,
        "Active": True,
        "FullyQualifiedName": "Savings",
    },
    {
        "Id": "3",
        "Name": "Accounts Receivable",
        "AccountType": "Accounts Receivable",
        "AccountSubType": "AccountsReceivable",
        "CurrentBalance": 49200.00,
        "Active": True,
        "FullyQualifiedName": "Accounts Receivable",
    },
    {
        "Id": "4",
        "Name": "Accounts Payable",
        "AccountType": "Accounts Payable",
        "AccountSubType": "AccountsPayable",
        "CurrentBalance": 5097.28,
        "Active": True,
        "FullyQualifiedName": "Accounts Payable",
    },
    {
        "Id": "5",
        "Name": "Consulting Revenue",
        "AccountType": "Income",
        "AccountSubType": "ServiceFeeIncome",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Consulting Revenue",
    },
    {
        "Id": "6",
        "Name": "Software Revenue",
        "AccountType": "Income",
        "AccountSubType": "SalesOfProductIncome",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Software Revenue",
    },
    {
        "Id": "7",
        "Name": "Office Supplies",
        "AccountType": "Expense",
        "AccountSubType": "SuppliesMaterials",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Office Supplies",
    },
    {
        "Id": "8",
        "Name": "Software & Subscriptions",
        "AccountType": "Expense",
        "AccountSubType": "DuesSubscriptions",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Software & Subscriptions",
    },
    {
        "Id": "9",
        "Name": "Travel",
        "AccountType": "Expense",
        "AccountSubType": "Travel",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Travel",
    },
    {
        "Id": "10",
        "Name": "Rent",
        "AccountType": "Expense",
        "AccountSubType": "RentOrLeaseOfBuildings",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Rent",
    },
    {
        "Id": "11",
        "Name": "Professional Services",
        "AccountType": "Expense",
        "AccountSubType": "LegalProfessionalFees",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Professional Services",
    },
    {
        "Id": "12",
        "Name": "Advertising",
        "AccountType": "Expense",
        "AccountSubType": "AdvertisingPromotional",
        "CurrentBalance": 0,
        "Active": True,
        "FullyQualifiedName": "Advertising",
    },
    {
        "Id": "13",
        "Name": "Owner's Equity",
        "AccountType": "Equity",
        "AccountSubType": "OwnersEquity",
        "CurrentBalance": 77876.56,
        "Active": True,
        "FullyQualifiedName": "Owner's Equity",
    },
]

# Demo transactions (recent expenses)
DEMO_TRANSACTIONS = [
    {
        "Id": "101",
        "TxnDate": "2026-03-25",
        "TotalAmt": 149.90,
        "EntityRef": {"name": "Zoom Communications"},
        "AccountRef": {"name": "Software & Subscriptions"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "Zoom Pro Annual"}],
    },
    {
        "Id": "102",
        "TxnDate": "2026-03-22",
        "TotalAmt": 1500.00,
        "EntityRef": {"name": "WeWork"},
        "AccountRef": {"name": "Rent"},
        "PaymentType": "Check",
        "Line": [{"Description": "March coworking space"}],
    },
    {
        "Id": "103",
        "TxnDate": "2026-03-20",
        "TotalAmt": 847.50,
        "EntityRef": {"name": "Amazon Web Services"},
        "AccountRef": {"name": "Software & Subscriptions"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "AWS monthly hosting"}],
    },
    {
        "Id": "104",
        "TxnDate": "2026-03-18",
        "TotalAmt": 234.56,
        "EntityRef": {"name": "Staples Office Supplies"},
        "AccountRef": {"name": "Office Supplies"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "Office supplies"}],
    },
    {
        "Id": "105",
        "TxnDate": "2026-03-15",
        "TotalAmt": 425.00,
        "EntityRef": {"name": "United Airlines"},
        "AccountRef": {"name": "Travel"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "Flight to Chicago client meeting"}],
    },
    {
        "Id": "106",
        "TxnDate": "2026-03-12",
        "TotalAmt": 2000.00,
        "EntityRef": {"name": "Amazon Web Services"},
        "AccountRef": {"name": "Software & Subscriptions"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "AWS reserved instances"}],
    },
    {
        "Id": "107",
        "TxnDate": "2026-03-10",
        "TotalAmt": 599.88,
        "EntityRef": {"name": "Adobe Creative Cloud"},
        "AccountRef": {"name": "Software & Subscriptions"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "Adobe CC annual"}],
    },
    {
        "Id": "109",
        "TxnDate": "2026-04-15",
        "TotalAmt": 8500.00,
        "EntityRef": {"name": "United States Treasury"},
        "AccountRef": {"name": "Estimated Tax Payments"},
        "PaymentType": "Check",
        "Line": [{"Description": "Q1 2026 federal estimated tax (Form 1040-ES)"}],
    },
    {
        "Id": "108",
        "TxnDate": "2026-03-05",
        "TotalAmt": 87.50,
        "EntityRef": {"name": "Uber for Business"},
        "AccountRef": {"name": "Travel"},
        "PaymentType": "CreditCard",
        "Line": [{"Description": "Client transportation"}],
    },
]

# Demo invoices
DEMO_INVOICES = [
    {
        "Id": "201",
        "DocNumber": "1042",
        "TxnDate": "2026-03-01",
        "DueDate": "2026-03-31",
        "CustomerRef": {"name": "TechStart Inc", "value": "1"},
        "TotalAmt": 15000.00,
        "Balance": 15000.00,
        "Line": [{"Description": "Q1 Consulting Services", "Amount": 15000.00}],
    },
    {
        "Id": "202",
        "DocNumber": "1043",
        "TxnDate": "2026-03-05",
        "DueDate": "2026-04-04",
        "CustomerRef": {"name": "Sunrise Healthcare", "value": "4"},
        "TotalAmt": 22500.00,
        "Balance": 22500.00,
        "Line": [{"Description": "Software implementation", "Amount": 22500.00}],
    },
    {
        "Id": "203",
        "DocNumber": "1044",
        "TxnDate": "2026-03-10",
        "DueDate": "2026-04-09",
        "CustomerRef": {"name": "Green Valley Farms", "value": "2"},
        "TotalAmt": 7500.00,
        "Balance": 7500.00,
        "Line": [{"Description": "Website redesign", "Amount": 7500.00}],
    },
    {
        "Id": "204",
        "DocNumber": "1041",
        "TxnDate": "2026-02-15",
        "DueDate": "2026-03-15",
        "CustomerRef": {"name": "Metro Legal Services", "value": "3"},
        "TotalAmt": 12000.00,
        "Balance": 0,
        "Line": [{"Description": "IT consulting", "Amount": 12000.00}],
    },
    {
        "Id": "205",
        "DocNumber": "1045",
        "TxnDate": "2026-03-20",
        "DueDate": "2026-04-19",
        "CustomerRef": {"name": "Blue Ocean Media", "value": "5"},
        "TotalAmt": 4200.00,
        "Balance": 4200.00,
        "Line": [{"Description": "Marketing automation setup", "Amount": 4200.00}],
    },
]

# Demo P&L data (for reports)
DEMO_PROFIT_LOSS = {
    "Header": {
        "ReportName": "ProfitAndLoss",
        "StartPeriod": "2026-01-01",
        "EndPeriod": "2026-03-28",
        "Currency": "USD",
    },
    "Rows": {
        "Row": [
            {
                "group": "Income",
                "Summary": {"ColData": [{"value": "Income"}, {"value": "187500.00"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Consulting Revenue"},
                                {"value": "145000.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "Software Revenue"},
                                {"value": "42500.00"},
                            ]
                        },
                    ]
                },
            },
            {
                "group": "COGS",
                "Summary": {
                    "ColData": [{"value": "Cost of Goods Sold"}, {"value": "0.00"}]
                },
            },
            {
                "group": "GrossProfit",
                "Summary": {
                    "ColData": [{"value": "Gross Profit"}, {"value": "187500.00"}]
                },
            },
            {
                "group": "Expenses",
                "Summary": {"ColData": [{"value": "Expenses"}, {"value": "48750.00"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Software & Subscriptions"},
                                {"value": "12500.00"},
                            ]
                        },
                        {"ColData": [{"value": "Rent"}, {"value": "13500.00"}]},
                        {"ColData": [{"value": "Travel"}, {"value": "8750.00"}]},
                        {
                            "ColData": [
                                {"value": "Office Supplies"},
                                {"value": "2500.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "Professional Services"},
                                {"value": "7500.00"},
                            ]
                        },
                        {"ColData": [{"value": "Advertising"}, {"value": "4000.00"}]},
                    ]
                },
            },
            {
                "group": "NetIncome",
                "Summary": {
                    "ColData": [{"value": "Net Income"}, {"value": "138750.00"}]
                },
            },
        ]
    },
}

# Demo Balance Sheet
DEMO_BALANCE_SHEET = {
    "Header": {
        "ReportName": "BalanceSheet",
        "StartPeriod": "2026-03-28",
        "EndPeriod": "2026-03-28",
        "Currency": "USD",
    },
    "Rows": {
        "Row": [
            {
                "group": "Assets",
                "Summary": {"ColData": [{"value": "ASSETS"}, {"value": "221723.84"}]},
                "Rows": {
                    "Row": [
                        {
                            "group": "CurrentAssets",
                            "Summary": {
                                "ColData": [
                                    {"value": "Current Assets"},
                                    {"value": "221723.84"},
                                ]
                            },
                            "Rows": {
                                "Row": [
                                    {
                                        "ColData": [
                                            {"value": "Checking"},
                                            {"value": "47523.84"},
                                        ]
                                    },
                                    {
                                        "ColData": [
                                            {"value": "Savings"},
                                            {"value": "125000.00"},
                                        ]
                                    },
                                    {
                                        "ColData": [
                                            {"value": "Accounts Receivable"},
                                            {"value": "49200.00"},
                                        ]
                                    },
                                ]
                            },
                        }
                    ]
                },
            },
            {
                "group": "Liabilities",
                "Summary": {
                    "ColData": [{"value": "LIABILITIES"}, {"value": "5097.28"}]
                },
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Accounts Payable"},
                                {"value": "5097.28"},
                            ]
                        }
                    ]
                },
            },
            {
                "group": "Equity",
                "Summary": {"ColData": [{"value": "EQUITY"}, {"value": "216626.56"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Owner's Equity"},
                                {"value": "77876.56"},
                            ]
                        },
                        {"ColData": [{"value": "Net Income"}, {"value": "138750.00"}]},
                    ]
                },
            },
        ]
    },
}

# Demo bills (A/P side, so aging/vendor tools have data)
DEMO_BILLS = [
    {
        "Id": "301",
        "TxnDate": "2026-03-01",
        "DueDate": "2026-03-31",
        "VendorRef": {"name": "Amazon Web Services", "value": "1"},
        "TotalAmt": 2847.50,
        "Balance": 2847.50,
        "Line": [
            {
                "Amount": 2847.50,
                "DetailType": "AccountBasedExpenseLineDetail",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"name": "Software & Subscriptions"}
                },
            }
        ],
    },
    {
        "Id": "302",
        "TxnDate": "2026-03-10",
        "DueDate": "2026-04-09",
        "VendorRef": {"name": "WeWork", "value": "3"},
        "TotalAmt": 1500.00,
        "Balance": 1500.00,
        "Line": [
            {
                "Amount": 1500.00,
                "DetailType": "AccountBasedExpenseLineDetail",
                "AccountBasedExpenseLineDetail": {"AccountRef": {"name": "Rent"}},
            }
        ],
    },
]

# Entity -> demo rows for the data-layer fallback below
_DEMO_QUERY_DATA = {
    "CompanyInfo": [DEMO_COMPANY],
    "Vendor": DEMO_VENDORS,
    "Customer": DEMO_CUSTOMERS,
    "Account": DEMO_ACCOUNTS,
    "Purchase": DEMO_TRANSACTIONS,
    "Invoice": DEMO_INVOICES,
    "Bill": DEMO_BILLS,
}

# Demo aging reports (QBO AgedReceivables/AgedPayables row shape)
DEMO_AGED_RECEIVABLES = {
    "Header": {"ReportName": "AgedReceivables"},
    "Rows": {
        "Row": [
            {
                "Header": {"ColData": [{"value": "Current"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Blue Ocean Media (Inv #1045)"},
                                {"value": "4200.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total Current"}, {"value": "4200.00"}]
                },
            },
            {
                "Header": {"ColData": [{"value": "31 - 60 days overdue"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Green Valley Farms (Inv #1044)"},
                                {"value": "7500.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total 31 - 60"}, {"value": "7500.00"}]
                },
            },
            {
                "Header": {"ColData": [{"value": "61 - 90 days overdue"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "TechStart Inc (Inv #1042)"},
                                {"value": "15000.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "Sunrise Healthcare (Inv #1043)"},
                                {"value": "22500.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total 61 - 90"}, {"value": "37500.00"}]
                },
            },
            {
                "Summary": {
                    "ColData": [{"value": "TOTAL RECEIVABLES"}, {"value": "49200.00"}]
                }
            },
        ]
    },
}
DEMO_AGED_PAYABLES = {
    "Header": {"ReportName": "AgedPayables"},
    "Rows": {
        "Row": [
            {
                "Header": {"ColData": [{"value": "Current"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "Amazon Web Services"},
                                {"value": "2847.50"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "Adobe Creative Cloud"},
                                {"value": "599.88"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total Current"}, {"value": "3447.38"}]
                },
            },
            {
                "Header": {"ColData": [{"value": "1 - 30 days overdue"}]},
                "Rows": {
                    "Row": [
                        {"ColData": [{"value": "WeWork"}, {"value": "1500.00"}]},
                        {
                            "ColData": [
                                {"value": "Zoom Communications"},
                                {"value": "149.90"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total 1 - 30"}, {"value": "1649.90"}]
                },
            },
            {
                "Summary": {
                    "ColData": [{"value": "TOTAL PAYABLES"}, {"value": "5097.28"}]
                }
            },
        ]
    },
}

# Demo Trial Balance (balances tie to DEMO_ACCOUNTS / DEMO_PROFIT_LOSS)
DEMO_TRIAL_BALANCE = {
    "Header": {
        "ReportName": "TrialBalance",
        "StartPeriod": "2026-01-01",
        "EndPeriod": "2026-06-30",
    },
    "Rows": {
        "Row": [
            {"ColData": [{"value": "Checking"}, {"value": "47523.84"}, {"value": ""}]},
            {"ColData": [{"value": "Savings"}, {"value": "125000.00"}, {"value": ""}]},
            {
                "ColData": [
                    {"value": "Accounts Receivable"},
                    {"value": "49200.00"},
                    {"value": ""},
                ]
            },
            {
                "ColData": [
                    {"value": "Accounts Payable"},
                    {"value": ""},
                    {"value": "5097.28"},
                ]
            },
            {
                "ColData": [
                    {"value": "Owner's Equity"},
                    {"value": ""},
                    {"value": "77876.56"},
                ]
            },
            {
                "ColData": [
                    {"value": "Consulting Revenue"},
                    {"value": ""},
                    {"value": "145000.00"},
                ]
            },
            {
                "ColData": [
                    {"value": "Software Revenue"},
                    {"value": ""},
                    {"value": "42500.00"},
                ]
            },
            {
                "ColData": [
                    {"value": "Software & Subscriptions"},
                    {"value": "12500.00"},
                    {"value": ""},
                ]
            },
            {"ColData": [{"value": "Rent"}, {"value": "13500.00"}, {"value": ""}]},
            {"ColData": [{"value": "Travel"}, {"value": "8750.00"}, {"value": ""}]},
            {
                "ColData": [
                    {"value": "Office Supplies"},
                    {"value": "2500.00"},
                    {"value": ""},
                ]
            },
            {
                "ColData": [
                    {"value": "Professional Services"},
                    {"value": "7500.00"},
                    {"value": ""},
                ]
            },
            {
                "ColData": [
                    {"value": "Advertising"},
                    {"value": "4000.00"},
                    {"value": ""},
                ]
            },
            {
                "Summary": {
                    "ColData": [
                        {"value": "TOTAL"},
                        {"value": "270473.84"},
                        {"value": "270473.84"},
                    ]
                }
            },
        ]
    },
}

# Demo General Ledger (entries tie to DEMO_TRANSACTIONS / DEMO_INVOICES)
DEMO_GENERAL_LEDGER = {
    "Header": {
        "ReportName": "GeneralLedger",
        "StartPeriod": "2026-01-01",
        "EndPeriod": "2026-06-30",
    },
    "Rows": {
        "Row": [
            {
                "Header": {"ColData": [{"value": "Checking"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "2026-02-15"},
                                {"value": "Payment — Metro Legal Services #1041"},
                                {"value": "12000.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "2026-03-22"},
                                {"value": "Check — WeWork March coworking"},
                                {"value": "-1500.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total Checking"}, {"value": "10500.00"}]
                },
            },
            {
                "Header": {"ColData": [{"value": "Software & Subscriptions"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "2026-03-10"},
                                {"value": "Adobe Creative Cloud annual"},
                                {"value": "599.88"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "2026-03-20"},
                                {"value": "AWS monthly hosting"},
                                {"value": "847.50"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "2026-03-25"},
                                {"value": "Zoom Pro annual"},
                                {"value": "149.90"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [
                        {"value": "Total Software & Subscriptions"},
                        {"value": "1597.28"},
                    ]
                },
            },
            {
                "Header": {"ColData": [{"value": "Owner's Equity"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "2026-02-01"},
                                {"value": "Owner contribution"},
                                {"value": "10000.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "2026-05-15"},
                                {"value": "Owner draw"},
                                {"value": "-6000.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [{"value": "Total Owner's Equity"}, {"value": "4000.00"}]
                },
            },
            {
                "Header": {"ColData": [{"value": "Consulting Revenue"}]},
                "Rows": {
                    "Row": [
                        {
                            "ColData": [
                                {"value": "2026-03-01"},
                                {"value": "Invoice #1042 — TechStart Inc"},
                                {"value": "15000.00"},
                            ]
                        },
                        {
                            "ColData": [
                                {"value": "2026-03-05"},
                                {"value": "Invoice #1043 — Sunrise Healthcare"},
                                {"value": "22500.00"},
                            ]
                        },
                    ]
                },
                "Summary": {
                    "ColData": [
                        {"value": "Total Consulting Revenue"},
                        {"value": "37500.00"},
                    ]
                },
            },
        ]
    },
}

_DEMO_REPORTS = {
    "ProfitAndLoss": DEMO_PROFIT_LOSS,
    "BalanceSheet": DEMO_BALANCE_SHEET,
    "AgedReceivables": DEMO_AGED_RECEIVABLES,
    "AgedPayables": DEMO_AGED_PAYABLES,
    "TrialBalance": DEMO_TRIAL_BALANCE,
    "GeneralLedger": DEMO_GENERAL_LEDGER,
}


def _demo_response(
    method: str, endpoint: str, params: dict = None, json_body: dict = None
) -> dict:
    """Data-layer demo fallback: serve mock QBO responses so every tool works
    in demo mode, not just the ones with a hand-written demo branch (those
    short-circuit before reaching qb_request). WHERE clauses are ignored —
    each entity returns its full sample set.
    """
    import re as _re

    if endpoint == "query":
        m = _re.search(r"FROM (\w+)", (params or {}).get("query", ""))
        entity = m.group(1) if m else ""
        return {
            "QueryResponse": (
                {entity: _DEMO_QUERY_DATA[entity]} if entity in _DEMO_QUERY_DATA else {}
            )
        }

    if endpoint == "preferences":
        return {
            "Preferences": {
                "TaxPrefs": {"PartnerTaxEnabled": True},
                "CurrencyPrefs": {
                    "MultiCurrencyEnabled": False,
                    "HomeCurrency": {"value": "USD"},
                },
            }
        }

    if endpoint.startswith("reports/"):
        name = endpoint.split("/", 1)[1]
        report = _DEMO_REPORTS.get(name)
        if not report:
            return {
                "Header": {"ReportName": name, "Currency": "USD"},
                "Rows": {"Row": []},
            }
        # Prior-period requests get deterministically scaled values (x0.85)
        # so comparative tools demo meaningfully instead of showing 0 deltas.
        from datetime import date as _date

        req_year = str((params or {}).get("start_date", ""))[:4]
        if req_year.isdigit() and int(req_year) < _date.today().year:
            import copy as _copy

            def _scale(node):
                if isinstance(node, dict):
                    if "value" in node and isinstance(node.get("value"), str):
                        try:
                            node["value"] = f"{float(node['value']) * 0.85:.2f}"
                        except ValueError:
                            pass
                    for v in node.values():
                        _scale(v)
                elif isinstance(node, list):
                    for v in node:
                        _scale(v)

            report = _copy.deepcopy(report)
            _scale(report.get("Rows", {}))
        return report

    entity = endpoint.split("/")[0].split("?")[0]
    entity_key = entity[:1].upper() + entity[1:]
    if method == "GET":  # entity read
        rows = _DEMO_QUERY_DATA.get(entity_key) or [{"Id": "9999"}]
        return {entity_key: rows[0]}

    # Writes: echo the payload back with demo identifiers
    return {entity_key: {**(json_body or {}), "Id": "9999", "DocNumber": "DEMO-9999"}}


if _DEMO_MODE:
    logger.info("🎭 Running in DEMO MODE — returning mock data for all tools")


# ---------------------------------------------------------------------------
# Auth & HTTP helpers
# ---------------------------------------------------------------------------
# Hosted-token stampede guard (user incident: a parallel bulk-recode batch sent
# one broker POST per tool call from the same Fly machine; the broker's per-IP
# rate limit 429'd ~1 in 10 and the failure surfaced as "connection expired").
# A short shared cache per license + a single-flight lock means a burst costs
# ONE broker call per license per minute per machine. In-memory only — tokens
# never touch disk here.
_HOSTED_TOKEN_CACHE: dict = {}  # license_key -> (fetched_monotonic, companies)
_HOSTED_TOKEN_LOCKS: dict = {}  # license_key -> asyncio.Lock
_HOSTED_TOKEN_TTL = 60.0  # seconds; broker-side rotations propagate fast


def _hosted_token_lock(license_key: str) -> "asyncio.Lock":
    import asyncio as _asyncio

    lock = _HOSTED_TOKEN_LOCKS.get(license_key)
    if lock is None:
        lock = _HOSTED_TOKEN_LOCKS[license_key] = _asyncio.Lock()
    return lock


def _hosted_cache_get(license_key: str):
    import time as _time

    hit = _HOSTED_TOKEN_CACHE.get(license_key)
    if hit and (_time.monotonic() - hit[0]) < _HOSTED_TOKEN_TTL:
        return hit[1]
    return None


def _hosted_cache_put(license_key: str, companies: list) -> None:
    import time as _time

    _HOSTED_TOKEN_CACHE[license_key] = (_time.monotonic(), companies)
    if len(_HOSTED_TOKEN_CACHE) > 2048:  # runaway guard
        _HOSTED_TOKEN_CACHE.pop(next(iter(_HOSTED_TOKEN_CACHE)))


def _adopt_companies(ctx, companies: list) -> str | None:
    """Point ctx at its realm's tokens from a companies payload; returns the
    access token, or None if the active realm isn't in the payload."""
    ctx.hosted_companies = companies
    ctx.hosted_loaded = True
    for company in companies:
        if company["realmId"] == ctx.realm_id:
            ctx.access_token = company["accessToken"]
            ctx.refresh_token = company["refreshToken"]
            ctx.token_expiry = _parse_token_expiry(company.get("expiresAt"))
            return ctx.access_token
    return None


async def get_access_token() -> str:
    ctx = get_ctx()

    # Return cached token if still valid
    if (
        ctx.access_token
        and ctx.token_expiry
        and _utcnow() < _as_aware_utc(ctx.token_expiry)
    ):
        return ctx.access_token

    # Hosted mode: fetch fresh tokens from AccountingQB API (lazily on first
    # use — nothing is fetched at import time)
    if ctx.hosted_mode:
        import asyncio as _asyncio

        logger.debug("Refreshing access token via AccountingQB API...")
        lic = ctx.license_key or LICENSE_KEY

        # Shared cache first: a parallel batch on this machine reuses the
        # minute-fresh companies payload instead of stampeding the broker.
        cached = _hosted_cache_get(lic)
        if cached and ctx.realm_id:
            tok = _adopt_companies(ctx, cached)
            if tok:
                return tok

        no_companies_connected = False
        rate_limited = False
        async with _hosted_token_lock(lic):
            # Double-check under the lock — the winner of a stampede fills the
            # cache for everyone queued behind it.
            cached = _hosted_cache_get(lic)
            if cached and ctx.realm_id:
                tok = _adopt_companies(ctx, cached)
                if tok:
                    return tok
            # Two attempts: a single transient broker hiccup must not surface as
            # "connection expired, please reconnect" (user-reported: long batches
            # failed intermittently, then worked on plain retry). A 429 waits out
            # the broker's Retry-After (capped) before the second attempt.
            for attempt in (1, 2):
                try:
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        resp = await client.post(
                            f"{QB_API_URL}/api/oauth/token",
                            json={
                                "licenseKey": lic,
                                "realmId": ctx.realm_id or None,
                            },
                        )
                        if resp.status_code == 200:
                            rate_limited = False
                            data = resp.json()
                            companies = data.get("companies", [])
                            if companies:
                                if not ctx.realm_id:
                                    if (
                                        getattr(ctx, "realm_lookup_failed", False)
                                        and len(companies) > 1
                                    ):
                                        # The active-company lookup FAILED (vs. no
                                        # default set). With several companies,
                                        # silently using the first risks running
                                        # against the wrong books — refuse instead.
                                        raise RuntimeError(
                                            "Temporary hiccup resolving your active "
                                            "company — nothing was run against the "
                                            "wrong company. Please retry in a few "
                                            "seconds; your company selection is safe."
                                        )
                                    # First use: default to the first connected company
                                    ctx.realm_id = companies[0]["realmId"]
                                if ctx.persist_tokens:
                                    _save_hosted_tokens(companies)
                                _hosted_cache_put(lic, companies)
                                tok = _adopt_companies(ctx, companies)
                                if tok:
                                    return tok
                            else:
                                # Broker reachable, license valid, nothing connected
                                ctx.hosted_loaded = True
                                no_companies_connected = True
                        elif resp.status_code == 404:
                            ctx.hosted_loaded = True
                            no_companies_connected = True
                        elif resp.status_code == 429:
                            # Not an auth problem — the broker is shedding load.
                            # Honor Retry-After (capped) and try once more.
                            rate_limited = True
                            if attempt == 1:
                                try:
                                    wait = float(resp.headers.get("Retry-After", "1"))
                                except ValueError:
                                    wait = 1.0
                                await _asyncio.sleep(min(max(wait, 0.5), 3.0))
                        if not no_companies_connected:
                            raise ValueError(
                                "Could not refresh token from AccountingQB API"
                            )
                    break
                except RuntimeError:
                    raise  # the wrong-company refusal above — never retried away
                except Exception as e:
                    logger.warning(
                        f"Hosted token refresh failed (attempt {attempt}/2): {e}"
                    )
                    if attempt == 2:
                        # Offline resilience: fall back to cached hosted tokens,
                        # then to local refresh if we have credentials
                        if not ctx.hosted_companies:
                            _load_hosted_tokens(ctx)
                else:
                    break
        if no_companies_connected:
            raise RuntimeError(_NO_COMPANY_CONNECTED_MSG)
        if rate_limited and not ctx.refresh_token:
            # Both attempts were 429s. Saying "connection expired" here sent
            # users to reconnect a perfectly healthy connection — tell the truth.
            raise RuntimeError(
                "AccountingQB is briefly rate-limited (too many parallel "
                "requests). Your QuickBooks connection is fine — retry this "
                "call in a few seconds."
            )

    # Local mode: refresh directly with Intuit
    if not QB_CLIENT_ID or not QB_CLIENT_SECRET or not ctx.refresh_token:
        if ctx.hosted_mode:
            raise ValueError(
                "QuickBooks connection expired. Please reconnect at accountingqb.com"
            )
        raise ValueError(
            "QuickBooks credentials not configured. Set QB_CLIENT_ID, "
            "QB_CLIENT_SECRET, and QB_REFRESH_TOKEN environment variables."
        )

    logger.debug("Refreshing access token directly with Intuit...")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            AUTH_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": ctx.refresh_token,
                "client_id": QB_CLIENT_ID,
                "client_secret": QB_CLIENT_SECRET,
            },
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()

    ctx.access_token = data["access_token"]
    ctx.token_expiry = _utcnow() + timedelta(seconds=data.get("expires_in", 3600) - 60)
    new_refresh = data.get("refresh_token")
    if new_refresh and new_refresh != ctx.refresh_token:
        ctx.refresh_token = new_refresh
        if ctx.persist_tokens:
            os.environ["QB_REFRESH_TOKEN"] = new_refresh
            _save_token(new_refresh)
            logger.info("Refresh token rotated and saved (encrypted)")
    return ctx.access_token


def _raise_qb_fault(resp: httpx.Response) -> None:
    """Translate a QBO Fault payload into a friendly RuntimeError.

    Returns silently when the body isn't a recognizable QuickBooks Fault so
    the caller can fall back to raise_for_status().
    """
    try:
        fault = resp.json().get("Fault") or {}
        errors = fault.get("Error") or []
        first = errors[0]
        code = str(first.get("code", "")).strip()
        message = (first.get("Message") or "").strip()
        detail = (first.get("Detail") or "").strip()
    except Exception:
        return
    friendly = f"QuickBooks error {code}: {message} — {detail}"
    detail_upper = detail.upper()
    if code == "6480":
        # Feed-matched transaction: the API cannot unlink it — only the QBO
        # Banking UI can. Eight consecutive dead-end deletes before the cause
        # was clear (user-reported); say the fix up front.
        friendly += (
            " — This transaction is matched to a downloaded bank-feed item and "
            "cannot be deleted or voided through the API. In QuickBooks: "
            "Banking → the account → Categorized → Undo, then Exclude the feed "
            "item. If this is one of a duplicate pair, undo the one added most "
            "recently (compare MetaData.CreateTime via qb_transaction_detail)."
        )
    if code == "6000" and ("GST" in detail_upper or "HST" in detail_upper):
        friendly += (
            " Every line on this transaction needs a sales tax code. "
            "Use qb_list_tax_codes to see this company's codes, then pass "
            "tax_code to the create tool."
        )
    raise RuntimeError(friendly)


async def qb_request(
    method: str, endpoint: str, params: dict = None, json_body: dict = None
) -> dict:
    if _demo_active():
        return _demo_response(method, endpoint, params, json_body)
    _check_rate_limit()
    ctx = get_ctx()
    token = await get_access_token()
    if QB_REPORTS_V2_TEST and endpoint.startswith("reports/"):
        params = {**(params or {}), "_testing_migration": "true"}
    url = f"{BASE_URL}/v3/company/{ctx.realm_id}/{endpoint}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.request(
            method, url, params=params, json=json_body, headers=headers
        )
        if resp.status_code == 401:
            logger.warning("Got 401 — refreshing access token")
            ctx.access_token = None
            token = await get_access_token()
            headers["Authorization"] = f"Bearer {token}"
            resp = await client.request(
                method, url, params=params, json=json_body, headers=headers
            )
        if resp.status_code == 429:
            logger.warning("QuickBooks API rate limit hit (429)")
            raise RuntimeError(
                "QuickBooks API rate limit reached. Please wait a moment and try again."
            )
        if resp.status_code >= 400:
            _raise_qb_fault(resp)
        resp.raise_for_status()
        return resp.json()


async def qb_query(query: str) -> dict:
    return await qb_request("GET", "query", params={"query": query})


async def qb_query_all(
    query: str, *, page_size: int = 1000, max_records: int = 40_000
) -> dict:
    """Run a QBO query and page through EVERY matching row.

    QuickBooks returns at most 1000 rows per response and paginates with a
    1-based STARTPOSITION cursor; a bare ``MAXRESULTS N`` silently truncates
    a large book, so any tool that totals or reconciles across all rows must
    page or it will understate. This strips whatever trailing
    STARTPOSITION/MAXRESULTS the caller wrote, walks all pages, and merges the
    entity arrays into one ``{"QueryResponse": {<Entity>: [...]}}`` with the
    same shape ``qb_query`` returns. ``max_records`` is a runaway guard.

    Use ``qb_query`` (not this) for deliberately bounded reads: ``MAXRESULTS 1``
    lookups, ``ORDERBY ... DESC`` recent-N previews, and user-controlled
    ``max_results`` limits."""
    import re as _re

    tail = _re.compile(
        r"\s+(?:STARTPOSITION\s+\d+|MAXRESULTS\s+\d+)\s*$", _re.IGNORECASE
    )
    base = query.rstrip()
    while True:
        stripped = tail.sub("", base).rstrip()
        if stripped == base:
            break
        base = stripped
    page_size = max(1, min(page_size, 1000))
    merged: dict = {}
    meta: dict = {}
    pos = 1
    while True:
        resp = await qb_query(f"{base} STARTPOSITION {pos} MAXRESULTS {page_size}")
        qr = (resp or {}).get("QueryResponse", {}) or {}
        page_rows = 0
        for key, val in qr.items():
            if isinstance(val, list):
                merged.setdefault(key, []).extend(val)
                page_rows = max(page_rows, len(val))
            elif key not in meta:
                meta[key] = val
        total = sum(len(v) for v in merged.values())
        if page_rows < page_size or total >= max_records:
            break
        pos += page_size
    return {"QueryResponse": {**meta, **merged}}


async def qb_read(entity: str, entity_id: str) -> dict:
    # QBO resource paths are lowercase; "JournalEntry/1" returns a 400.
    return await qb_request("GET", f"{entity.lower()}/{entity_id}")


def _line_class_name(line: dict) -> str:
    """Class name tagged on a transaction line, from whichever line-detail type
    carries the ClassRef (AccountBasedExpenseLineDetail, JournalEntryLineDetail,
    SalesItemLineDetail, ItemBasedExpenseLineDetail, DepositLineDetail). Empty
    string when the line has no class. QBO carries class per LINE, so this is the
    only place it lives on most transactions."""
    dt = line.get("DetailType")
    detail = line.get(dt) if dt else None
    if isinstance(detail, dict):
        return (detail.get("ClassRef") or {}).get("name", "") or ""
    return ""


def _txn_vendor_name(txn: dict) -> str:
    """Counterparty name on a transaction, across entity types. Bills/bill
    payments/vendor credits use VendorRef; purchases/deposits use EntityRef;
    invoices/sales receipts use CustomerRef. Reading only EntityRef (the old bug)
    showed '(no vendor)' on every Bill."""
    for ref in ("EntityRef", "VendorRef", "CustomerRef"):
        name = (txn.get(ref) or {}).get("name", "")
        if name:
            return name
    return ""


async def _duplicate_guard(
    entity: str,
    txn_date: Optional[str],
    total: float,
    allow_duplicate: bool,
    *,
    extra_where: str = "",
) -> Optional[str]:
    """Refuse a create when a same-day, same-amount transaction already exists
    (user-reported: several accidental duplicates would have been prevented by
    exactly this check). Returns a refusal message, or None to proceed.

    allow_duplicate=True skips the check (legitimate same-day duplicates
    exist). The check itself fails OPEN on query errors — a broken guard must
    never block real bookkeeping."""
    if allow_duplicate:
        return None
    day = txn_date or _utcnow().date().isoformat()
    where = f"TxnDate = '{day}' AND TotalAmt = '{total:.2f}'"
    if extra_where:
        where += f" AND {extra_where}"
    try:
        res = await qb_query(
            f"SELECT Id, DocNumber, TotalAmt FROM {entity} WHERE {where} MAXRESULTS 5"
        )
        hits = res.get("QueryResponse", {}).get(entity, [])
    except Exception:
        return None  # fail open — never block a create on a guard error
    if not hits:
        return None
    listed = ", ".join(
        f"#{h.get('DocNumber') or h.get('Id')} (ID {h.get('Id')})" for h in hits
    )
    return (
        f"⚠️ Possible duplicate — {len(hits)} existing {entity}(s) on {day} "
        f"for {fmt(total)}: {listed}. Nothing was created. If this new one is "
        "intentional, re-run with allow_duplicate=True; otherwise use "
        "qb_transaction_detail to inspect the existing transaction."
    )


async def _resolve_name_entity(kind: str, name: str):
    """Resolve a Customer/Vendor/Employee by display name for line-level
    Entity refs (journal-entry and deposit lines). Returns (ref_dict, error):
    ref_dict = {"value": id, "name": display}. Exact DisplayName match
    preferred; ambiguity is refused with candidates, never guessed."""
    safe = _sanitize_input(name, kind.lower())
    res = await qb_query(
        f"SELECT * FROM {kind} WHERE DisplayName LIKE '%{_q_escape(safe)}%' MAXRESULTS 10"
    )
    hits = res.get("QueryResponse", {}).get(kind, [])
    exact = [h for h in hits if h.get("DisplayName") == name]
    if exact:
        hits = exact
    if not hits:
        return None, f"{kind} '{name}' not found."
    if len(hits) > 1:
        names = ", ".join(h.get("DisplayName", "?") for h in hits)
        return None, f"Multiple {kind}s match '{name}': {names}. Use the exact name."
    return {"value": hits[0]["Id"], "name": hits[0].get("DisplayName", name)}, None


def _account_ambiguity_msg(name: str, hits: list) -> str:
    listed = ", ".join(
        f"{a.get('Name')} (ID:{a.get('Id')}, {a.get('AccountType')})" for a in hits[:10]
    )
    more = "" if len(hits) <= 10 else f" (+{len(hits) - 10} more)"
    return (
        f"Multiple accounts match '{name}': {listed}{more}. Please be more "
        "specific — use the exact account name or the account ID."
    )


async def _resolve_account(acct_name: str, *, account_type: str = ""):
    """Resolve an Account by name — safely, never silently guessing.

    Returns ``(account_dict, None)`` on a single confident match, or
    ``(None, error_message)`` when nothing matches or the name is ambiguous.
    Resolution order: exact ``Name``, then exact ``FullyQualifiedName`` (for
    "Parent:Child"), then a ``LIKE`` fallback on the leaf name that REFUSES to
    pick when it matches more than one account. This is the fix for the
    silent-wrong-account bug where "Services" matched "Legal & accounting
    services" and posted revenue into an expense account. Pass ``account_type``
    to constrain the search (e.g. "Expense")."""
    name = (acct_name or "").strip()
    if not name:
        return None, "No account name was provided."
    esc = lambda s: s.replace("'", "\\'")
    tclause = f" AND AccountType = '{esc(account_type)}'" if account_type else ""

    async def _q(where):
        # Active IN (true, false): QBO hides inactive accounts by default,
        # which made a deleted account's residual activity unauditable — it
        # couldn't be resolved even by exact name (user regression, v3.29.0).
        # Callers surface Active=false loudly (e.g. "⚠️ DELETED/INACTIVE").
        r = await qb_query(
            f"SELECT * FROM Account WHERE {where}{tclause} "
            f"AND Active IN (true, false) MAXRESULTS 25"
        )
        return r.get("QueryResponse", {}).get("Account", [])

    # Exact matches are unambiguous intent — take a unique one immediately.
    for field in ("Name", "FullyQualifiedName"):
        hits = await _q(f"{field} = '{esc(name)}'")
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, _account_ambiguity_msg(name, hits)

    # LIKE fallback on the leaf name — but refuse to guess between many.
    leaf = name.rsplit(":", 1)[-1]
    hits = await _q(f"Name LIKE '%{esc(leaf)}%'")
    if not hits:
        return None, (
            f"Account '{name}' not found. Use qb_list_accounts to see "
            "available accounts, or pass the exact name / account ID."
        )
    if len(hits) == 1:
        return hits[0], None
    # A single case-insensitive exact leaf match wins over partial matches.
    exact = [a for a in hits if (a.get("Name") or "").lower() == leaf.lower()]
    if len(exact) == 1:
        return exact[0], None
    return None, _account_ambiguity_msg(name, hits)


def fmt(amount) -> str:
    if amount is None:
        return "$0.00"
    return f"${float(amount):,.2f}"


def fmt_signed(amount) -> str:
    """Accounting convention: negatives in parentheses, None as em dash."""
    if amount is None:
        return "—"
    v = float(amount)
    return f"(${abs(v):,.2f})" if v < 0 else f"${v:,.2f}"


def _parse_report_rows(rows, lines, indent=0):
    """Recursively parse QuickBooks report row structure."""
    for section in rows:
        header_data = section.get("Header", {})
        if header_data:
            cols = header_data.get("ColData", [])
            if cols:
                prefix = "###" if indent == 0 else "####"
                lines.append(f"\n{prefix} {cols[0].get('value', '')}")

        # Handle rows with ColData directly (leaf rows)
        col_data = section.get("ColData", [])
        if len(col_data) >= 2:
            rname = col_data[0].get("value", "")
            amount = col_data[-1].get("value", "0")
            pad = "  " * (indent + 1)
            try:
                lines.append(f"{pad}{rname}: {fmt(float(amount))}")
            except (ValueError, TypeError):
                lines.append(f"{pad}{rname}: {amount}")

        # Recurse into nested rows
        nested = section.get("Rows", {}).get("Row", [])
        if nested:
            _parse_report_rows(nested, lines, indent + 1)

        summary = section.get("Summary", {})
        if summary:
            cols = summary.get("ColData", [])
            if len(cols) >= 2:
                try:
                    lines.append(
                        f"**{cols[0].get('value', '')}: {fmt(float(cols[-1].get('value', '0')))}**"
                    )
                except (ValueError, TypeError):
                    lines.append(
                        f"**{cols[0].get('value', '')}: {cols[-1].get('value', '')}**"
                    )


def _fmt_report_cells(vals, ncols, bold=False):
    """Pad/truncate a report row to ncols and render as a markdown table row."""
    out = [str(v).replace("|", "\\|") for v in vals]
    out = (out + [""] * ncols)[:ncols]
    if bold:
        out = [f"**{v}**" if v else "" for v in out]
    return "| " + " | ".join(out) + " |"


# QuickBooks often returns report money columns (Debit/Credit/Amount/Balance)
# with a BLANK ColTitle — only a ColKey in MetaData identifies them. Rendering
# the title alone drops their header to "—"; worse, callers can't tell an amount
# column apart. Map the known ColKeys to human labels so every money column is
# named even when QBO omits the title.
_REPORT_COLKEY_LABELS = {
    "tx_date": "Date",
    "txn_type": "Type",
    "doc_num": "Num",
    "name": "Name",
    "klass_name": "Class",
    "memo": "Memo",
    "split_acc": "Split",
    "account_name": "Account",
    "subt_nat_amount": "Amount",
    "subt_nat_home_amount": "Amount",
    "debt_amt": "Debit",
    "credit_amt": "Credit",
    "rbal_nat_amount": "Balance",
}


def _report_col_label(col: dict) -> str:
    """Header label for one report column: its ColTitle if present, else a
    human name derived from the ColKey in MetaData (money columns often ship
    with a blank title), else the ColType, else a dash."""
    title = (col.get("ColTitle") or "").strip()
    if title:
        return title
    ck = next(
        (
            m.get("Value", "")
            for m in col.get("MetaData", [])
            if m.get("Name") == "ColKey"
        ),
        "",
    )
    return _REPORT_COLKEY_LABELS.get(ck) or ck or col.get("ColType") or "—"


def _format_report_table(report, lines, max_rows=400):
    """Render a QuickBooks report as a full multi-column markdown table.

    Unlike _parse_report_rows (which keeps only the first + last column, right
    for summary statements), this preserves every column — needed for detail and
    transaction reports (ProfitAndLossDetail, TransactionList, *BalanceDetail)
    whose value is the per-line columns. Group headers and section summaries are
    bolded; leaf rows are capped at max_rows with a truncation note."""
    cols = [_report_col_label(c) for c in report.get("Columns", {}).get("Column", [])]
    n = len(cols)
    if n < 2:  # no column metadata — fall back to the summary parser
        _parse_report_rows(report.get("Rows", {}).get("Row", []), lines)
        return
    lines.append(_fmt_report_cells(cols, n))
    lines.append("|" + "|".join(["---"] * n) + "|")
    state = {"count": 0, "truncated": False}

    def walk(rows):
        for sec in rows:
            hdr = sec.get("Header", {}).get("ColData", [])
            if hdr and hdr[0].get("value", ""):
                lines.append(_fmt_report_cells([hdr[0].get("value", "")], n, bold=True))
            cd = sec.get("ColData", [])
            if cd:
                if state["count"] >= max_rows:
                    state["truncated"] = True
                else:
                    lines.append(_fmt_report_cells([c.get("value", "") for c in cd], n))
                    state["count"] += 1
            nested = sec.get("Rows", {}).get("Row", [])
            if nested:
                walk(nested)
            summ = sec.get("Summary", {}).get("ColData", [])
            if summ and any(c.get("value", "") for c in summ):
                lines.append(
                    _fmt_report_cells([c.get("value", "") for c in summ], n, bold=True)
                )

    walk(report.get("Rows", {}).get("Row", []))
    if state["truncated"]:
        lines.append(
            f"\n*Showing the first {max_rows} rows — narrow the date "
            "range or add a filter to see the rest.*"
        )


# ===================================================================
# REGION / TAX EDITION DETECTION — Canada & global tax editions
# ===================================================================
# US companies use Automated Sales Tax (QBO computes tax; never send
# GlobalTaxCalculation or inject TaxCodeRef). Canadian and other
# global-tax companies REQUIRE a TaxCodeRef on every line of sales and
# purchase documents and accept a GlobalTaxCalculation header.

_US_REGION_INFO = {
    "region": "US",
    "home_currency": "USD",
    "multicurrency": False,
    "subdivision": "",
}

_TAX_CODE_REQUIRED_MSG = (
    "This company requires a sales tax code on every line. "
    'Run qb_list_tax_codes to see available codes (e.g. "HST ON"), '
    "then pass tax_code=..."
)


async def _get_region() -> dict:
    """Detect this company's tax edition, cached per realm.

    Returns {"region": "US" | "CA" | "OTHER_GLOBAL", "home_currency": str,
    "multicurrency": bool, "subdivision": str}. "subdivision" is the
    province/state code from the company address ("ON", "TX", ...) or "".
    Cached in the connection's region_cache keyed by realm_id (switching
    companies therefore re-detects naturally). On any API error falls back
    to the US defaults so existing users are never broken.
    """
    ctx = get_ctx()
    key = ctx.realm_id or "_default"
    cached = ctx.region_cache.get(key)
    if cached:
        return cached

    if _demo_active():
        info = dict(_US_REGION_INFO)
        info["subdivision"] = DEMO_COMPANY["CompanyAddr"]["CountrySubDivisionCode"]
        ctx.region_cache[key] = info
        return info

    try:
        result = await qb_query("SELECT * FROM CompanyInfo")
        company = result.get("QueryResponse", {}).get("CompanyInfo", [{}])[0]
        country = (company.get("Country") or "").strip().upper()
    except Exception as e:
        logger.debug(f"Region detection failed (CompanyInfo): {e}")
        return dict(_US_REGION_INFO)  # do not cache failures

    addr = company.get("CompanyAddr") or company.get("LegalAddr") or {}
    subdivision = (
        (
            company.get("CountrySubDivisionCode")
            or addr.get("CountrySubDivisionCode")
            or ""
        )
        .strip()
        .upper()
    )

    info = {
        "region": "US",
        "home_currency": "",
        "multicurrency": False,
        "subdivision": subdivision,
    }
    partner_tax = None
    try:
        prefs = (await qb_request("GET", "preferences")).get("Preferences", {})
        # PartnerTaxEnabled=true means US Automated Sales Tax
        partner_tax = (prefs.get("TaxPrefs") or {}).get("PartnerTaxEnabled")
        currency = prefs.get("CurrencyPrefs") or {}
        info["multicurrency"] = bool(currency.get("MultiCurrencyEnabled"))
        info["home_currency"] = (currency.get("HomeCurrency") or {}).get("value") or ""
    except Exception as e:
        logger.debug(f"Region detection: preferences unavailable: {e}")

    if country == "US" or partner_tax is True:
        info["region"] = "US"
    elif country == "CA":
        info["region"] = "CA"
    elif country:
        info["region"] = "OTHER_GLOBAL"
    else:
        info["region"] = "US"  # indeterminate — safest default

    if not info["home_currency"]:
        info["home_currency"] = "CAD" if info["region"] == "CA" else "USD"

    ctx.region_cache[key] = info
    return info


def require_region(region: str, alternative: str):
    """Decorator factory gating a tool to one tax region (cf. require_license).

    Apply between @mcp.tool and the function definition so the check runs on
    every call, and license gating (_apply_license_gating wraps the registered
    tool.fn at import time) still stacks on top.
    """

    def decorator(func):
        tool_name = func.__name__

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            detected = (await _get_region())["region"]
            if detected != region:
                return (
                    f"⚠️ {tool_name} is a {region}-tax tool and this QuickBooks "
                    f"company is registered in {detected}. {alternative}"
                )
            return await func(*args, **kwargs)

        # Introspection marker so the region-gate invariant test can enumerate every
        # gated tool automatically (a new @require_region tool is covered without
        # touching the test). Constitution: "Never Wrong-Jurisdiction Numbers".
        wrapper.__region_gate__ = (region, alternative)
        return wrapper

    return decorator


async def _resolve_tax_code(name_or_id: str) -> tuple[str, str]:
    """Resolve a tax code Name (or bare numeric Id) to (Id, Name).

    Matches active TaxCodes case-insensitively on exact Name first, then by
    substring. Raises ValueError listing available names when nothing matches.
    """
    result = await qb_query_all(
        "SELECT Id, Name FROM TaxCode WHERE Active = true MAXRESULTS 1000"
    )
    codes = result.get("QueryResponse", {}).get("TaxCode", [])
    wanted = (name_or_id or "").strip()

    if wanted.isdigit():
        for tc in codes:
            if str(tc.get("Id", "")) == wanted:
                return tc["Id"], tc.get("Name", wanted)

    lowered = wanted.lower()
    if lowered:
        for tc in codes:
            if tc.get("Name", "").lower() == lowered:
                return tc["Id"], tc["Name"]
        for tc in codes:
            if lowered in tc.get("Name", "").lower():
                return tc["Id"], tc["Name"]

    names = ", ".join(sorted(tc.get("Name", "?") for tc in codes)) or "(none found)"
    raise ValueError(
        f"Tax code '{name_or_id}' not found. Available tax codes: {names}. "
        "Run qb_list_tax_codes for rates and details."
    )


def _apply_global_tax(
    body: dict,
    lines_key: str,
    detail_key: str,
    tax_code_id,
    tax_inclusive: bool,
    region: str,
) -> dict:
    """Add GlobalTaxCalculation + per-line TaxCodeRef for non-US tax editions.

    US companies (Automated Sales Tax) are returned unchanged. Lines that
    already carry a TaxCodeRef keep it (setdefault).
    """
    if region == "US":
        return body
    body["GlobalTaxCalculation"] = "TaxInclusive" if tax_inclusive else "TaxExcluded"
    if tax_code_id:
        for line in body.get(lines_key, []):
            if line.get("DetailType") == detail_key and isinstance(
                line.get(detail_key), dict
            ):
                line[detail_key].setdefault("TaxCodeRef", {"value": str(tax_code_id)})
    return body


def _prepare_journalentry_write(entity_type: str, body: dict) -> dict:
    """Make a JournalEntry body safe to POST back after a line-level edit.

    QBO recomputes a JE's tax from each line's TaxCodeRef, so echoing back the
    server-managed tax fields we got on the read makes it REJECT the update on
    Canadian/global-tax books: a preserved (or zeroed) ``TxnTaxDetail`` →
    error 6000 "error while calculating tax", and ``GlobalTaxCalculation``
    (QBO returns "NotApplicable" on some JEs) → error 5030 "Feature Not
    Supported: NOT_APPLICABLE". Drop both and keep each line's TaxCodeRef so
    QBO recomputes the SAME tax from the unchanged codes — correct for an
    account-only recode. No-op for every other entity type.
    """
    if entity_type.lower() == "journalentry":
        body.pop("TxnTaxDetail", None)
        body.pop("GlobalTaxCalculation", None)
    return body


async def _line_tax_code_ref(item: dict, region: str, cache: dict):
    """TaxCodeRef for one parsed JSON line item, or None.

    Supports an explicit "TaxCodeRef" dict or a per-line "tax_code" name/Id
    (each distinct name resolved once via `cache`). US region: always None.
    """
    if region == "US" or not isinstance(item, dict):
        return None
    explicit = item.get("TaxCodeRef")
    if isinstance(explicit, dict) and explicit.get("value"):
        return explicit
    name = str(item.get("tax_code", "") or "").strip()
    if not name:
        return None
    if name not in cache:
        cache[name] = (await _resolve_tax_code(name))[0]
    return {"value": cache[name]}


async def _multicurrency_enabled() -> bool:
    """True when this company has multicurrency turned on.

    Reads the per-realm region cache when populated; otherwise detects lazily
    via _get_region() (which caches), so this costs at most one detection per
    session and nothing extra for companies already detected."""
    ctx = get_ctx()
    cached = ctx.region_cache.get(ctx.realm_id or "_default")
    if cached is not None:
        return bool(cached.get("multicurrency"))
    try:
        return bool((await _get_region()).get("multicurrency"))
    except Exception:
        return False


def _txn_currency_tag(txn: dict) -> str:
    """Compact currency suffix (e.g. ' [USD @1.37]') for multicurrency books."""
    code = ((txn.get("CurrencyRef") or {}).get("value") or "").strip()
    if not code:
        return ""
    rate = txn.get("ExchangeRate")
    try:
        if rate not in (None, "") and float(rate) != 1.0:
            return f" [{code} @{float(rate):g}]"
    except (ValueError, TypeError):
        pass
    return f" [{code}]"


# ===================================================================
# HOSTED MODE — Company Management
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_companies() -> str:
    """List all QuickBooks companies connected to your AccountingQB license.
    Only available in hosted mode (when using AccountingQB Desktop Extension)."""
    # Demo mode: show demo company
    if _demo_active():
        return (
            "## Connected QuickBooks Companies\n\n"
            "🎭 *Demo Mode — Sample Data*\n\n"
            "1. **Acme Consulting LLC** ✓ (active)\n"
            "   - Realm ID: `DEMO-123456789`\n\n"
            "*This is a demo account with sample data.*"
        )

    ctx = get_ctx()
    if not ctx.hosted_mode:
        return (
            "This tool is only available in hosted mode.\n\n"
            "If you're using the AccountingQB Desktop Extension, make sure you've "
            "connected your QuickBooks account at accountingqb.com"
        )

    # Lazy hosted mode: fetch the company list on first use
    fetch_ok = True
    if not ctx.hosted_loaded:
        fetch_ok = _fetch_hosted_tokens(ctx)
        if not fetch_ok and not ctx.hosted_companies:
            # One immediate retry — a single broker hiccup shouldn't surface.
            fetch_ok = _fetch_hosted_tokens(ctx)

    if not ctx.hosted_companies:
        if not fetch_ok:
            # FAILED fetch is not the same as "nothing connected" — saying
            # "No companies connected" here was false and alarming
            # (user-reported: refresh said 4 companies, this said none).
            return (
                "Couldn't reach the AccountingQB connection service just now — "
                "this is temporary and your connected companies are unchanged. "
                "Please try again in a few seconds."
            )
        return (
            "No QuickBooks companies connected yet.\n\n"
            "Visit accountingqb.com to connect your QuickBooks account."
        )

    lines = ["## Connected QuickBooks Companies\n"]
    for i, company in enumerate(ctx.hosted_companies):
        current = " ✓ (active)" if company["realmId"] == ctx.realm_id else ""
        name = company.get("companyName") or company["realmId"]
        lines.append(f"{i + 1}. **{name}**{current}")
        lines.append(f"   - Realm ID: `{company['realmId']}`")

    lines.append("\n*Use `qb_switch_company` to switch between companies.*")
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_switch_company(realm_id: str) -> str:
    """Switch to a different QuickBooks company. Use qb_list_companies to see available companies.
    Only available in hosted mode (when using AccountingQB Desktop Extension)."""
    ctx = get_ctx()
    if not ctx.hosted_mode:
        return "This tool is only available in hosted mode."

    # Lazy hosted mode: fetch the company list on first use
    switch_fetch_ok = True
    if not ctx.hosted_loaded:
        switch_fetch_ok = _fetch_hosted_tokens(ctx)
        if not switch_fetch_ok and not ctx.hosted_companies:
            switch_fetch_ok = _fetch_hosted_tokens(ctx)
    if not ctx.hosted_companies and not switch_fetch_ok:
        return (
            "Couldn't reach the AccountingQB connection service just now, so the "
            "switch was NOT performed — your active company is unchanged. "
            "Please try again in a few seconds."
        )

    # Find the company
    for company in ctx.hosted_companies:
        if company["realmId"] == realm_id:
            ctx.realm_id = company["realmId"]
            ctx.refresh_token = company["refreshToken"]
            ctx.access_token = company.get("accessToken")
            if ctx.access_token:
                ctx.token_expiry = _parse_token_expiry(company.get("expiresAt"))
            else:
                ctx.token_expiry = None
            name = company.get("companyName") or realm_id
            # Remote (stateless) mode: persist the choice so the next request
            # — which gets a fresh QBContext — resumes on the same company.
            if not ctx.persist_tokens and ctx.license_key:
                try:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await client.post(
                            f"{QB_API_URL}/api/license/default-realm",
                            json={"license_key": ctx.license_key, "realmId": realm_id},
                        )
                except Exception as e:
                    logger.warning(f"Could not persist default realm: {e}")
                    return (
                        f"✓ Switched to **{name}** (Realm ID: `{realm_id}`) for this "
                        f"request, but the choice could not be saved — it may reset "
                        f"on your next message."
                    )
                # Write-through THIS connector process's realm cache so the next
                # request on this machine resumes on the switched-to company
                # instead of the stale cached realm (other machines converge
                # within the short TTL). Remote mode only; remote is loaded here.
                try:
                    from accountingqb import remote

                    remote.note_default_realm(ctx.license_key, realm_id)
                except Exception as e:  # pragma: no cover - best-effort
                    logger.warning(f"Could not update local realm cache: {e}")
            return f"✓ Switched to **{name}** (Realm ID: `{realm_id}`)"

    return f"Company with realm ID `{realm_id}` not found. Use `qb_list_companies` to see available companies."


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_refresh_connection() -> str:
    """Refresh the connection to AccountingQB servers. Use this if you've connected
    new QuickBooks companies or if you're having connection issues."""
    if not _effective_license_key():
        return "No license key configured. This tool is only available in hosted mode."

    ctx = get_ctx()
    ctx.region_cache.clear()  # force re-detection of tax edition per realm
    if _fetch_hosted_tokens(ctx):
        count = len(ctx.hosted_companies)
        return f"✓ Connection refreshed. {count} company(s) connected."
    else:
        return (
            "Could not refresh connection. Please check:\n"
            "- Your internet connection\n"
            "- Your license key is valid\n"
            "- You've connected QuickBooks at accountingqb.com"
        )


# ===================================================================
# COMPANY INFO
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_company_info() -> str:
    """Get QuickBooks company information including name, address, fiscal year, and subscription status."""
    # Demo mode: return mock company data
    if _demo_active():
        info = DEMO_COMPANY
        lines = ["## QuickBooks Company Info\n", "🎭 *Demo Mode — Sample Data*\n"]
    else:
        result = await qb_query("SELECT * FROM CompanyInfo")
        info = result.get("QueryResponse", {}).get("CompanyInfo", [{}])[0]
        lines = ["## QuickBooks Company Info\n"]
    lines.append(f"- **Company:** {info.get('CompanyName', 'N/A')}")
    lines.append(f"- **Legal Name:** {info.get('LegalName', 'N/A')}")
    # Canadian companies call their federal tax id a Business Number (BN)
    tax_id_label = (
        "Business Number (BN)"
        if (info.get("Country") or "").strip().upper() == "CA"
        else "EIN"
    )
    lines.append(
        f"- **{tax_id_label}:** {info.get('EmployerId', info.get('EIN', 'N/A'))}"
    )
    lines.append(f"- **Industry:** {info.get('IndustryType', 'Consulting')}")
    lines.append(f"- **Fiscal Year Start:** {info.get('FiscalYearStartMonth', 'N/A')}")
    addr = info.get("CompanyAddr", {})
    if addr:
        lines.append(
            f"- **Address:** {addr.get('Line1', '')} {addr.get('City', '')}, {addr.get('CountrySubDivisionCode', '')} {addr.get('PostalCode', '')}"
        )
    email = info.get("Email", {}).get("Address", "")
    if email:
        lines.append(f"- **Email:** {email}")
    phone = info.get("PrimaryPhone", {}).get("FreeFormNumber", "")
    if phone:
        lines.append(f"- **Phone:** {phone}")
    return "\n".join(lines)


def _server_version() -> str:
    """Running package version — derived, never hardcoded here (keeps this off
    the list of files that must be bumped each release)."""
    try:
        from importlib.metadata import version as _v

        return _v("accountingqb")
    except Exception:
        try:
            from accountingqb import __version__ as _v

            return _v
        except Exception:
            return "unknown"


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_server_info() -> str:
    """Report the RUNNING AccountingQB MCP server: version, tool count, build
    timestamp, region/tax edition, and QuickBooks connection state. The connector
    is remote, so the version actually serving your requests can differ from what
    you expect after an update — call this to confirm which build you're on before
    reporting a bug (e.g. 'am I actually running 3.13.x?')."""
    lines = [
        "## AccountingQB MCP — Server Info\n",
        f"- **Version:** {_server_version()}",
        f"- **Tools registered:** {len(mcp._tool_manager._tools)}",
    ]
    try:
        import datetime as _dt

        built = _dt.datetime.utcfromtimestamp(os.path.getmtime(__file__))
        lines.append(
            f"- **Build timestamp (server module):** {built:%Y-%m-%d %H:%M} UTC"
        )
    except Exception:
        pass
    # Deployment mode is a STATIC process property — report it unconditionally,
    # never from the (mutable) QuickBooks session. MCP_JWT_SECRET is the reliable
    # signal: the hosted connector ALWAYS has it (it verifies JWTs), a local
    # .mcpb never does — session/token state can't change it.
    hosted = (
        _HOSTED_CONNECTOR
        or bool(os.environ.get("MCP_JWT_SECRET"))
        or _HOSTED_BROKER_CONFIG
    )  # all three are import-time static; never the mutable ctx
    lines.append(
        f"- **Deployment:** {'hosted connector (token-brokered)' if hosted else 'self-hosted / local'}"
    )

    if _demo_active():
        lines.append("- **Mode:** demo license (sample data)")
    # QuickBooks connection — best effort, never fail the whole call
    try:
        region = (await _get_region()).get("region", "unknown")
        lines.append(f"- **Region / tax edition:** {region}")
    except Exception:
        lines.append("- **Region / tax edition:** unknown (not connected)")
    try:
        if _demo_active():
            lines.append(
                f"- **QuickBooks:** demo — {DEMO_COMPANY.get('CompanyName', 'Demo Co')}"
            )
        else:
            ci = await qb_query("SELECT * FROM CompanyInfo")
            info = ci.get("QueryResponse", {}).get("CompanyInfo", [{}])[0]
            realm = get_ctx().realm_id or QB_REALM_ID or "?"
            lines.append(
                f"- **QuickBooks:** connected — {info.get('CompanyName', '?')} "
                f"(realm {realm})"
            )
    except Exception:
        lines.append("- **QuickBooks:** not connected (run the setup/OAuth flow)")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Purchases / Expenses
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_transactions(
    start_date: str,
    end_date: str,
    vendor_name: str = "",
    min_amount: float = 0,
    max_amount: float = 0,
    max_results: int = 100,
) -> str:
    """List QuickBooks transactions (purchases, expenses) within a date range. Dates in YYYY-MM-DD format. Optionally filter by vendor_name, min_amount, max_amount."""
    # Demo mode: return mock transactions
    if _demo_active():
        purchases = DEMO_TRANSACTIONS
    else:
        # Full pagination — the amount/vendor filters below run in Python, so a
        # bare MAXRESULTS cap would truncate BEFORE filtering and both drop
        # matches and misreport the total. qb_query_all walks every page.
        query = (
            f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' "
            f"AND TxnDate <= '{end_date}'"
        )
        result = await qb_query_all(query)
        purchases = result.get("QueryResponse", {}).get("Purchase", [])

    if not purchases:
        return f"No transactions found between {start_date} and {end_date}."

    # Apply filters to the FULL set first (so the count/total are complete).
    matched = []
    for p in purchases:
        amt = float(p.get("TotalAmt", 0))
        vendor = p.get("EntityRef", {}).get("name", "Unknown")
        if min_amount and amt < min_amount:
            continue
        if max_amount and amt > max_amount:
            continue
        if vendor_name and vendor_name.lower() not in vendor.lower():
            continue
        matched.append(p)

    total = sum(float(p.get("TotalAmt", 0)) for p in matched)
    shown = matched[:max_results] if max_results else matched
    cap = f" — showing the first {len(shown)}" if len(shown) < len(matched) else ""

    show_currency = await _multicurrency_enabled()
    lines = [f"## Transactions: {start_date} to {end_date}\n"]
    for p in shown:
        amt = float(p.get("TotalAmt", 0))
        vendor = p.get("EntityRef", {}).get("name", "Unknown")
        date = p.get("TxnDate", "N/A")
        memo = p.get("PrivateNote", "")
        pay_type = p.get("PaymentType", "")
        acct = p.get("AccountRef", {}).get("name", "")

        detail_lines = []
        for line in p.get("Line", []):
            if line.get("DetailType") == "AccountBasedExpenseLineDetail":
                cat = (
                    line.get("AccountBasedExpenseLineDetail", {})
                    .get("AccountRef", {})
                    .get("name", "")
                )
                detail_lines.append(f"  - {cat}: {fmt(line.get('Amount'))}")

        cur = _txn_currency_tag(p) if show_currency else ""
        lines.append(f"**{date}** | {vendor} | {fmt(amt)}{cur} | ID: {p.get('Id', '')}")
        if pay_type or acct:
            lines.append(f"  Payment: {pay_type} via {acct}")
        if memo:
            lines.append(f"  Memo: {memo}")
        lines.extend(detail_lines)
        lines.append("")

    lines.append(f"\n**Total: {fmt(total)} ({len(matched)} transactions){cap}**")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Deposits
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_deposits(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List deposits (income, owner investments, bank deposits) within a date range. Dates in YYYY-MM-DD (default: current year-to-date). Use this to find income or money deposited into business accounts. ALL matching rows are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count and totals always cover every match."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM Deposit WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    result = await qb_query_all(query)
    deposits = result.get("QueryResponse", {}).get("Deposit", [])

    if not deposits:
        return f"No deposits found between {start_date} and {end_date}."

    lines = [f"## Deposits: {start_date} to {end_date}\n"]
    total = sum(float(d.get("TotalAmt", 0)) for d in deposits)
    shown, cap = _page_window(deposits, max_results, offset)
    for d in shown:
        amt = float(d.get("TotalAmt", 0))
        date = d.get("TxnDate", "N/A")
        acct = d.get("DepositToAccountRef", {}).get("name", "Unknown")
        memo = d.get("PrivateNote", "")

        detail_lines = []
        for line in d.get("Line", []):
            detail = line.get("DepositLineDetail", {})
            from_acct = detail.get("AccountRef", {}).get("name", "")
            from_name = detail.get("Entity", {}).get("name", "")
            line_amt = line.get("Amount", 0)
            desc = line.get("Description", "")
            source = from_name or from_acct or "Unknown source"
            detail_lines.append(
                f"  - {source}: {fmt(line_amt)}" + (f" ({desc})" if desc else "")
            )

        lines.append(f"**{date}** | {fmt(amt)} → {acct} | ID: {d.get('Id', '')}")
        if memo:
            lines.append(f"  Memo: {memo}")
        lines.extend(detail_lines)
        lines.append("")

    lines.append(f"\n**Total Deposits: {fmt(total)} ({len(deposits)} deposits{cap})**")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Transfers
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_transfers(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List transfers between accounts within a date range. Dates in YYYY-MM-DD (default: current year-to-date). Use this to see money moved between business bank accounts or credit cards. ALL matching rows are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count and totals always cover every match."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM Transfer WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    result = await qb_query_all(query)
    transfers = result.get("QueryResponse", {}).get("Transfer", [])

    if not transfers:
        return f"No transfers found between {start_date} and {end_date}."

    lines = [f"## Transfers: {start_date} to {end_date}\n"]
    total = sum(float(t.get("Amount", 0)) for t in transfers)
    shown, cap = _page_window(transfers, max_results, offset)
    for t in shown:
        amt = float(t.get("Amount", 0))
        date = t.get("TxnDate", "N/A")
        from_acct = t.get("FromAccountRef", {}).get("name", "Unknown")
        to_acct = t.get("ToAccountRef", {}).get("name", "Unknown")
        memo = t.get("PrivateNote", "")

        lines.append(
            f"**{date}** | {fmt(amt)} | {from_acct} → {to_acct} | ID: {t.get('Id', '')}"
        )
        if memo:
            lines.append(f"  Memo: {memo}")
        lines.append("")

    lines.append(
        f"\n**Total Transfers: {fmt(total)} ({len(transfers)} transfers{cap})**"
    )
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Journal Entries
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_journal_entries(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List journal entries (adjustments, reclassifications) within a date range. Dates in YYYY-MM-DD (default: current year-to-date). Useful for finding accounting adjustments, corrections, and manual entries. ALL matching rows are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count and totals always cover every match."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM JournalEntry WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    result = await qb_query_all(query)
    entries = result.get("QueryResponse", {}).get("JournalEntry", [])

    if not entries:
        return f"No journal entries found between {start_date} and {end_date}."

    lines = [f"## Journal Entries: {start_date} to {end_date}\n"]
    shown, cap = _page_window(entries, max_results, offset)
    for je in shown:
        date = je.get("TxnDate", "N/A")
        total = float(je.get("TotalAmt", 0))
        memo = je.get("PrivateNote", "")
        doc = je.get("DocNumber", "")
        adj = je.get("Adjustment", False)

        lines.append(
            f"**{date}** | {fmt(total)} | ID: {je.get('Id', '')}"
            + (f" | Doc#: {doc}" if doc else "")
            + (" [ADJUSTMENT]" if adj else "")
        )
        if memo:
            lines.append(f"  Memo: {memo}")

        for line in je.get("Line", []):
            detail = line.get("JournalEntryLineDetail", {})
            acct = detail.get("AccountRef", {}).get("name", "")
            posting = detail.get("PostingType", "")
            amt = line.get("Amount", 0)
            desc = line.get("Description", "")
            entity = detail.get("Entity", {}).get("name", "")
            lines.append(
                f"  - {posting} {acct}: {fmt(amt)}"
                + (f" ({entity})" if entity else "")
                + (f" — {desc}" if desc else "")
            )
        lines.append("")

    lines.append(f"**{len(entries)} journal entries found{cap}**")
    return "\n".join(lines)


def _page_window(rows: list, max_results: int, offset: int = 0):
    """Deterministic display window over a FULLY-fetched result set.

    QBO returns query rows ordered by Id, so a capped display showed an
    arbitrary-looking slice (user request: date order + a way to page without
    narrowing the range). Sorts newest-first by (TxnDate, Id), applies
    offset/max_results to the DISPLAY only, and returns (shown, note) where
    note says exactly which window of how many rows is visible and how to get
    the next page. Counts/totals must always be computed over ``rows``."""

    def _key(r):
        rid = str(r.get("Id") or "")
        return (str(r.get("TxnDate") or ""), int(rid) if rid.isdigit() else 0)

    ordered = sorted(rows, key=_key, reverse=True)
    total = len(ordered)
    off = max(0, int(offset or 0))
    shown = ordered[off : off + max_results] if max_results else ordered[off:]
    note = ""
    if off or len(shown) < total:
        end = off + len(shown)
        note = f" — showing {off + 1}\u2013{end} of {total}, newest first"
        if end < total:
            note += f"; pass offset={end} for the next page"
        elif off >= total:
            note = f" — offset {off} is past the last row ({total} total)"
    return shown, note


# ===================================================================
# TRANSACTION QUERIES — Bills (Accounts Payable)
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_bills(
    start_date: str,
    end_date: str,
    vendor_name: str = "",
    max_results: int = 500,
    offset: int = 0,
) -> str:
    """List bills (accounts payable) within a date range. Dates in YYYY-MM-DD.
    Optionally filter by vendor_name. Shows what you owe to vendors, with the
    account AND class on each line. ALL bills in the range are fetched (paged, no
    silent 200/1000 cap); max_results caps only how many are DISPLAYED (default
    500) — the count/totals always reflect every matching bill. offset skips that many rows of the (newest-first) display window — page through a capped list without narrowing the dates.
    """
    query = f"SELECT * FROM Bill WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
    if vendor_name:
        query += f" AND VendorRef LIKE '%{_q_escape(vendor_name)}%'"

    # qb_query_all pages through EVERY matching bill (QBO caps at 1000/page), so
    # a specific bill is never missing just because it fell past a flat cap.
    result = await qb_query_all(query)
    bills = result.get("QueryResponse", {}).get("Bill", [])

    if not bills:
        return f"No bills found between {start_date} and {end_date}."

    show_currency = await _multicurrency_enabled()
    lines = [f"## Bills: {start_date} to {end_date}\n"]
    total = sum(float(b.get("TotalAmt", 0)) for b in bills)
    total_balance = sum(float(b.get("Balance", 0)) for b in bills)
    shown, cap_note = _page_window(bills, max_results, offset)
    for b in shown:
        amt = float(b.get("TotalAmt", 0))
        balance = float(b.get("Balance", 0))
        vendor = b.get("VendorRef", {}).get("name", "Unknown")
        date = b.get("TxnDate", "N/A")
        due = b.get("DueDate", "N/A")
        memo = b.get("PrivateNote", "")

        status = "PAID" if balance == 0 else f"DUE: {fmt(balance)}"
        cur = _txn_currency_tag(b) if show_currency else ""
        lines.append(
            f"**{date}** | {vendor} | {fmt(amt)}{cur} | {status} | Due: {due} | ID: {b.get('Id', '')}"
        )
        if memo:
            lines.append(f"  Memo: {memo}")

        for line in b.get("Line", []):
            if line.get("DetailType") == "AccountBasedExpenseLineDetail":
                cat = (
                    line.get("AccountBasedExpenseLineDetail", {})
                    .get("AccountRef", {})
                    .get("name", "")
                )
                cls = _line_class_name(line)
                cls_tag = f" [class: {cls}]" if cls else ""
                lines.append(f"  - {cat}: {fmt(line.get('Amount'))}{cls_tag}")
        lines.append("")

    lines.append(
        f"\n**Total Billed: {fmt(total)} | Outstanding: {fmt(total_balance)} "
        f"({len(bills)} bills{cap_note})**"
    )
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Bill Payments
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_bill_payments(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List bill payments within a date range. Dates in YYYY-MM-DD (default: current year-to-date). Shows payments made against bills (accounts payable). ALL matching rows are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count and totals always cover every match. offset skips that many rows of the (newest-first) display window — page through a capped list without narrowing the dates."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM BillPayment WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    # User-reported incident: 500 payments returned for a 7-month range with a
    # clean-looking total — but QBO sorts by Id, so the 500-row MAXRESULTS cut
    # dropped OLDER payments while the dates still spanned the whole range.
    # Nothing looked truncated. Page through everything instead.
    result = await qb_query_all(query)
    payments = result.get("QueryResponse", {}).get("BillPayment", [])

    if not payments:
        return f"No bill payments found between {start_date} and {end_date}."

    lines = [f"## Bill Payments: {start_date} to {end_date}\n"]
    total = sum(float(bp.get("TotalAmt", 0)) for bp in payments)
    shown, cap = _page_window(payments, max_results, offset)
    for bp in shown:
        amt = float(bp.get("TotalAmt", 0))
        vendor = bp.get("VendorRef", {}).get("name", "Unknown")
        date = bp.get("TxnDate", "N/A")
        pay_type = bp.get("PayType", "")

        acct_name = ""
        if pay_type == "Check":
            acct_name = (
                bp.get("CheckPayment", {}).get("BankAccountRef", {}).get("name", "")
            )
        elif pay_type == "CreditCard":
            acct_name = (
                bp.get("CreditCardPayment", {}).get("CCAccountRef", {}).get("name", "")
            )

        lines.append(
            f"**{date}** | {vendor} | {fmt(amt)} | {pay_type} via {acct_name} | ID: {bp.get('Id', '')}"
        )
        lines.append("")

    lines.append(f"\n**Total Paid: {fmt(total)} ({len(payments)} payments{cap})**")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Sales Receipts
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_sales_receipts(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List sales receipts (direct sales, not invoiced) within a date range. Dates in YYYY-MM-DD (default: current year-to-date). ALL matching rows are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count and totals always cover every match."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM SalesReceipt WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    result = await qb_query_all(query)
    receipts = result.get("QueryResponse", {}).get("SalesReceipt", [])

    if not receipts:
        return f"No sales receipts found between {start_date} and {end_date}."

    lines = [f"## Sales Receipts: {start_date} to {end_date}\n"]
    total = sum(float(sr.get("TotalAmt", 0)) for sr in receipts)
    shown, cap = _page_window(receipts, max_results, offset)
    for sr in shown:
        amt = float(sr.get("TotalAmt", 0))
        customer = sr.get("CustomerRef", {}).get("name", "Walk-in")
        date = sr.get("TxnDate", "N/A")
        doc = sr.get("DocNumber", "")

        lines.append(
            f"**{date}** | {customer} | {fmt(amt)} | ID: {sr.get('Id', '')}"
            + (f" | #{doc}" if doc else "")
        )
        for line in sr.get("Line", []):
            desc = line.get("Description", "")
            line_amt = line.get("Amount", 0)
            if desc and line_amt:
                lines.append(f"  - {desc}: {fmt(line_amt)}")
        lines.append("")

    lines.append(f"\n**Total Sales: {fmt(total)} ({len(receipts)} receipts{cap})**")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Customer Payments
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_payments(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List customer payments received within a date range. Dates in YYYY-MM-DD (default: current year-to-date). Shows payments applied against invoices."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM Payment WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    # Full pagination: a bare MAXRESULTS cap silently undercounts a busy period
    # AND makes the printed total wrong. qb_query_all walks every page; the count
    # and total reflect ALL payments, max_results caps only the displayed rows.
    result = await qb_query_all(query)
    payments = result.get("QueryResponse", {}).get("Payment", [])

    if not payments:
        return f"No customer payments found between {start_date} and {end_date}."

    total = sum(float(p.get("TotalAmt", 0)) for p in payments)
    shown, cap = _page_window(payments, max_results, offset)
    lines = [f"## Customer Payments: {start_date} to {end_date}\n"]
    for p in shown:
        amt = float(p.get("TotalAmt", 0))
        customer = p.get("CustomerRef", {}).get("name", "Unknown")
        date = p.get("TxnDate", "N/A")
        deposit_acct = p.get("DepositToAccountRef", {}).get("name", "Undeposited")
        lines.append(
            f"**{date}** | {customer} | {fmt(amt)} → {deposit_acct} | ID: {p.get('Id', '')}"
        )
        lines.append("")

    lines.append(f"\n**Total Received: {fmt(total)} ({len(payments)} payments){cap}**")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION QUERIES — Invoices
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_invoices(
    start_date: str,
    end_date: str,
    customer_name: str = "",
    status: str = "",
    max_results: int = 100,
) -> str:
    """List invoices within a date range. Dates in YYYY-MM-DD. Filter by customer_name and/or status (Paid, Unpaid, Overdue). Shows accounts receivable."""
    # Demo mode: return mock invoices
    if _demo_active():
        invoices = DEMO_INVOICES
    else:
        # Full pagination — customer/status filters run in Python below, so a
        # MAXRESULTS cap would truncate before filtering and misreport totals.
        query = f"SELECT * FROM Invoice WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        result = await qb_query_all(query)
        invoices = result.get("QueryResponse", {}).get("Invoice", [])

    if not invoices:
        return f"No invoices found between {start_date} and {end_date}."

    # Filter the FULL set first so the counts/totals are complete.
    matched = []
    for inv in invoices:
        customer = inv.get("CustomerRef", {}).get("name", "Unknown")
        if customer_name and customer_name.lower() not in customer.lower():
            continue
        balance = float(inv.get("Balance", 0))
        due = inv.get("DueDate", "N/A")
        inv_status = "PAID" if balance == 0 else "UNPAID"
        if balance > 0 and due != "N/A":
            try:
                if datetime.strptime(due, "%Y-%m-%d") < datetime.now():
                    inv_status = "OVERDUE"
            except ValueError:
                pass
        want = status.lower()
        if want == "unpaid":
            if balance <= 0:
                continue
        elif want and want != inv_status.lower():
            continue
        inv["_status"] = inv_status  # cache for display
        matched.append(inv)

    total = sum(float(inv.get("TotalAmt", 0)) for inv in matched)
    total_balance = sum(float(inv.get("Balance", 0)) for inv in matched)
    shown = matched[:max_results] if max_results else matched
    cap = f" — showing the first {len(shown)}" if len(shown) < len(matched) else ""

    show_currency = await _multicurrency_enabled()
    lines = [f"## Invoices: {start_date} to {end_date}\n"]
    for inv in shown:
        customer = inv.get("CustomerRef", {}).get("name", "Unknown")
        amt = float(inv.get("TotalAmt", 0))
        date = inv.get("TxnDate", "N/A")
        due = inv.get("DueDate", "N/A")
        doc = inv.get("DocNumber", "")
        cur = _txn_currency_tag(inv) if show_currency else ""
        lines.append(
            f"**{date}** | #{doc} | {customer} | {fmt(amt)}{cur} | {inv['_status']} | Due: {due} | ID: {inv.get('Id', '')}"
        )
        lines.append("")

    lines.append(
        f"\n**Total Invoiced: {fmt(total)} | Outstanding: {fmt(total_balance)} ({len(matched)} invoices){cap}**"
    )
    return "\n".join(lines)


# ===================================================================
# UNIVERSAL TRANSACTION SEARCH
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_search_transactions(
    start_date: str, end_date: str, search_term: str = "", max_results: int = 50
) -> str:
    """Search across ALL transaction types (purchases, deposits, transfers, journal entries, bills, payments, invoices, sales receipts) in a date range. Optionally filter by search_term (matches vendor, customer, memo, account names). Dates in YYYY-MM-DD."""
    all_txns = []
    term = search_term.lower()

    entity_configs = [
        (
            "Purchase",
            "Purchase",
            lambda p: {
                "type": "Purchase",
                "id": p.get("Id"),
                "date": p.get("TxnDate", ""),
                "amount": float(p.get("TotalAmt", 0)),
                "entity": p.get("EntityRef", {}).get("name", ""),
                "memo": p.get("PrivateNote", ""),
                "account": p.get("AccountRef", {}).get("name", ""),
            },
        ),
        (
            "Deposit",
            "Deposit",
            lambda d: {
                "type": "Deposit",
                "id": d.get("Id"),
                "date": d.get("TxnDate", ""),
                "amount": float(d.get("TotalAmt", 0)),
                "entity": ", ".join(
                    line.get("DepositLineDetail", {}).get("Entity", {}).get("name", "")
                    for line in d.get("Line", [])
                    if line.get("DepositLineDetail", {}).get("Entity", {}).get("name")
                )
                or "N/A",
                "memo": d.get("PrivateNote", ""),
                "account": d.get("DepositToAccountRef", {}).get("name", ""),
            },
        ),
        (
            "Transfer",
            "Transfer",
            lambda t: {
                "type": "Transfer",
                "id": t.get("Id"),
                "date": t.get("TxnDate", ""),
                "amount": float(t.get("Amount", 0)),
                "entity": f"{t.get('FromAccountRef', {}).get('name', '')} → {t.get('ToAccountRef', {}).get('name', '')}",
                "memo": t.get("PrivateNote", ""),
                "account": "",
            },
        ),
        (
            "JournalEntry",
            "JournalEntry",
            lambda j: {
                "type": "Journal Entry",
                "id": j.get("Id"),
                "date": j.get("TxnDate", ""),
                "amount": float(j.get("TotalAmt", 0)),
                "entity": ", ".join(
                    line.get("JournalEntryLineDetail", {})
                    .get("AccountRef", {})
                    .get("name", "")
                    for line in j.get("Line", [])
                    if line.get("JournalEntryLineDetail", {})
                    .get("AccountRef", {})
                    .get("name")
                ),
                "memo": j.get("PrivateNote", ""),
                "account": "",
            },
        ),
        (
            "Bill",
            "Bill",
            lambda b: {
                "type": "Bill",
                "id": b.get("Id"),
                "date": b.get("TxnDate", ""),
                "amount": float(b.get("TotalAmt", 0)),
                "entity": b.get("VendorRef", {}).get("name", ""),
                "memo": b.get("PrivateNote", ""),
                "account": "",
            },
        ),
        (
            "Invoice",
            "Invoice",
            lambda i: {
                "type": "Invoice",
                "id": i.get("Id"),
                "date": i.get("TxnDate", ""),
                "amount": float(i.get("TotalAmt", 0)),
                "entity": i.get("CustomerRef", {}).get("name", ""),
                "memo": i.get("PrivateNote", ""),
                "account": "",
            },
        ),
        (
            "Payment",
            "Payment",
            lambda p: {
                "type": "Payment",
                "id": p.get("Id"),
                "date": p.get("TxnDate", ""),
                "amount": float(p.get("TotalAmt", 0)),
                "entity": p.get("CustomerRef", {}).get("name", ""),
                "memo": p.get("PrivateNote", ""),
                "account": p.get("DepositToAccountRef", {}).get("name", ""),
            },
        ),
        (
            "SalesReceipt",
            "SalesReceipt",
            lambda s: {
                "type": "Sales Receipt",
                "id": s.get("Id"),
                "date": s.get("TxnDate", ""),
                "amount": float(s.get("TotalAmt", 0)),
                "entity": s.get("CustomerRef", {}).get("name", ""),
                "memo": s.get("PrivateNote", ""),
                "account": "",
            },
        ),
    ]

    for qb_entity, response_key, transform in entity_configs:
        try:
            # Fetch the WHOLE range (paginated) then filter in Python — a bare
            # MAXRESULTS would truncate before the search_term match runs.
            q = f"SELECT * FROM {qb_entity} WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
            res = await qb_query_all(q)
            items = res.get("QueryResponse", {}).get(response_key, [])
            for item in items:
                txn = transform(item)
                # Bank-feed descriptors live on the LINE Description, not
                # PrivateNote — fold them in so search actually finds them.
                desc = " ".join(
                    l.get("Description", "")
                    for l in item.get("Line", [])
                    if l.get("Description")
                )
                txn["desc"] = desc
                if not txn.get("memo"):
                    txn["memo"] = desc[:120]
                if not term or any(term in str(v).lower() for v in txn.values()):
                    all_txns.append(txn)
        except Exception:
            pass  # Some entity types may not be available

    all_txns.sort(key=lambda x: x.get("date", ""), reverse=True)

    if not all_txns:
        msg = f"No transactions found between {start_date} and {end_date}"
        if search_term:
            msg += f" matching '{search_term}'"
        return msg + "."

    lines = [f"## All Transactions: {start_date} to {end_date}"]
    if search_term:
        lines[0] += f" (filter: '{search_term}')"
    lines.append("")

    total = sum(t["amount"] for t in all_txns)
    for txn in all_txns[:max_results]:
        lines.append(
            f"**{txn['date']}** | [{txn['type']}] {txn['entity']} | {fmt(txn['amount'])} | ID: {txn['id']}"
        )
        if txn.get("memo"):
            lines.append(f"  Memo: {txn['memo']}")

    cap_note = (
        f" — showing the first {max_results}" if len(all_txns) > max_results else ""
    )
    lines.append(f"\n**{len(all_txns)} transactions | Total: {fmt(total)}**{cap_note}")
    return "\n".join(lines)


# ===================================================================
# EXPENSE SUMMARY
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_expense_summary(start_date: str = "", end_date: str = "") -> str:
    """Get expenses grouped by category/account for a date range. Useful for Schedule C and tax deduction tracking. Dates in YYYY-MM-DD (default: current year-to-date).
    Only true EXPENSE accounts (Expense / Other Expense / Cost of Goods Sold) are
    counted — purchase lines hitting equity (e.g. owner draws), credit-card, or
    other balance-sheet accounts are excluded and itemized in a footnote so the
    total is auditable."""
    start_date, end_date = _ytd_range(start_date, end_date)
    query = (
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}' MAXRESULTS 1000"
    )
    result = await qb_query_all(query)
    purchases = result.get("QueryResponse", {}).get("Purchase", [])

    # Account classification map (one fetch): a Purchase line can hit ANY
    # account — summing every line as "expense" counted $12K of owner-card
    # payments (equity) and a deleted credit-card account as deductible spend
    # (user-reported). Classification == "Expense" covers Expense, Other
    # Expense, and Cost of Goods Sold.
    acct_rows = (
        # Active IN (true, false): QBO omits INACTIVE accounts by default, so
        # a deleted credit-card account had no classification and its lines
        # fell through as deductible expense (user regression, v3.29.0).
        (await qb_query_all("SELECT * FROM Account WHERE Active IN (true, false)"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    acct_info = {
        a.get("Name", ""): (a.get("Classification", ""), a.get("Active", True))
        for a in acct_rows
    }

    categories = {}
    vendor_totals = {}
    excluded = {}  # account -> [classification, total]
    grand_total = 0.0

    for p in purchases:
        vendor = p.get("EntityRef", {}).get("name", "Unknown")
        for line in p.get("Line", []):
            if line.get("DetailType") == "AccountBasedExpenseLineDetail":
                acct = (
                    line.get("AccountBasedExpenseLineDetail", {})
                    .get("AccountRef", {})
                    .get("name", "Uncategorized")
                )
                amt = float(line.get("Amount", 0))
                classification, active = acct_info.get(
                    acct, acct_info.get(acct.split(" (deleted)")[0], ("", True))
                )
                if classification and classification != "Expense":
                    key = acct if active else f"{acct} (inactive)"
                    excluded.setdefault(key, [classification, 0.0])
                    excluded[key][1] += amt
                    continue
                label = acct if active else f"{acct} (inactive)"
                categories.setdefault(label, 0.0)
                categories[label] += amt
                vendor_totals.setdefault(vendor, 0.0)
                vendor_totals[vendor] += amt
                grand_total += amt

    lines = [f"## Expense Summary: {start_date} to {end_date}\n"]
    lines.append("### By Category")
    for cat in sorted(categories, key=categories.get, reverse=True):
        lines.append(f"- **{cat}**: {fmt(categories[cat])}")

    lines.append("\n### Top Vendors")
    for v in sorted(vendor_totals, key=vendor_totals.get, reverse=True)[:20]:
        lines.append(f"- {v}: {fmt(vendor_totals[v])}")

    lines.append(f"\n**Grand Total: {fmt(grand_total)}**")
    if excluded:
        total_ex = sum(v[1] for v in excluded.values())
        detail = "; ".join(
            f"{cls} {fmt(amt)} ({name})" for name, (cls, amt) in excluded.items()
        )
        lines.append(
            f"\n*Excluded {len(excluded)} non-expense account(s) totaling "
            f"{fmt(total_ex)} — not deductible spend: {detail}.*"
        )
    return "\n".join(lines)


# ===================================================================
# REPORTS — Profit & Loss
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_profit_loss(
    start_date: str = "",
    end_date: str = "",
    summarize_by: str = "Total",
    basis: str = "",
) -> str:
    """Generate a Profit & Loss (Income Statement) report. Dates in YYYY-MM-DD
    (default: current year-to-date). summarize_by: Total, Month, Quarter, Year.
    basis: '' (QuickBooks default), 'cash', or 'accrual' — CPAs often book on
    accrual but file on cash."""
    start_date, end_date = _ytd_range(start_date, end_date)
    # Demo mode: return mock P&L
    if _demo_active():
        return (
            f"## Profit & Loss: {start_date} to {end_date}\n\n"
            "🎭 *Demo Mode — Sample Data*\n\n"
            "### Income\n"
            "| Category | Amount |\n"
            "|----------|--------|\n"
            "| Consulting Revenue | $145,000.00 |\n"
            "| Software Revenue | $42,500.00 |\n"
            "| **Total Income** | **$187,500.00** |\n\n"
            "### Expenses\n"
            "| Category | Amount |\n"
            "|----------|--------|\n"
            "| Software & Subscriptions | $12,500.00 |\n"
            "| Rent | $13,500.00 |\n"
            "| Travel | $8,750.00 |\n"
            "| Office Supplies | $2,500.00 |\n"
            "| Professional Services | $7,500.00 |\n"
            "| Advertising | $4,000.00 |\n"
            "| **Total Expenses** | **$48,750.00** |\n\n"
            "### Net Income: **$138,750.00**"
        )

    params = {
        "start_date": start_date,
        "end_date": end_date,
        "summarize_column_by": summarize_by,
    }
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/ProfitAndLoss", params=params)

    header = report.get("Header", {})
    basis_note = f" · {method} basis" if method else ""
    lines = [
        f"## Profit & Loss: {header.get('StartPeriod', '')} to {header.get('EndPeriod', '')}{basis_note}\n"
    ]
    if summarize_by and summarize_by != "Total":
        # Period columns (Month/Quarter/Year) — render the FULL table. The
        # two-column summary parser silently discarded every period column, so
        # 'monthly P&L' came back as annual totals only (user-reported).
        _format_report_table(report, lines)
    else:
        rows = report.get("Rows", {}).get("Row", [])
        _parse_report_rows(rows, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Balance Sheet
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_balance_sheet(as_of_date: str = "", basis: str = "") -> str:
    """Generate a Balance Sheet report as of a specific date. Date in YYYY-MM-DD
    format (defaults to today). basis: '' (QuickBooks default), 'cash', or
    'accrual'."""
    as_of_date = _as_of_or_today(as_of_date)
    # Demo mode: return mock balance sheet
    if _demo_active():
        return (
            f"## Balance Sheet as of {as_of_date}\n\n"
            "🎭 *Demo Mode — Sample Data*\n\n"
            "### ASSETS\n"
            "| Account | Balance |\n"
            "|---------|--------|\n"
            "| **Current Assets** | |\n"
            "| Checking | $47,523.84 |\n"
            "| Savings | $125,000.00 |\n"
            "| Accounts Receivable | $49,200.00 |\n"
            "| **Total Assets** | **$221,723.84** |\n\n"
            "### LIABILITIES\n"
            "| Account | Balance |\n"
            "|---------|--------|\n"
            "| Accounts Payable | $5,097.28 |\n"
            "| **Total Liabilities** | **$5,097.28** |\n\n"
            "### EQUITY\n"
            "| Account | Balance |\n"
            "|---------|--------|\n"
            "| Owner's Equity | $77,876.56 |\n"
            "| Net Income | $138,750.00 |\n"
            "| **Total Equity** | **$216,626.56** |\n\n"
            "**Total Liabilities + Equity: $221,723.84**"
        )

    params = {"date_macro": "", "start_date": as_of_date, "end_date": as_of_date}
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/BalanceSheet", params=params)

    basis_note = f" · {method} basis" if method else ""
    lines = [f"## Balance Sheet as of {as_of_date}{basis_note}\n"]
    rows = report.get("Rows", {}).get("Row", [])
    _parse_report_rows(rows, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Cash Flow Statement
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_cash_flow(start_date: str = "", end_date: str = "") -> str:
    """Generate a Statement of Cash Flows report. Dates in YYYY-MM-DD (default: current year-to-date). Shows operating, investing, and financing cash activities."""
    start_date, end_date = _ytd_range(start_date, end_date)
    report = await qb_request(
        "GET",
        "reports/CashFlow",
        params={
            "start_date": start_date,
            "end_date": end_date,
        },
    )

    header = report.get("Header", {})
    lines = [
        f"## Statement of Cash Flows: {header.get('StartPeriod', '')} to {header.get('EndPeriod', '')}\n"
    ]
    rows = report.get("Rows", {}).get("Row", [])
    _parse_report_rows(rows, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — General Ledger
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_general_ledger(
    start_date: str, end_date: str, account_name: str = "", class_name: str = ""
) -> str:
    """Generate a General Ledger report showing all transactions by account,
    including the CLASS on each line. Dates in YYYY-MM-DD. Optionally filter by
    account_name and/or class_name (one class, resolved by name — QuickBooks
    filters the GL server-side by class ID). NOTE: QuickBooks' API cannot filter
    a report to 'Not Specified' (unclassed) — for that use qb_transaction_list
    with unclassed_only=True."""
    params = {
        "start_date": start_date,
        "end_date": end_date,
        # Request explicit columns so the class (klass_name) stays in the table.
        # Ask for BOTH money styles — the signed net amount (subt_nat_amount)
        # AND debit/credit — because Canadian/global-tax editions return
        # Debit+Credit rather than a single signed Amount; QBO returns whichever
        # the edition supports and drops the rest. Running balance last. Without
        # the debit/credit keys a GL on CA books came back with NO money columns
        # at all, so balances couldn't be tied.
        "columns": (
            "tx_date,txn_type,doc_num,name,klass_name,memo,split_acc,"
            "subt_nat_amount,debt_amt,credit_amt,rbal_nat_amount"
        ),
    }
    if account_name:
        accounts = await qb_query(
            f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(account_name)}%' MAXRESULTS 1"
        )
        acct_list = accounts.get("QueryResponse", {}).get("Account", [])
        if acct_list:
            params["account"] = acct_list[0]["Id"]

    class_ref = None
    if class_name:
        class_ref, cerr = await _resolve_class(class_name=class_name)
        if cerr:
            return cerr
        params["classid"] = class_ref["value"]

    report = await qb_request("GET", "reports/GeneralLedger", params=params)

    header = report.get("Header", {})
    lines = [
        f"## General Ledger: {header.get('StartPeriod', '')} to {header.get('EndPeriod', '')}\n"
    ]
    if account_name:
        lines.append(f"Filtered: {account_name}\n")
    if class_ref:
        lines.append(f"Class: {class_ref['name']}\n")

    # Full multi-column table (keeps the class column); falls back to the
    # summary parser if the report has no column metadata.
    _format_report_table(report, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Trial Balance
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_trial_balance(as_of_date: str = "") -> str:
    """Generate a Trial Balance — every account's debit OR credit balance in two
    columns, as of a single date, with totals that must be equal. as_of_date in
    YYYY-MM-DD (default: today). Debits and credits are taken straight from
    QuickBooks (correct normal-balance signs)."""
    as_of = _as_of_or_today(as_of_date)
    # A TB is as-of one date. QuickBooks needs a range; P&L accounts show
    # fiscal-YTD activity (Jan 1 → as_of), balance-sheet accounts their balance
    # as of that date — so we anchor the start at Jan 1 of the as-of year.
    start = f"{as_of[:4]}-01-01"
    report = await qb_request(
        "GET",
        "reports/TrialBalance",
        params={
            "start_date": start,
            "end_date": as_of,
        },
    )

    # Locate the Debit / Credit columns by title (don't assume positions).
    titles = [
        (c.get("ColTitle", "") or "").strip().lower()
        for c in report.get("Columns", {}).get("Column", [])
    ]
    debit_idx = titles.index("debit") if "debit" in titles else 1
    credit_idx = titles.index("credit") if "credit" in titles else 2

    def _num(cell):
        try:
            return float((cell or {}).get("value", "") or 0)
        except (ValueError, TypeError):
            return 0.0

    entries: list = []  # (account, debit, credit)
    total_debit = total_credit = 0.0

    def walk(rows):
        nonlocal total_debit, total_credit
        for sec in rows:
            cd = sec.get("ColData", [])
            if cd:
                name = (cd[0].get("value", "") or "").strip()
                debit = _num(cd[debit_idx]) if len(cd) > debit_idx else 0.0
                credit = _num(cd[credit_idx]) if len(cd) > credit_idx else 0.0
                if name and (debit or credit):
                    entries.append((name, debit, credit))
                    total_debit += debit
                    total_credit += credit
            nested = sec.get("Rows", {}).get("Row", [])
            if nested:
                walk(nested)
            # (Summary/TOTAL rows are skipped — we sum our own totals.)

    walk(report.get("Rows", {}).get("Row", []))

    lines = [f"## Trial Balance — as of {as_of}\n"]
    if not entries:
        lines.append("_No accounts with balances found._")
        return "\n".join(lines)

    lines.append("| Account | Debit | Credit |")
    lines.append("|---|---:|---:|")
    for name, debit, credit in entries:
        d = fmt(debit) if debit else ""
        c = fmt(credit) if credit else ""
        safe = name.replace("|", "\\|")
        lines.append(f"| {safe} | {d} | {c} |")
    lines.append(f"| **TOTAL** | **{fmt(total_debit)}** | **{fmt(total_credit)}** |")

    diff = round(total_debit - total_credit, 2)
    if abs(diff) < 0.01:
        lines.append(f"\n✅ **In balance** — debits = credits = {fmt(total_debit)}.")
    else:
        lines.append(
            f"\n⚠️ **Out of balance by {fmt(abs(diff))}** "
            f"(debits {fmt(total_debit)} vs credits {fmt(total_credit)}). "
            "This indicates a data or reporting issue — review before relying on it."
        )
    lines.append(
        "\n*P&L account balances are fiscal-year-to-date "
        f"({start} → {as_of}); balance-sheet accounts are as of {as_of}.*"
    )
    return "\n".join(lines)


# ===================================================================
# REPORTS — Tier-1 native reports (sales / detail / open items)
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_sales_by_customer(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Total sales (income) by customer for a date range — who your biggest
    customers are. Dates YYYY-MM-DD (default: current year-to-date). basis: ''
    (QuickBooks default), 'cash', or 'accrual'."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "summarize_column_by": "Total",
    }
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/SalesByCustomer", params=params)
    h = report.get("Header", {})
    basis_note = f" · {method} basis" if method else ""
    lines = [
        f"## Sales by Customer: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}{basis_note}\n"
    ]
    _parse_report_rows(report.get("Rows", {}).get("Row", []), lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_sales_by_product(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Sales by product/service (item) for a date range — what's actually
    selling, with quantity and amount. Dates YYYY-MM-DD (default: current
    year-to-date). basis: '' (QuickBooks default), 'cash', or 'accrual'."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "summarize_column_by": "Total",
    }
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/SalesByProduct", params=params)
    h = report.get("Header", {})
    basis_note = f" · {method} basis" if method else ""
    lines = [
        f"## Sales by Product/Service: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}{basis_note}\n"
    ]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_profit_loss_detail(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Profit & Loss DETAIL — every transaction behind each P&L line, grouped by
    account. Use this to drill into a number from qb_profit_loss. Dates YYYY-MM-DD
    (default: current year-to-date). basis: '' (QuickBooks default), 'cash',
    or 'accrual'."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {"start_date": start_date, "end_date": end_date}
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/ProfitAndLossDetail", params=params)
    h = report.get("Header", {})
    basis_note = f" · {method} basis" if method else ""
    lines = [
        f"## Profit & Loss Detail: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}{basis_note}\n"
    ]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_transaction_list(
    start_date: str = "",
    end_date: str = "",
    max_results: int = 500,
    class_name: str = "",
    unclassed_only: bool = False,
) -> str:
    """A flexible transaction register — every posting transaction (date, type,
    doc #, name, CLASS, amount) in a date range, the workhorse for 'show me
    everything that hit the books.' Carries the class on each transaction, read
    directly off the transaction's lines — QuickBooks' TransactionList *report*
    silently drops class, so this queries the transactions themselves instead
    (robust to that limitation). Rows with multiple classes list them; blank
    class shows '—'. Covers Purchase/Expense, Bill, VendorCredit, BillPayment,
    Invoice, CreditMemo, SalesReceipt, RefundReceipt, Payment, JournalEntry,
    Deposit, Transfer. Dates YYYY-MM-DD (default: current year-to-date).
    class_name: show only transactions carrying that class (substring match).
    unclassed_only=True: show only class-CAPABLE transactions with NO class on
    any line — the 'Not Specified' cleanup list (excludes payments/transfers,
    which can't carry a class in QuickBooks). max_results caps DISPLAYED rows
    (default 500); the count/total always reflect every matching transaction.
    For class per individual line use qb_transaction_detail; for a class-coded
    register by account use qb_general_ledger."""
    start_date, end_date = _ytd_range(start_date, end_date)
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    # Types whose lines can carry a ClassRef — used by unclassed_only so that
    # payments/transfers (which never carry class) aren't flagged as 'missing'.
    class_capable_types = {
        "Purchase",
        "Bill",
        "VendorCredit",
        "Invoice",
        "CreditMemo",
        "SalesReceipt",
        "RefundReceipt",
        "JournalEntry",
        "Deposit",
    }

    # One row per transaction, class read off its lines (QBO tracks class per
    # LINE). Each type is fetched IN FULL (qb_query_all paginates) so the count
    # and total are never silently truncated; max_results caps only display.
    txn_types = [
        "Purchase",
        "Bill",
        "VendorCredit",
        "BillPayment",
        "Invoice",
        "CreditMemo",
        "SalesReceipt",
        "RefundReceipt",
        "Payment",
        "JournalEntry",
        "Deposit",
        "Transfer",
    ]
    # Friendlier labels; Purchase is refined by PaymentType below.
    type_label = {
        "Purchase": "Expense",
        "VendorCredit": "Vendor Credit",
        "BillPayment": "Bill Payment",
        "CreditMemo": "Credit Memo",
        "SalesReceipt": "Sales Receipt",
        "RefundReceipt": "Refund Receipt",
        "JournalEntry": "Journal Entry",
    }

    all_txns = []
    for txn_type in txn_types:
        query = (
            f"SELECT * FROM {txn_type} "
            f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        )
        try:
            rows = (
                (await qb_query_all(query)).get("QueryResponse", {}).get(txn_type, [])
            )
        except Exception:
            # A transaction type the realm doesn't use can 400 on query; skip it
            # rather than fail the whole register.
            continue

        for txn in rows:
            # Distinct, order-preserved classes across the transaction's lines.
            classes = []
            for line in txn.get("Line", []) or []:
                c = _line_class_name(line)
                if c and c not in classes:
                    classes.append(c)

            label = type_label.get(txn_type, txn_type)
            if txn_type == "Purchase":
                paytype = txn.get("PaymentType", "")
                if txn.get("Credit"):
                    label = "Credit Card Credit"
                elif paytype == "Check":
                    label = "Check"
                elif paytype == "CreditCard":
                    label = "CC Expense"

            vendor = _txn_vendor_name(txn)
            if not vendor and txn_type == "Transfer":
                frm = txn.get("FromAccountRef", {}).get("name", "?")
                to = txn.get("ToAccountRef", {}).get("name", "?")
                vendor = f"{frm} → {to}"

            all_txns.append(
                {
                    "date": txn.get("TxnDate", "?"),
                    "type": label,
                    "num": txn.get("DocNumber", "") or "",
                    "name": vendor or "—",
                    "class": ", ".join(classes) if classes else "",
                    "capable": txn_type in class_capable_types,
                    "amount": float(txn.get("TotalAmt", txn.get("Amount", 0)) or 0),
                    "memo": (txn.get("PrivateNote", "") or txn.get("Memo", "") or "")[
                        :80
                    ],
                }
            )

    # Optional class filters (applied before counts so totals stay accurate).
    filter_note = ""
    if unclassed_only:
        all_txns = [t for t in all_txns if t["capable"] and not t["class"]]
        filter_note = " · unclassed (Not Specified) only"
    elif class_name:
        needle = class_name.lower()
        all_txns = [t for t in all_txns if needle in t["class"].lower()]
        filter_note = f" · class ~ '{class_name}'"

    all_txns.sort(key=lambda t: (t["date"], t["type"]))

    lines = [f"## Transaction List: {start_date} to {end_date}{filter_note}\n"]
    if not all_txns:
        empty = (
            "No unclassed (Not Specified) transactions found — everything that can "
            "carry a class has one. 🎉"
            if unclassed_only
            else (
                "No transactions found in this date range."
                if not class_name
                else f"No transactions carrying a class matching '{class_name}' found."
            )
        )
        lines.append(empty)
        return "\n".join(lines)

    total = sum(t["amount"] for t in all_txns)
    shown = all_txns[:max_results] if max_results else all_txns
    cap = f" — showing the first {len(shown)}" if len(shown) < len(all_txns) else ""
    lines.append(f"**{len(all_txns)} transactions | Total: {fmt(total)}**{cap}\n")
    lines.append("| Date | Type | # | Name | Class | Amount | Memo |")
    lines.append("|------|------|---|------|-------|--------|------|")
    for t in shown:
        memo = t["memo"][:40] + "…" if len(t["memo"]) > 40 else t["memo"]
        cls = t["class"]
        cls = (cls[:60] + "…") if len(cls) > 60 else (cls or "—")
        lines.append(
            f"| {t['date']} | {t['type']} | {t['num'] or '—'} | {t['name']} | "
            f"{cls} | {fmt(t['amount'])} | {memo} |"
        )
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_customer_balance_detail(as_of_date: str = "") -> str:
    """Open invoices per customer with line detail (date, invoice #, due date,
    amount, open balance) — the drill-down behind qb_ar_aging. as_of_date:
    YYYY-MM-DD (defaults to today)."""
    as_of_date = _as_of_or_today(as_of_date)
    report = await qb_request(
        "GET", "reports/CustomerBalanceDetail", params={"report_date": as_of_date}
    )
    lines = [f"## Customer Balance Detail — as of {as_of_date}\n"]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_vendor_balance_detail(as_of_date: str = "") -> str:
    """Open bills per vendor with line detail (date, bill #, due date, amount,
    open balance) — the drill-down behind qb_ap_aging. as_of_date: YYYY-MM-DD
    (defaults to today)."""
    as_of_date = _as_of_or_today(as_of_date)
    report = await qb_request(
        "GET", "reports/VendorBalanceDetail", params={"report_date": as_of_date}
    )
    lines = [f"## Vendor Balance Detail — as of {as_of_date}\n"]
    _format_report_table(report, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Tier-2 (class / department dimensions + inventory)
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_classes() -> str:
    """List QuickBooks classes (the segment tags used for class tracking, e.g.
    program, product line, location). Empty if the company doesn't use classes."""
    res = await qb_query_all("SELECT * FROM Class MAXRESULTS 1000")
    classes = res.get("QueryResponse", {}).get("Class", [])
    if not classes:
        return (
            "No classes found. Turn on class tracking in QuickBooks "
            "(Account and Settings → Advanced → Categories) to use "
            "class-based reports like qb_sales_by_class."
        )
    lines = [
        f"## Classes ({len(classes)})\n",
        "| Class | ID | Status |",
        "|---|---|---|",
    ]
    for c in sorted(
        classes, key=lambda x: x.get("FullyQualifiedName") or x.get("Name", "")
    ):
        name = c.get("FullyQualifiedName") or c.get("Name", "?")
        lines.append(
            f"| {name} | {c.get('Id', '?')} | "
            f"{'Active' if c.get('Active') else 'Inactive'} |"
        )
    lines.append(
        "\n*To tag a transaction with a class, use qb_set_transaction_class "
        "with the class NAME — no need to copy the ID.*"
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_enable_class_tracking() -> str:
    """Turn ON class tracking for this QuickBooks company (per-line, the mode
    every class tool here reads and writes). Equivalent to Account and Settings →
    Advanced → Categories → Track classes. Reversible in QuickBooks settings;
    changes no transactions or balances. Requires a QuickBooks Online plan with
    class tracking (Plus/Advanced) — the QuickBooks error is reported verbatim
    if the plan doesn't support it. After enabling, create classes with
    qb_create_class."""
    prefs = (await qb_request("GET", "preferences")).get("Preferences", {})
    acct = prefs.get("AccountingInfoPrefs", {}) or {}
    if acct.get("ClassTrackingPerTxnLine") or acct.get("ClassTrackingPerTxn"):
        mode = "per line" if acct.get("ClassTrackingPerTxnLine") else "per transaction"
        return (
            f"Class tracking is already ON ({mode}) for this company. "
            "Use qb_create_class to add classes and qb_list_classes to see them."
        )
    if not prefs.get("Id") or prefs.get("SyncToken") is None:
        return (
            "Could not read this company's preferences (no Id/SyncToken) — "
            "unable to enable class tracking. Check the connection with "
            "qb_company_info."
        )
    body = {
        "Id": prefs["Id"],
        "SyncToken": prefs["SyncToken"],
        "sparse": True,
        "AccountingInfoPrefs": {"ClassTrackingPerTxnLine": True},
    }
    try:
        result = await qb_request("POST", "preferences", json_body=body)
    except Exception as e:
        return (
            f"QuickBooks refused the preferences update: {e}. This usually "
            "means the company's plan doesn't include class tracking "
            "(requires QuickBooks Online Plus or Advanced) — it can also be "
            "toggled manually under Account and Settings → Advanced → Categories."
        )
    updated = (result.get("Preferences", {}) or {}).get("AccountingInfoPrefs", {})
    if not updated.get("ClassTrackingPerTxnLine"):
        return (
            "QuickBooks accepted the update but class tracking does not read "
            "as enabled — verify under Account and Settings → Advanced → "
            "Categories (plan limits can silently apply)."
        )
    _audit_log("ENABLE_CLASS_TRACKING", "ClassTrackingPerTxnLine=true")
    return (
        "✅ Class tracking is now ON (per line) for this company.\n"
        "Next: create classes with qb_create_class, tag existing transactions "
        "with qb_set_transaction_class / qb_bulk_set_class, and view results "
        "with qb_profit_loss_by_class or qb_balance_sheet_by_class."
    )


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_class(name: str, parent_name: str = "") -> str:
    """Create a QuickBooks class (a class-tracking segment, e.g. a program,
    product line, or location). name: the class name. parent_name: optional —
    creates a sub-class under an existing class (resolved by name). Requires
    class tracking to be ON (qb_enable_class_tracking). Duplicate names are
    refused by QuickBooks and reported honestly."""
    name = _sanitize_input(name, "name").strip()
    if not name:
        return "name is required — what should the class be called?"
    body: dict = {"Name": name}
    if parent_name:
        parent_ref, err = await _resolve_class(class_name=parent_name)
        if err:
            return f"parent_name: {err}"
        body["SubClass"] = True
        body["ParentRef"] = {"value": parent_ref["value"]}
    try:
        result = await qb_request("POST", "class", json_body=body)
    except Exception as e:
        return (
            f"QuickBooks refused the class creation: {e}. Common causes: a "
            "class with this name already exists (qb_list_classes shows all), "
            "or class tracking is off (qb_enable_class_tracking)."
        )
    cls = result.get("Class", {})
    if not cls.get("Id"):
        return f"Class creation did not return an Id — raw response: {result}"
    full = cls.get("FullyQualifiedName") or cls.get("Name", name)
    _audit_log("CREATE_CLASS", f"name={full} id={cls['Id']}")
    return (
        f"✅ Class created: {full} (ID: {cls['Id']})\n"
        "Tag transactions with qb_set_transaction_class or sweep many at once "
        "with qb_bulk_set_class."
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_departments() -> str:
    """List QuickBooks departments/locations (the Location-tracking dimension).
    Empty if the company doesn't use location tracking."""
    res = await qb_query_all("SELECT * FROM Department MAXRESULTS 1000")
    depts = res.get("QueryResponse", {}).get("Department", [])
    if not depts:
        return (
            "No departments/locations found. Turn on location tracking in "
            "QuickBooks (Account and Settings → Advanced → Categories) to use "
            "location-based reports like qb_sales_by_department."
        )
    lines = [
        f"## Departments / Locations ({len(depts)})\n",
        "| Department | Status |",
        "|---|---|",
    ]
    for d in sorted(
        depts, key=lambda x: x.get("FullyQualifiedName") or x.get("Name", "")
    ):
        name = d.get("FullyQualifiedName") or d.get("Name", "?")
        lines.append(f"| {name} | {'Active' if d.get('Active') else 'Inactive'} |")
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_sales_by_class(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Sales broken out by class for a date range — segment/program performance.
    Dates YYYY-MM-DD (default: current year-to-date). basis: '' (QuickBooks
    default), 'cash', or 'accrual'. Requires class tracking (see qb_list_classes)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {"start_date": start_date, "end_date": end_date}
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/SalesByClassSummary", params=params)
    rows = report.get("Rows", {}).get("Row", [])
    if not rows:
        return (
            "No class-based sales found for this period. This report needs "
            "QuickBooks class tracking enabled and classes on your sales."
        )
    h = report.get("Header", {})
    lines = [
        f"## Sales by Class: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}\n"
    ]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_sales_by_department(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Sales broken out by department/location for a date range. Dates YYYY-MM-DD
    (default: current year-to-date). basis: '' (QuickBooks default), 'cash', or
    'accrual'. Requires location tracking (see qb_list_departments)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {"start_date": start_date, "end_date": end_date}
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/SalesByDepartment", params=params)
    rows = report.get("Rows", {}).get("Row", [])
    if not rows:
        return (
            "No location-based sales found for this period. This report needs "
            "QuickBooks location tracking enabled and locations on your sales."
        )
    h = report.get("Header", {})
    lines = [
        f"## Sales by Department/Location: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}\n"
    ]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_inventory_valuation(as_of_date: str = "") -> str:
    """Inventory valuation as of a date — on-hand quantity, asset value, and
    average cost per inventory item, with the total asset value. as_of_date:
    YYYY-MM-DD (defaults to today). Empty if the company doesn't track inventory."""
    as_of_date = _as_of_or_today(as_of_date)
    report = await qb_request(
        "GET",
        "reports/InventoryValuationSummary",
        params={"start_date": as_of_date, "end_date": as_of_date},
    )
    rows = report.get("Rows", {}).get("Row", [])
    if not rows:
        return (
            "No inventory found. This report needs inventory-tracked items "
            "in QuickBooks (items with 'I track quantity on hand' enabled)."
        )
    lines = [f"## Inventory Valuation — as of {as_of_date}\n"]
    _format_report_table(report, lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_vendor_expenses(
    start_date: str = "", end_date: str = "", basis: str = ""
) -> str:
    """Total spend by vendor for a date range (QuickBooks VendorExpenses report).
    Dates YYYY-MM-DD (default: current year-to-date). basis: '' (QuickBooks
    default), 'cash', or 'accrual'."""
    start_date, end_date = _ytd_range(start_date, end_date)
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "summarize_column_by": "Total",
    }
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/VendorExpenses", params=params)
    h = report.get("Header", {})
    basis_note = f" · {method} basis" if method else ""
    lines = [
        f"## Vendor Expenses: {h.get('StartPeriod','')} to {h.get('EndPeriod','')}{basis_note}\n"
    ]
    _parse_report_rows(report.get("Rows", {}).get("Row", []), lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_purchase_orders(
    start_date: str = "", end_date: str = "", status: str = ""
) -> str:
    """List purchase orders in a date range — date, PO number, vendor, amount, and
    status (Open/Closed). Dates YYYY-MM-DD (default: current year-to-date).
    status: 'Open', 'Closed', or '' for all."""
    start_date, end_date = _ytd_range(start_date, end_date)
    res = await qb_query_all(
        f"SELECT * FROM PurchaseOrder WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}'"
    )
    pos = res.get("QueryResponse", {}).get("PurchaseOrder", [])
    if status:
        pos = [p for p in pos if (p.get("POStatus", "").lower() == status.lower())]
    if not pos:
        suffix = f" (status {status})" if status else ""
        return f"No purchase orders found between {start_date} and {end_date}{suffix}."
    pos.sort(key=lambda p: p.get("TxnDate", ""), reverse=True)
    total = sum(float(p.get("TotalAmt", 0) or 0) for p in pos)
    lines = [
        f"## Purchase Orders: {start_date} to {end_date} ({len(pos)})\n",
        "| Date | PO # | Vendor | Amount | Status |",
        "|---|---|---|---|---|",
    ]
    for p in pos:
        lines.append(
            f"| {p.get('TxnDate', '?')} | {p.get('DocNumber', '—')} | "
            f"{(p.get('VendorRef') or {}).get('name', '—')} | {fmt(p.get('TotalAmt'))} | "
            f"{p.get('POStatus', '—')} |"
        )
    lines.append(f"\n**Total: {fmt(total)}**")
    return "\n".join(lines)


# ===================================================================
# PROCESSOR RECONCILIATION — Stripe → books (v1, export-based)
# ===================================================================

# Standalone balance-transaction descriptions that are PLATFORM fees (Sigma,
# Billing, Radar, ...) rather than per-charge processing fees — the ones most
# people miss, which is why their clearing account never ties.
_STRIPE_PLATFORM_FEE_HINTS = (
    "sigma",
    "billing",
    "radar",
    "connect",
    "terminal",
    "invoic",
    "atlas",
    "capital",
    "subscription",
    "financial report",
    "app",
)


def _classify_stripe(txns, scale):
    """Split a list of Stripe balance_transaction objects into GL buckets.
    Returns a dict of dollar totals + the list of unmapped rows (which must
    block the tie-out rather than be swept into revenue)."""

    def money(v):
        return round(float(v or 0) / scale, 2)

    b = {
        "gross": 0.0,
        "refunds": 0.0,
        "processing": 0.0,
        "platform": 0.0,
        "payouts": 0.0,
        "net_change": 0.0,
        "count": 0,
    }
    unmapped = []
    for t in txns:
        typ = (t.get("type") or "").lower()
        amt, fee = money(t.get("amount")), money(t.get("fee"))
        # `net` is authoritative (= amount − fee). On a stripe_fee row, `amount`
        # is the fee NET of tax and `fee` holds the sales tax, so only `net`
        # captures the full fee — always reconcile on net, never bare `amount`.
        net = money(t.get("net")) if t.get("net") is not None else round(amt - fee, 2)
        b["net_change"] += net
        b["count"] += 1
        if typ in ("charge", "payment"):
            b["gross"] += amt
            b["processing"] += fee
        elif typ in ("refund", "payment_refund", "payment_failure_refund"):
            b["refunds"] += abs(amt)
            b["processing"] += fee  # usually 0; fee refunded if any
        elif typ in ("stripe_fee", "billing", "tax_fee", "application_fee"):
            b["platform"] += abs(net)  # net = fee incl. its own sales tax
        elif typ == "payout":
            b["payouts"] += abs(amt)  # any payout fee flows via net_change
        elif typ == "adjustment":
            desc = (t.get("description") or "").lower()
            if any(h in desc for h in _STRIPE_PLATFORM_FEE_HINTS):
                b["platform"] += abs(net)
            else:
                unmapped.append(t)
        else:
            unmapped.append(t)
    b["net_change"] = round(b["net_change"], 2)
    # Net retained in the processor from activity (excludes payouts to bank).
    # By construction this equals net_change + payouts, so the Activity and
    # Tie-out sections can never disagree (they share one net computation).
    b["activity_net"] = round(
        b["gross"] - b["refunds"] - b["processing"] - b["platform"], 2
    )
    return b, unmapped


_STRIPE_API = "https://api.stripe.com/v1"


async def _stripe_get(path: str, api_key: str, params: dict = None) -> dict:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{_STRIPE_API}/{path}",
            params=params or {},
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if resp.status_code == 401:
        raise RuntimeError(
            "Stripe rejected the API key (401) — use a valid "
            "read-only restricted key."
        )
    if resp.status_code >= 400:
        try:
            msg = resp.json().get("error", {}).get("message", resp.text[:200])
        except Exception:
            msg = resp.text[:200]
        raise RuntimeError(f"Stripe API error {resp.status_code}: {msg}")
    return resp.json()


async def _fetch_stripe_activity(period: str, api_key: str):
    """Pull a month of balance_transactions + the current balance from Stripe.
    Returns (list_of_balance_transaction_dicts, current_balance_in_dollars)."""
    try:
        y, m = (int(x) for x in period.split("-")[:2])
        start = datetime(y, m, 1, tzinfo=timezone.utc)
    except (ValueError, TypeError):
        raise RuntimeError(f"period must be 'YYYY-MM' (got '{period}').")
    end = (
        datetime(y + 1, 1, 1, tzinfo=timezone.utc)
        if m == 12
        else datetime(y, m + 1, 1, tzinfo=timezone.utc)
    )
    gte, lt = int(start.timestamp()), int(end.timestamp())

    txns, starting_after = [], None
    for _ in range(200):  # guard: up to ~20k transactions
        params = {"created[gte]": gte, "created[lt]": lt, "limit": 100}
        if starting_after:
            params["starting_after"] = starting_after
        page = await _stripe_get("balance_transactions", api_key, params)
        data = page.get("data", [])
        txns.extend(data)
        if not page.get("has_more") or not data:
            break
        starting_after = data[-1].get("id")

    bal = await _stripe_get("balance", api_key)
    cents = sum(x.get("amount", 0) for x in bal.get("available", [])) + sum(
        x.get("amount", 0) for x in bal.get("pending", [])
    )
    return txns, round(cents / 100.0, 2)


def _is_current_month(period: str) -> bool:
    now = _utcnow()
    return period.strip() == f"{now.year:04d}-{now.month:02d}"


async def _clearing_balance_as_of(account_name: str, as_of: str) -> float:
    """Balance of an account as of a date, from a Trial Balance (debit − credit).
    Used as the reconciliation's *prior* clearing balance — the balance BEFORE
    the period, not the live CurrentBalance (which already reflects later
    activity). Returns 0.0 if the account has no balance / doesn't exist yet."""
    try:
        report = await qb_request(
            "GET",
            "reports/TrialBalance",
            params={"start_date": "2000-01-01", "end_date": as_of},
        )
    except Exception:
        return 0.0
    titles = [
        (c.get("ColTitle", "") or "").strip().lower()
        for c in report.get("Columns", {}).get("Column", [])
    ]
    di = titles.index("debit") if "debit" in titles else 1
    ci = titles.index("credit") if "credit" in titles else 2
    target = account_name.strip().lower()

    def _num(cell):
        try:
            return float((cell or {}).get("value", "") or 0)
        except (ValueError, TypeError):
            return 0.0

    found = [0.0]

    def walk(rows):
        for sec in rows:
            cd = sec.get("ColData", [])
            if cd:
                name = (cd[0].get("value", "") or "").strip().lower()
                # match on full name or the leaf after a ':' sub-account path
                if name == target or name.split(":")[-1].strip() == target:
                    d = _num(cd[di]) if len(cd) > di else 0.0
                    c = _num(cd[ci]) if len(cd) > ci else 0.0
                    found[0] += d - c
            nested = sec.get("Rows", {}).get("Row", [])
            if nested:
                walk(nested)

    walk(report.get("Rows", {}).get("Row", []))
    return round(found[0], 2)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_stripe_reconcile(
    period: str,
    report_json: str = "",
    dry_run: bool = True,
    income_account: str = "Sales",
    # Defaults match QBO's STOCK chart-of-accounts names — "Merchant Fees" /
    # "Refunds" missed the stock "Merchant account fees" / "Refunds to
    # customers" and offered to fork fee history into duplicate accounts
    # (user-reported).
    fee_account: str = "Merchant account fees",
    platform_fee_account: str = "Software & Apps",
    refund_account: str = "Refunds to customers",
    clearing_account: str = "Stripe Clearing",
    payout_bank_account: str = "",
    expected_ending_balance: float = 0.0,
    amounts_in_cents: bool = True,
    create_missing_accounts: bool = False,
) -> str:
    """Reconcile a month of Stripe activity into QuickBooks the right way: net
    revenue against BOTH processing fees AND platform fees (Sigma, Billing,
    Radar, ...), post a monthly journal entry through a Stripe Clearing asset
    account, and tie the clearing balance to Stripe.

    period: 'YYYY-MM'. report_json: a JSON array of Stripe balance_transaction
    objects (a dashboard/API export). Leave it empty to fetch the month LIVE
    when STRIPE_API_KEY is set in the environment (self-hosted; a read-only
    restricted key) — the current Stripe balance is used for the tie-out only
    when reconciling the current month. dry_run=True (default) proposes the
    entry without posting; set False to post. Pass expected_ending_balance
    (your Stripe balance) to assert the tie-out — a mismatch blocks posting.
    Idempotent: a period already posted (tagged [stripe:PERIOD]) is not
    duplicated. amounts_in_cents=True treats Stripe integer amounts as cents."""
    period = (period or "").strip()
    source = "export"
    live_note = ""
    if not report_json:
        api_key = os.environ.get("STRIPE_API_KEY", "").strip()
        if not api_key:
            return (
                "Provide report_json (a Stripe balance_transaction export), "
                "or set STRIPE_API_KEY in the environment to fetch the month "
                "live (self-hosted, read-only key)."
            )
        try:
            txns_live, live_balance = await _fetch_stripe_activity(period, api_key)
        except Exception as e:
            return f"Live Stripe fetch failed: {e}"
        if not txns_live:
            return f"No Stripe activity found for {period}."
        report_json = json.dumps(txns_live)
        source = "live Stripe API"
        # Stripe /balance is the CURRENT balance — only a valid period-end target
        # when reconciling the current month.
        if _is_current_month(period):
            if not expected_ending_balance:
                expected_ending_balance = live_balance
        else:
            live_note = (
                f"\n*Fetched live. Current Stripe balance {fmt(live_balance)} "
                "is not the period-end balance for a past month — pass "
                "expected_ending_balance to tie out.*"
            )

    try:
        txns = json.loads(report_json) if isinstance(report_json, str) else report_json
    except (json.JSONDecodeError, TypeError) as e:
        return f"Could not parse report_json as JSON: {e}"
    if not isinstance(txns, list) or not txns:
        return (
            "report_json must be a non-empty JSON array of Stripe "
            "balance_transaction objects."
        )

    b, unmapped = _classify_stripe(txns, 100.0 if amounts_in_cents else 1.0)

    # Prior clearing balance = the balance as of the day BEFORE the period, not
    # the live CurrentBalance (which for a past period already includes later
    # months' activity — using it made a historical tie-out reconcile against
    # today's balance instead of $0.00 at period start).
    from datetime import date as _date

    try:
        period_start = _date(int(period[:4]), int(period[5:7]), 1)
    except (ValueError, IndexError):
        return f"period must be 'YYYY-MM' (got '{period}')."
    prior_end = (period_start - timedelta(days=1)).isoformat()
    prior_clearing = await _clearing_balance_as_of(clearing_account, prior_end)
    projected_clearing = round(prior_clearing + b["net_change"], 2)

    out = [
        f"## Stripe Reconciliation — {period}",
        f"*{b['count']} balance transactions · source: {source}*"
        + (live_note or "")
        + "\n",
        "### Activity",
        f"- Gross sales: {fmt(b['gross'])}",
        f"- Refunds: ({fmt(b['refunds'])})",
        f"- Processing fees: ({fmt(b['processing'])})",
        f"- **Platform fees (Sigma/Billing/Radar/…): ({fmt(b['platform'])})**",
        f"- Net retained in Stripe: {fmt(b['activity_net'])}",
    ]
    if b["payouts"]:
        out.append(f"- Payouts to bank: ({fmt(b['payouts'])})")
    # The differentiator, made explicit:
    if b["processing"]:
        ratio = b["platform"] / b["processing"]
        out.append(
            f"\n*Platform fees are {ratio:.1f}× your processing fees — "
            "these are what most reconciliations miss.*"
        )

    # Tie-out
    out.append("\n### Tie-out")
    out.append(
        f"- Projected Stripe Clearing balance: {fmt(projected_clearing)} "
        f"(prior {fmt(prior_clearing)} as of {prior_end} + net change "
        f"{fmt(b['net_change'])})"
    )
    tie_ok = True
    if expected_ending_balance:
        tie_ok = abs(projected_clearing - expected_ending_balance) < 0.01
        mark = "✅ ties" if tie_ok else "🔴 OFF"
        out.append(
            f"- Stripe reported balance: {fmt(expected_ending_balance)} — {mark}"
        )
        if not tie_ok:
            out.append(
                f"- **Unreconciled difference: "
                f"{fmt(projected_clearing - expected_ending_balance)}** — "
                "likely an unmapped fee type or a pending/available timing "
                "difference at the period boundary."
            )
    else:
        out.append(
            "- Pass expected_ending_balance (your Stripe dashboard balance) "
            "to confirm the tie-out."
        )
    if unmapped:
        kinds = ", ".join(sorted({(t.get("type") or "?") for t in unmapped}))
        out.append(
            f"- ⚠️ {len(unmapped)} unmapped transaction(s) [{kinds}] — "
            "not booked; resolve before relying on this."
        )

    # Proposed journal entry (activity)
    debits = [
        (refund_account, b["refunds"]),
        (fee_account, b["processing"]),
        (platform_fee_account, b["platform"]),
    ]
    credits = [(income_account, b["gross"])]
    if b["activity_net"] >= 0:
        debits.append((clearing_account, b["activity_net"]))
    else:
        credits.append((clearing_account, -b["activity_net"]))
    debits = [(n, a) for n, a in debits if a > 0.005]
    credits = [(n, a) for n, a in credits if a > 0.005]

    # Resolve every account NOW — even in dry_run — so a malformed or missing
    # account name surfaces here instead of being silently echoed (or failing at
    # post time). Accounts we auto-create on posting are flagged, not errored.
    marker = f"[stripe:{period}]"
    auto_creatable = {
        clearing_account,
        income_account,
        fee_account,
        platform_fee_account,
        refund_account,
    }
    resolved_accts: dict = {}
    for n, _a in debits + credits:
        if n not in resolved_accts:
            resolved_accts[n] = await _resolve_account(n)
    map_notes, unresolved = [], []
    all_accounts_for_nearmiss = (
        (await qb_query_all("SELECT * FROM Account"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    for n in resolved_accts:
        acct, err = resolved_accts[n]
        if acct:
            qname = acct.get("FullyQualifiedName") or acct.get("Name") or n
            map_notes.append(
                f"- {n} → **{qname}**"
                + (
                    ""
                    if qname.strip().lower() == n.strip().lower()
                    else "  ⚠️ (fuzzy match — confirm this is right)"
                )
            )
        elif n in auto_creatable:
            # Token-set near-miss before EVER offering to create: "Merchant
            # Fees" must find the stock "Merchant account fees" (all requested
            # words present, any order) instead of forking history into a
            # duplicate account (user-reported).
            tokens = [t for t in n.lower().split() if t]
            near = [
                a.get("FullyQualifiedName") or a.get("Name", "")
                for a in all_accounts_for_nearmiss
                if all(t in (a.get("Name", "") or "").lower() for t in tokens)
            ]
            if len(near) == 1:
                unresolved.append(n)
                map_notes.append(
                    f"- ⚠️ {n} → not found, but **{near[0]}** matches every "
                    f"word. Re-run with the exact name to use it — nothing "
                    f"will be created while a near-match exists."
                )
            elif near:
                unresolved.append(n)
                map_notes.append(
                    f"- ⚠️ {n} → not found; {len(near)} similar accounts: "
                    + ", ".join(near[:4])
                    + ". Re-run with the exact name."
                )
            elif not create_missing_accounts:
                unresolved.append(n)
                map_notes.append(
                    f"- 🔴 {n} → not found. No similar account exists; re-run "
                    f"with create_missing_accounts=True to create it, or pass "
                    f"an existing account name."
                )
            else:
                map_notes.append(f"- {n} → _not found; will be created on posting_")
        else:
            unresolved.append(n)
            map_notes.append(f"- 🔴 {n} → {err or 'could not be resolved'}")

    # Detect ANY journal entry already in this period that touches the clearing
    # account — not only our own [stripe:PERIOD] tag — so a manually-posted
    # reconciliation isn't silently double-booked.
    period_end = (
        (
            _date(period_start.year + 1, 1, 1)
            if period_start.month == 12
            else _date(period_start.year, period_start.month + 1, 1)
        )
        - timedelta(days=1)
    ).isoformat()
    clr_acct = resolved_accts.get(clearing_account, (None, ""))[0]
    clr_id = clr_acct.get("Id") if clr_acct else None
    our_marker_seen = False
    manual_hits = []
    if clr_id:
        existing = await qb_query(
            f"SELECT * FROM JournalEntry WHERE TxnDate >= '{period_start.isoformat()}' "
            f"AND TxnDate <= '{period_end}'"
        )
        for je in existing.get("QueryResponse", {}).get("JournalEntry", []):
            touches = any(
                (
                    (l.get("JournalEntryLineDetail", {}) or {}).get("AccountRef", {})
                    or {}
                ).get("value")
                == clr_id
                for l in je.get("Line", [])
            )
            if not touches:
                continue
            if marker in (je.get("PrivateNote", "") or ""):
                our_marker_seen = True
            else:
                manual_hits.append(je.get("Id"))

    # Gap detection: the prior-balance figure assumes every earlier period is
    # posted. Previewing Aug/Sep/Oct in a row showed the SAME prior balance on
    # all three (user-reported) — name the unposted months instead.
    if clr_id:
        gap_months = []
        gy, gm = period_start.year, period_start.month
        for _back in range(6):
            gm -= 1
            if gm < 1:
                gm, gy = 12, gy - 1
            g_label = f"{gy:04d}-{gm:02d}"
            g_start = f"{g_label}-01"
            g_end = f"{g_label}-{monthrange(gy, gm)[1]:02d}"
            try:
                g_jes = await qb_query(
                    f"SELECT * FROM JournalEntry WHERE TxnDate >= '{g_start}' "
                    f"AND TxnDate <= '{g_end}'"
                )
            except Exception:
                break
            posted = any(
                f"[stripe:{g_label}]" in (je.get("PrivateNote", "") or "")
                for je in g_jes.get("QueryResponse", {}).get("JournalEntry", [])
            )
            if posted:
                break
            had_activity = any(
                (
                    (l.get("JournalEntryLineDetail", {}) or {}).get("AccountRef", {})
                    or {}
                ).get("value")
                == clr_id
                for je in g_jes.get("QueryResponse", {}).get("JournalEntry", [])
                for l in je.get("Line", [])
            )
            gap_months.append(g_label)
            if had_activity:
                break
        gap_months = [g for g in gap_months if g != period]
        if gap_months:
            out.append(
                f"\n⚠️ **Gap:** {', '.join(sorted(gap_months))} "
                "not yet posted ([stripe:…] tag not found). The projected "
                "balance above assumes they will be — post periods in order."
            )

    out.append("\n### Account mapping")
    out.extend(map_notes)

    out.append(f"\n### Proposed journal entry — {period}")
    out.append("| Account | Debit | Credit |")
    out.append("|---|---|---|")
    for n, a in debits:
        out.append(f"| {n} | {fmt(a)} | |")
    for n, a in credits:
        out.append(f"| {n} | | {fmt(a)} |")

    if our_marker_seen:
        out.append(
            f"\n⚠️ **Already reconciled:** a journal entry tagged {marker} "
            "exists for this period. Posting again would double-book."
        )
    if manual_hits:
        out.append(
            f"\n⚠️ **{len(manual_hits)} existing journal entr(y/ies) touch "
            f"'{clearing_account}' in {period}** (untagged — likely posted "
            f"manually): #{', #'.join(str(h) for h in manual_hits)}. "
            "Posting would double-book this activity."
        )
    if unresolved:
        out.append(
            f"\n🔴 **Unresolved account(s):** {', '.join(unresolved)} — "
            "correct the name(s) before posting."
        )

    if dry_run:
        blockers = []
        if not tie_ok:
            blockers.append("tie-out is off")
        if unmapped:
            blockers.append(f"{len(unmapped)} unmapped txn(s)")
        if manual_hits or our_marker_seen:
            blockers.append("an entry already exists for this period")
        if unresolved:
            blockers.append("unresolved account(s)")
        tail = f" — resolve first: {', '.join(blockers)}." if blockers else "."
        out.append(
            "\n*Dry run — nothing posted. Re-run with dry_run=false to post"
            + tail
            + "*"
        )
        return "\n".join(out)

    # ---- posting path ----
    if not tie_ok:
        return (
            "\n".join(out) + "\n\n🔴 Not posting: the clearing balance does not "
            "tie to Stripe. Resolve the difference above first."
        )
    if unmapped:
        return (
            "\n".join(out) + f"\n\n🔴 Not posting: {len(unmapped)} unmapped "
            "transaction(s). Map or remove them first."
        )
    if unresolved:
        return (
            "\n".join(out) + f"\n\n🔴 Not posting: unresolved account(s): "
            f"{', '.join(unresolved)}."
        )
    if our_marker_seen or manual_hits:
        return (
            "\n".join(out) + f"\n\n⚠️ Not posting: a journal entry already "
            f"touches '{clearing_account}' in {period} (idempotent — avoids "
            "double-booking)."
        )

    # Ensure accounts exist (create the clearing/fee accounts if missing).
    async def _ensure(name, atype, sub=""):
        acct, _ = await _resolve_account(name)
        if acct:
            return acct
        body = {"Name": name, "AccountType": atype}
        if sub:
            body["AccountSubType"] = sub
        return (await qb_request("POST", "account", json_body=body)).get("Account", {})

    resolved = {}
    for name, atype, sub in (
        (clearing_account, "Other Current Asset", "OtherCurrentAssets"),
        (income_account, "Income", "SalesOfProductIncome"),
        (fee_account, "Expense", "OtherMiscServiceCost"),
        (platform_fee_account, "Expense", "OtherMiscServiceCost"),
        (refund_account, "Income", "DiscountsRefundsGiven"),
    ):
        resolved[name] = await _ensure(name, atype, sub)

    def _line(name, amount, posting):
        a = resolved[name]
        return {
            "DetailType": "JournalEntryLineDetail",
            "Amount": round(amount, 2),
            "JournalEntryLineDetail": {
                "PostingType": posting,
                "AccountRef": {"value": a["Id"], "name": a["Name"]},
            },
        }

    je_lines = [_line(n, a, "Debit") for n, a in debits] + [
        _line(n, a, "Credit") for n, a in credits
    ]
    je = await qb_request(
        "POST",
        "journalentry",
        json_body={
            "TxnDate": f"{period}-01",
            "PrivateNote": f"Stripe reconciliation {period} {marker}",
            "Line": je_lines,
        },
    )
    je_id = je.get("JournalEntry", {}).get("Id", "?")
    out.append(f"\n✅ Posted activity journal entry #{je_id} tagged {marker}.")

    # Separate payout entry (clearing -> bank), only for real payouts.
    if b["payouts"] and payout_bank_account:
        bank = await _ensure(payout_bank_account, "Bank", "Checking")
        clr = resolved[clearing_account]
        pje = await qb_request(
            "POST",
            "journalentry",
            json_body={
                "TxnDate": f"{period}-01",
                "PrivateNote": f"Stripe payouts {period} {marker}",
                "Line": [
                    {
                        "DetailType": "JournalEntryLineDetail",
                        "Amount": b["payouts"],
                        "JournalEntryLineDetail": {
                            "PostingType": "Debit",
                            "AccountRef": {"value": bank["Id"], "name": bank["Name"]},
                        },
                    },
                    {
                        "DetailType": "JournalEntryLineDetail",
                        "Amount": b["payouts"],
                        "JournalEntryLineDetail": {
                            "PostingType": "Credit",
                            "AccountRef": {"value": clr["Id"], "name": clr["Name"]},
                        },
                    },
                ],
            },
        )
        out.append(
            f"✅ Posted payout journal entry #{pje.get('JournalEntry', {}).get('Id', '?')} "
            f"({fmt(b['payouts'])} to {payout_bank_account})."
        )
    elif b["payouts"]:
        out.append(
            f"\n*Note: {fmt(b['payouts'])} of payouts were NOT booked to the "
            "bank — pass payout_bank_account to record clearing → bank.*"
        )
    return "\n".join(out)


# ===================================================================
# CPA WORKBOOK SUPPORT — reconciliation, comparatives, tax payments, draws
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_reconciliation_status(as_of_date: str = "") -> str:
    """Bank and credit-card tie-out summary for CPA handoff: per-account book
    balance, most recent transaction date, and the Undeposited Funds balance.
    as_of_date: YYYY-MM-DD (defaults to today). Note: the QuickBooks API does
    not expose reconciliation/cleared status — this is a book-side summary."""
    from datetime import date as _date

    as_of_date = (
        _validate_date(as_of_date, "as_of_date")
        if as_of_date
        else _date.today().isoformat()
    )

    accounts = (
        (
            await qb_query(
                "SELECT * FROM Account WHERE AccountType IN ('Bank', 'Credit Card') "
                "MAXRESULTS 50"
            )
        )
        .get("QueryResponse", {})
        .get("Account", [])
    )
    if not accounts:
        return "No bank or credit-card accounts found."

    # Latest activity per account from recent purchases + deposits
    last_activity = {}
    for entity in ("Purchase", "Deposit"):
        result = await qb_query(
            f"SELECT * FROM {entity} WHERE TxnDate <= '{as_of_date}' "
            f"ORDERBY TxnDate DESC MAXRESULTS 200"
        )
        for txn in result.get("QueryResponse", {}).get(entity, []):
            ref = txn.get("AccountRef") or txn.get("DepositToAccountRef") or {}
            name = ref.get("name", "")
            d = txn.get("TxnDate", "")
            if name and d and d > last_activity.get(name, ""):
                last_activity[name] = d

    lines = [
        f"## Reconciliation Status — as of {as_of_date}\n",
        "| Account | Type | Book balance | Last transaction |",
        "|---|---|---|---|",
    ]
    for a in accounts:
        name = a.get("Name", "?")
        bal = float(a.get("CurrentBalance", 0) or 0)
        lines.append(
            f"| {name} | {a.get('AccountType', '')} | {fmt(bal)} | "
            f"{last_activity.get(name, 'no recent activity')} |"
        )

    all_accounts = (
        (await qb_query_all("SELECT * FROM Account MAXRESULTS 500"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    undeposited = [
        a for a in all_accounts if "undeposited" in (a.get("Name", "")).lower()
    ]
    for u in undeposited:
        ubal = float(u.get("CurrentBalance", 0) or 0)
        flag = " ⚠️ should be cleared before year-end" if abs(ubal) > 0.01 else " ✅"
        lines.append(f"\n**Undeposited Funds:** {fmt(ubal)}{flag}")

    lines.append(
        "\n⚠️ QuickBooks' API does not expose reconciliation status — verify "
        "each book balance against the bank statement; last-reconciled dates "
        "are visible only in QuickBooks itself."
    )
    _audit_log("RECONCILIATION_STATUS", f"as_of={as_of_date} accounts={len(accounts)}")
    return "\n".join(lines)


def _extract_report_amounts(report: dict) -> dict:
    """Flatten a QBO report's leaf rows into {line name: amount}."""
    out = {}

    def walk(rows):
        for section in rows:
            col_data = section.get("ColData", [])
            if len(col_data) >= 2:
                name = col_data[0].get("value", "")
                try:
                    out[name] = float(col_data[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    pass
            nested = section.get("Rows", {}).get("Row", [])
            if nested:
                walk(nested)
            summary = section.get("Summary", {})
            cols = summary.get("ColData", [])
            if len(cols) >= 2:
                name = cols[0].get("value", "")
                try:
                    out[name] = float(cols[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    pass

    walk(report.get("Rows", {}).get("Row", []))
    return out


def _ytd_range(start_date: str = "", end_date: str = "") -> tuple:
    """Resolve a (start, end) date range, defaulting to the current calendar
    year-to-date when either is blank — so report tools can be called with no
    arguments instead of erroring (-32602) on a missing required param."""
    from datetime import date as _d

    today = _d.today()
    start = start_date.strip() if start_date else f"{today.year}-01-01"
    end = end_date.strip() if end_date else today.isoformat()
    return start, end


def _as_of_or_today(as_of_date: str = "") -> str:
    """Resolve an as-of date, defaulting to today when blank."""
    from datetime import date as _d

    return as_of_date.strip() if as_of_date else _d.today().isoformat()


def _accounting_method(basis: str) -> str:
    """Map a 'cash'/'accrual' basis hint to the QBO accounting_method param
    ('' = QuickBooks' default). CPAs often book accrual but file cash."""
    b = (basis or "").strip().lower()
    if b in ("cash", "c"):
        return "Cash"
    if b in ("accrual", "a"):
        return "Accrual"
    return ""


def _merge_line_order(cur_keys: list, prior_keys: list) -> list:
    """Order the union of two report line sequences so a line that exists only
    in the prior year is placed next to its section siblings — right after the
    shared line it followed in the prior report — instead of being dumped at the
    end (after Net Income). Preserves the current report's order as the spine."""
    cur_set = set(cur_keys)
    # Group each prior-only line under the last shared line that preceded it.
    anchored: dict = {}
    last_shared = None
    for k in prior_keys:
        if k in cur_set:
            last_shared = k
        else:
            anchored.setdefault(last_shared, []).append(k)
    result = list(anchored.get(None, []))  # prior-only lines before any shared line
    for ck in cur_keys:
        result.append(ck)
        result.extend(anchored.get(ck, []))
    return result


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_comparative_statements(statement: str = "pl", year: int = 0) -> str:
    """Two-year comparative statement — the format CPAs read first. Renders
    current vs prior year side by side with dollar and percent change, and
    flags swings over ±30%. statement: 'pl' (Profit & Loss) or 'bs'
    (Balance Sheet). year: the CURRENT year of the pair (default: this year;
    year-to-date vs the same era isn't attempted — prior year is full-year)."""
    from datetime import date as _date

    statement = statement.lower().strip()
    if statement not in ("pl", "bs"):
        return "statement must be 'pl' (Profit & Loss) or 'bs' (Balance Sheet)."
    year = int(year) or _date.today().year
    today = _date.today()
    cur_end = today.isoformat() if year == today.year else f"{year}-12-31"

    if statement == "pl":
        cur = await qb_request(
            "GET",
            "reports/ProfitAndLoss",
            params={
                "start_date": f"{year}-01-01",
                "end_date": cur_end,
                "summarize_column_by": "Total",
            },
        )
        prior = await qb_request(
            "GET",
            "reports/ProfitAndLoss",
            params={
                "start_date": f"{year-1}-01-01",
                "end_date": f"{year-1}-12-31",
                "summarize_column_by": "Total",
            },
        )
        title = "Comparative Profit & Loss"
        period_note = (
            f"{year} through {cur_end}" if year == today.year else str(year)
        ) + f" vs {year-1} (full year)"
    else:
        cur = await qb_request(
            "GET",
            "reports/BalanceSheet",
            params={"start_date": cur_end, "end_date": cur_end},
        )
        prior = await qb_request(
            "GET",
            "reports/BalanceSheet",
            params={"start_date": f"{year-1}-12-31", "end_date": f"{year-1}-12-31"},
        )
        title = "Comparative Balance Sheet"
        period_note = f"as of {cur_end} vs {year-1}-12-31"

    cur_amts = _extract_report_amounts(cur)
    prior_amts = _extract_report_amounts(prior)
    if not cur_amts and not prior_amts:
        return f"No data available for either period ({year} / {year-1})."

    lines = [
        f"## {title}",
        f"**Periods:** {period_note}\n",
        f"| Line | {year} | {year-1} | Δ | Δ% |",
        "|---|---|---|---|---|",
    ]
    flagged = []
    seen = _merge_line_order(list(cur_amts), list(prior_amts))
    for name in seen:
        c = cur_amts.get(name)
        p = prior_amts.get(name)
        delta = (c or 0) - (p or 0)
        if p not in (None, 0):
            pct = delta / abs(p) * 100
            pct_s = f"{pct:+.0f}%"
            if abs(pct) > 30 and abs(delta) > 100:
                pct_s += " ⚠️"
                flagged.append((name, pct))
        else:
            pct_s = "new" if c not in (None, 0) else "—"
        bold = "**" if name.lower().startswith(("total", "net ", "gross")) else ""
        lines.append(
            f"| {bold}{name}{bold} | {fmt_signed(c)} | {fmt_signed(p)} | "
            f"{fmt_signed(delta)} | {pct_s} |"
        )

    if flagged:
        lines.append("\n### Swings your CPA will ask about (>±30%)")
        for name, pct in flagged[:8]:
            lines.append(f"- **{name}**: {pct:+.0f}% year over year")

    lines.append(
        "\n*Prior year is the full calendar year; the current column "
        "is year-to-date until Dec 31.*"
    )
    _audit_log("COMPARATIVE_STATEMENTS", f"stmt={statement} year={year}")
    return "\n".join(lines)


# Payees/memos that indicate income-tax payments to a tax authority.
_TAX_AUTHORITY_HINTS = (
    "irs",
    "internal revenue",
    "eftps",
    "united states treasury",
    "us treasury",
    "u.s. treasury",
    "franchise tax",
    "department of revenue",
    "dept of revenue",
    "estimated tax",
    "1040-es",
    "cra",
    "canada revenue",
    "receiver general",
    "revenu quebec",
    "revenu québec",
    "minister of finance",
)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_tax_payments_made(tax_year: str = "") -> str:
    """What you actually PAID the IRS/CRA this year — the first thing a CPA
    asks. Finds payments to tax authorities (by payee/memo) plus TaxPayment
    records (CA), totals them, and compares against the quarterly estimate.
    tax_year: YYYY, defaults to the current year."""
    from datetime import date as _date

    if not tax_year:
        tax_year = str(_date.today().year)
    start, end = f"{tax_year}-01-01", f"{tax_year}-12-31"

    found = []
    for entity in ("Purchase",):
        result = await qb_query_all(
            f"SELECT * FROM {entity} WHERE TxnDate >= '{start}' "
            f"AND TxnDate <= '{end}' MAXRESULTS 1000"
        )
        for txn in result.get("QueryResponse", {}).get(entity, []):
            payee = (txn.get("EntityRef") or {}).get("name", "")
            memo = (
                str(txn.get("PrivateNote", ""))
                + " "
                + " ".join(
                    str((l.get("Description") or "")) for l in txn.get("Line", [])
                )
            )
            blob = (payee + " " + memo).lower()
            if any(h in blob for h in _TAX_AUTHORITY_HINTS):
                found.append(
                    {
                        "date": txn.get("TxnDate", "?"),
                        "payee": payee or "(no payee)",
                        "amount": float(txn.get("TotalAmt", 0) or 0),
                    }
                )

    # CA/AU/UK: TaxPayment entity records payments against filed returns
    try:
        tp = await qb_query_all("SELECT * FROM TaxPayment MAXRESULTS 300")
        for t in tp.get("QueryResponse", {}).get("TaxPayment", []):
            d = t.get("PaymentDate") or t.get("TxnDate") or ""
            if start <= d <= end:
                found.append(
                    {
                        "date": d,
                        "payee": "Tax agency (TaxPayment)",
                        "amount": float(
                            t.get("PaymentAmount", t.get("TotalAmt", 0)) or 0
                        ),
                    }
                )
    except Exception as e:
        logger.debug(f"TaxPayment query failed: {e}")

    lines = [f"## Tax Payments Made — {tax_year}\n"]
    if not found:
        lines.append(
            "No payments to tax authorities found in the books for "
            f"{tax_year}. If you paid the IRS/CRA from an account "
            "outside QuickBooks, tell your CPA the amounts and dates."
        )
    else:
        found.sort(key=lambda x: x["date"])
        lines.append("| Date | Payee | Amount |")
        lines.append("|---|---|---|")
        total = 0.0
        for f_ in found:
            lines.append(f"| {f_['date']} | {f_['payee']} | {fmt(f_['amount'])} |")
            total += f_["amount"]
        lines.append(f"| **Total paid** | | **{fmt(total)}** |")

    lines.append(
        "\n*Verify against your IRS online account / CRA My Account — "
        "payments made outside QuickBooks won't appear here. "
        "Run qb_estimate_quarterly_tax to compare against what the "
        "estimator suggests per quarter.*"
    )
    _audit_log("TAX_PAYMENTS_MADE", f"year={tax_year} found={len(found)}")
    return "\n".join(lines)


# GeneralLedger column identity — QuickBooks tags each column with a ColKey in
# MetaData. The signed transaction amount vs the running balance must never be
# confused (summing the running balance overcounts wildly).
_GL_AMOUNT_KEYS = {"subt_nat_amount", "nat_amount", "amount", "subt_nat_home_amount"}
_GL_BALANCE_KEYS = {"rbal_nat_amount", "rbal_amount", "nat_run_bal_amount", "balance"}


def _gl_col_index(report: dict, want: set, avoid: set = frozenset()):
    """Index of the first report column whose ColKey (or title) is in ``want``,
    skipping any in ``avoid``. Falls back to the first Money column not in
    ``avoid``. Returns None if nothing matches — callers must handle that rather
    than guess a position."""
    cols = (report or {}).get("Columns", {}).get("Column", [])
    money_fallback = None
    for i, c in enumerate(cols):
        ck = next(
            (
                m.get("Value", "")
                for m in c.get("MetaData", [])
                if m.get("Name") == "ColKey"
            ),
            "",
        )
        title = (c.get("ColTitle") or "").strip().lower()
        if ck in avoid or title in avoid:
            continue
        if ck in want or title in want:
            return i
        if c.get("ColType") == "Money" and money_fallback is None:
            money_fallback = i
    return money_fallback if want & _GL_AMOUNT_KEYS else None


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_owner_draws(year: int = 0) -> str:
    """Owner's draws and contributions for the year — equity movement a CPA
    always asks about for Schedule C / T2125 filers. Summarizes activity in
    every Equity-type account. year: defaults to the current year."""
    from datetime import date as _date

    year = int(year) or _date.today().year
    start, end = f"{year}-01-01", f"{year}-12-31"

    all_accounts = (
        (await qb_query_all("SELECT * FROM Account MAXRESULTS 500"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    all_equity = [
        a for a in all_accounts if (a.get("AccountType") or "").lower() == "equity"
    ]
    # Exclude QuickBooks' SYSTEM equity accounts — Opening Balance Equity carries
    # QB's own deletion-adjustment journal entries (not owner activity), and
    # Retained Earnings is a period rollup. Including them inverts the sign of the
    # whole report on real books. Owner contributions/draws only.
    equity = [
        a
        for a in all_equity
        if (a.get("AccountSubType") or "") not in _SYSTEM_EQUITY_SUBTYPES
    ]
    excluded = [
        a
        for a in all_equity
        if (a.get("AccountSubType") or "") in _SYSTEM_EQUITY_SUBTYPES
    ]
    if not equity:
        return "No owner equity accounts found (excluding QuickBooks system equity)."

    lines = [f"## Owner's Draws & Contributions — {year}\n"]
    net = 0.0
    any_rows = False
    reconciled_all = True
    did_crosscheck = False
    for acct in equity:
        report = await qb_request(
            "GET",
            "reports/GeneralLedger",
            params={"start_date": start, "end_date": end, "account": acct.get("Id")},
        )

        # A real GeneralLedger row has an AMOUNT column (the signed transaction)
        # and a running-BALANCE column. Sum the AMOUNT — summing the running
        # balance (which grows with every row) massively overcounts. Resolve the
        # columns from the report's own metadata; a simplified shape with no
        # metadata (demo/tests: [Date, Description, Amount]) has the amount last.
        if (report or {}).get("Columns", {}).get("Column"):
            amount_idx = _gl_col_index(report, _GL_AMOUNT_KEYS, avoid=_GL_BALANCE_KEYS)
            bal_idx = _gl_col_index(report, _GL_BALANCE_KEYS)
            date_idx = _gl_col_index(report, {"tx_date", "date"}) or 0
            memo_idx = _gl_col_index(report, {"memo", "name", "txn_type"})
            if memo_idx is None:
                memo_idx = 1
            if amount_idx is None:
                lines.append(
                    f"### {acct.get('Name', '?')}\n  ⚠️ Could not identify the "
                    "amount column in this GeneralLedger report — skipped rather "
                    "than risk a wrong figure."
                )
                reconciled_all = False
                continue
        else:
            date_idx, memo_idx, amount_idx, bal_idx = 0, 1, -1, None

        # Collect leaf rows belonging to THIS account's section (the live API
        # filters by account; demo returns the full GL, so match the header).
        acct_rows = []
        opening = ending = None

        def collect(sections):
            nonlocal opening, ending
            for s in sections:
                hdr = (s.get("Header", {}).get("ColData") or [{}])[0].get("value", "")
                nested = s.get("Rows", {}).get("Row", [])
                if hdr == acct.get("Name") and nested:
                    for leaf in nested:
                        cd = leaf.get("ColData", [])
                        if len(cd) <= amount_idx:
                            continue
                        label0 = (
                            cd[date_idx].get("value", "") if date_idx < len(cd) else ""
                        )
                        raw = cd[amount_idx].get("value", "")
                        # Running balance, if present, for an independent cross-check.
                        if bal_idx is not None and bal_idx < len(cd):
                            try:
                                bv = float(cd[bal_idx].get("value", "") or "")
                                if opening is None and not raw:
                                    opening = bv  # "Beginning Balance" row
                                ending = bv  # last seen wins
                            except ValueError:
                                pass
                        # Skip non-transaction rows (Beginning Balance / totals have
                        # no amount value).
                        try:
                            amt = float(raw or "")
                        except ValueError:
                            continue
                        desc = (
                            cd[memo_idx].get("value", "")
                            if memo_idx is not None and memo_idx < len(cd)
                            else ""
                        )
                        acct_rows.append((label0, desc, amt))
                elif nested:
                    collect(nested)

        collect(report.get("Rows", {}).get("Row", []))
        if not acct_rows:
            continue
        any_rows = True
        acct_net = round(sum(v for _, _, v in acct_rows), 2)
        net += acct_net
        lines.append(f"### {acct.get('Name', '?')}")
        for d, desc, v in acct_rows:
            direction = "contribution" if v > 0 else "draw"
            label = f"{d} — {desc}" if desc else (d or desc or "entry")
            lines.append(f"  {label}: {fmt_signed(v)} ({direction})")
        lines.append(f"  **Account net: {fmt_signed(acct_net)}**")
        # Audit cross-check: the summed transactions must equal the balance change
        # (ending − opening running balance). If they disagree, say so — never
        # present a figure that doesn't tie out.
        if opening is not None and ending is not None:
            did_crosscheck = True
            bal_change = round(ending - opening, 2)
            if abs(bal_change - acct_net) > 0.01:
                reconciled_all = False
                lines.append(
                    f"  ⚠️ Does not tie to the balance change "
                    f"({fmt_signed(bal_change)}) — review this account."
                )
    if not any_rows:
        lines.append(
            "No equity activity recorded this year. Draws taken "
            "outside QuickBooks should be reported to your CPA "
            "directly."
        )
    else:
        label = "net contribution" if net >= 0 else "net draw"
        lines.append(f"\n**Net owner activity: {fmt_signed(round(net, 2))}** ({label})")
        if did_crosscheck and reconciled_all:
            lines.append(
                "*Every account's transactions tie to its balance change "
                "(audit cross-check passed).*"
            )

    if excluded:
        names = ", ".join(
            f"{a.get('Name', '?')} ({a.get('AccountSubType', '')})" for a in excluded
        )
        lines.append(
            f"\n*Excluded QuickBooks system equity (not owner activity): " f"{names}.*"
        )

    lines.append(
        "\n*Draws are not business expenses — they reduce owner's "
        "equity. Your CPA reconciles this against the balance sheet. "
        "Positive = owner put money in (contribution); negative = took "
        "money out (draw).*"
    )
    _audit_log(
        "OWNER_DRAWS",
        f"year={year} net={fmt(round(net, 2))} "
        f"reconciled={reconciled_all} excluded={len(excluded)}",
    )
    return "\n".join(lines)


# ===================================================================
# REPORTS — Accounts Receivable Aging
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_ar_aging(as_of_date: str = "") -> str:
    """Generate an Accounts Receivable Aging report. Date in YYYY-MM-DD (defaults to today). Shows what customers owe you, grouped by how overdue."""
    as_of_date = _as_of_or_today(as_of_date)
    report = await qb_request(
        "GET",
        "reports/AgedReceivables",
        params={
            "date_macro": "",
            "start_date": as_of_date,
            "end_date": as_of_date,
        },
    )

    lines = [f"## Accounts Receivable Aging as of {as_of_date}\n"]
    rows = report.get("Rows", {}).get("Row", [])
    _parse_report_rows(rows, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Accounts Payable Aging
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_ap_aging(as_of_date: str = "") -> str:
    """Generate an Accounts Payable Aging report. Date in YYYY-MM-DD (defaults to today). Shows what you owe vendors, grouped by how overdue."""
    as_of_date = _as_of_or_today(as_of_date)
    report = await qb_request(
        "GET",
        "reports/AgedPayables",
        params={
            "date_macro": "",
            "start_date": as_of_date,
            "end_date": as_of_date,
        },
    )

    lines = [f"## Accounts Payable Aging as of {as_of_date}\n"]
    rows = report.get("Rows", {}).get("Row", [])
    _parse_report_rows(rows, lines)
    return "\n".join(lines)


# ===================================================================
# REPORTS — Tax Summary (Schedule C)
# ===================================================================

# ---------------------------------------------------------------------------
# Shared Schedule C expense mapping. Word-boundary matching with specific rules
# FIRST, so accounts are never mis-mapped by substring — the bugs this fixes:
# "car" inside "Credit Card" -> Line 9, "tax" inside "Taxis" -> Line 23, and
# generic "interest" swallowing mortgage vs. credit-card interest. Both
# qb_schedule_c and qb_schedule_c_detailed use this so they can never disagree,
# and both read P&L period activity (not balance-sheet balances).
# ---------------------------------------------------------------------------
import re as _re  # re is otherwise imported lazily deeper in this module

# Account -> tax-line classification now lives in the canonical taxonomy
# (tax_tables.classify_account): keyed on the QuickBooks AccountSubType enum,
# with a word-boundary name fallback, anchored to IRS Schedule C / CRA GIFI
# codes and gated by the tax-data control plane. See _map_expenses_to_schedule_c.


def _extract_pl_expense_accounts(pl_result: dict) -> dict:
    """{account_name: amount} for the P&L Expenses section, reconciled at EVERY
    tree level (period activity, not balances). Leaf rows contribute their own
    amount; a PARENT account with sub-accounts contributes anything posted
    directly to it — i.e. ``parent_summary − Σ(children)``. Without this, amounts
    booked straight to a parent (a user picks "Travel", not "Travel:Hotels") are
    silently dropped from Schedule C.

    Keys of accounts nested under a sub-parent are PARENT-QUALIFIED (e.g.
    'Home office:Repairs & maintenance'), matching QuickBooks' FullyQualifiedName.
    This keeps two accounts that share a leaf name ('Repairs & maintenance' under
    'Home office' vs. a standalone one) DISTINCT — otherwise they merge into one
    entry and get one treatment, so home routing over- or under-claims. Shared so
    both Schedule C tools + T2125 + tax summary reconcile to the P&L."""
    out: dict = {}

    def walk(rows, parent_path=""):
        """Record leaves + parent residuals; return the summed total of `rows`.
        ``parent_path`` is the FQN of the enclosing sub-parent ('' at top level)."""
        total = 0.0
        for section in rows or []:
            nested = section.get("Rows", {}).get("Row", [])
            col = section.get("ColData", [])
            if nested:
                hdr = section.get("Header", {}).get("ColData", [{}]) or [{}]
                name = hdr[0].get("value", "")
                this_path = f"{parent_path}:{name}" if parent_path and name else name
                children_sum = walk(nested, this_path)
                summ = section.get("Summary", {}).get("ColData", [])
                try:
                    grp_total = (
                        float(summ[-1].get("value", "0") or 0)
                        if len(summ) >= 2
                        else children_sum
                    )
                except (ValueError, TypeError):
                    grp_total = children_sum
                residual = round(
                    grp_total - children_sum, 2
                )  # posted to the parent itself
                if name and abs(residual) > 0.005:
                    out[this_path] = out.get(this_path, 0.0) + residual
                total += grp_total
            elif len(col) >= 2:
                name = col[0].get("value", "")
                key = f"{parent_path}:{name}" if parent_path and name else name
                try:
                    val = float(col[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    val = 0.0
                if name and val != 0:
                    out[key] = out.get(key, 0.0) + val
                total += val
        return round(total, 2)

    for section in pl_result.get("Rows", {}).get("Row", []):
        header = section.get("Header", {}).get("ColData", [{}])
        if header and "expense" in header[0].get("value", "").lower():
            walk(section.get("Rows", {}).get("Row", []))
    return out


def _pl_income_breakdown(pl_result: dict, name_to_subtype: dict = None):
    """Split a P&L into Schedule C income lines:
    ``(gross_receipts, returns_and_allowances, cogs, other_income)``.

    Operating-Income accounts: a leaf is a return/allowance when its
    AccountSubType is ``DiscountsRefundsGiven`` (authoritative) or, absent a
    subtype, when the amount is negative (sign heuristic). Everything else is
    gross receipts (Line 1). 'Other Income' (interest, etc.) is Line 6, NOT
    gross receipts. COGS is Line 4. (The old code read section summaries in a
    loop, so 'Total Other Income' overwrote 'Total Income' and Sales/Refunds
    were dropped.)"""
    gross = returns = cogs = other = 0.0
    subs = name_to_subtype or {}

    def leaf_values(rows):
        for section in rows or []:
            nested = section.get("Rows", {}).get("Row", [])
            col = section.get("ColData", [])
            if not nested and len(col) >= 2:
                try:
                    yield float(col[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    yield 0.0
            if nested:
                yield from leaf_values(nested)

    def leaf_items(rows):
        for section in rows or []:
            nested = section.get("Rows", {}).get("Row", [])
            col = section.get("ColData", [])
            if not nested and len(col) >= 2:
                try:
                    yield col[0].get("value", ""), float(col[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    yield col[0].get("value", ""), 0.0
            if nested:
                yield from leaf_items(nested)

    for section in pl_result.get("Rows", {}).get("Row", []):
        header = (
            (section.get("Header", {}).get("ColData", [{}]) or [{}])[0]
            .get("value", "")
            .strip()
            .lower()
        )
        summ = section.get("Summary", {}).get("ColData", [])
        summ_label = (summ[0].get("value", "") if summ else "").strip().lower()
        total = 0.0
        if len(summ) >= 2:
            try:
                total = float(summ[-1].get("value", "0") or 0)
            except (ValueError, TypeError):
                total = 0.0

        # Classify by header OR summary label, so this works on both real QBO
        # reports (Header "Income" + leaf rows) and summary-only reports.
        # Order matters: Other Income / COGS first (their labels also contain
        # "income"/"cost"), then operating Income by an exact match.
        # Skip "Net ..." roll-up rows: 'Net Other Income' CONTAINS 'other income'
        # as a substring, so without this guard the Other-Income amount is counted
        # a second time (once for the section, once for its Net roll-up).
        is_net = header.startswith("net ") or summ_label.startswith("net ")
        is_other = not is_net and (
            "other income" in header or "other income" in summ_label
        )
        is_cogs = not is_net and (
            "cost of goods" in header
            or "cost of goods" in summ_label
            or header == "cogs"
        )
        is_income = not is_net and (header == "income" or summ_label == "total income")

        nested = section.get("Rows", {}).get("Row", [])

        def _section_total():
            # Sum leaf rows when detail is present (avoids double-counting a
            # section's own summary against its parent's); fall back to the
            # section summary for summary-only reports.
            leaves = list(leaf_values(nested))
            return round(sum(leaves), 2) if leaves else total

        if is_other:
            other += _section_total()
        elif is_cogs:
            cogs += _section_total()
        elif is_income:
            items = list(leaf_items(nested))
            if items:  # detail present — subtype, then sign
                for nm, v in items:
                    st = subs.get(nm, "")
                    if st == "DiscountsRefundsGiven" or (not st and v < 0):
                        returns += abs(v)
                    else:
                        gross += v
            else:  # summary only — treat as net receipts
                gross += total
    return round(gross, 2), round(returns, 2), round(cogs, 2), round(other, 2)


def _pl_expense_total(pl_result: dict) -> float:
    """Reconciliation target for Schedule C Line 28: BOTH 'Total Expenses' AND
    'Total Other Expenses'. Schedule C maps Other Expenses too (depreciation,
    home office, vehicle), so comparing against operating expenses alone
    false-alarms on every book with a depreciation/home-office/vehicle line."""
    total = 0.0
    for section in pl_result.get("Rows", {}).get("Row", []):
        summary = section.get("Summary", {}).get("ColData", [])
        if len(summary) < 2:
            continue
        label = summary[0].get("value", "").lower()
        if "expense" in label and "net" not in label:  # skip 'Net ... Income'
            try:
                total += abs(float(summary[-1].get("value", "0") or 0))
            except (ValueError, TypeError):
                pass
    return round(total, 2)


def _account_alloc(
    name: str,
    line: str,
    flags: list,
    profile: dict,
    vehicle_lines: tuple = ("9",),
    allow_standard_mileage: bool = True,
):
    """Taxpayer allocation treatment for one account, from the profile. Returns
    ``(treatment, pct, basis)`` where treatment is:
    - 'home_indirect' — a home-office account → routed to Form 8829 (Line 30);
    - 'mileage_excluded' — a vehicle account when the standard-mileage method is
      chosen (actual vehicle expenses are replaced by miles × rate);
    - 'line' — normal, with ``pct`` the business-use fraction (1.0 = 100%)."""
    p = profile or {}
    if "home_8829" in flags:
        return "home_indirect", 1.0, ""
    if line in vehicle_lines:
        veh = p.get("vehicle") or {}
        method = veh.get("method")
        # Standard mileage is a US-only method; Canada uses business-use % of
        # actual motor-vehicle expenses, so there SM collapses to the percentage.
        if method == "standard_mileage" and allow_standard_mileage:
            return "mileage_excluded", 0.0, "standard mileage used"
        if method in ("actual", "standard_mileage"):
            pct = float(veh.get("percentage", 1.0) or 1.0)
            return "line", pct, f"vehicle {pct * 100:.0f}% business use"
        return "line", 1.0, ""
    # Profiles store LEAF names ('Cell phone'); the mapper key may now be the
    # fully-qualified name ('Communications:Cell phone'). Match on either so a
    # configured % is never silently ignored (that would over-claim).
    allocs = p.get("account_allocations") or {}
    acc = allocs.get(name) or allocs.get(name.rsplit(":", 1)[-1])
    if acc:
        try:
            pct = float(acc.get("percentage", 1.0))
        except (ValueError, TypeError):
            pct = 1.0
        return "line", pct, (acc.get("basis_note") or "per allocation profile")
    return "line", 1.0, ""


def _map_expenses_to_schedule_c(
    expense_accounts: dict,
    name_to_subtype: dict = None,
    profile: dict = None,
    name_to_fqn: dict = None,
    jurisdiction: str = "US",
):
    """Classify → ALLOCATE (taxpayer %) → LIMIT (statutory %). Returns a dict:
    ``lines`` (per-line buckets; each account tuple is
    (name, full, allocated, deductible, pct, basis, factor, cite)),
    ``home_indirect`` [(name, amt)] for the home-office form, ``mileage_excluded``
    [(name, amt)] for the standard-mileage method (US only), and
    ``alloc_candidates`` (accounts at 100% that likely need an allocation). One
    code path for US Schedule C and CA T2125 — only the line numbers differ.
    Nothing is dropped — every routing is reported."""
    from collections import defaultdict

    juris = "US" if str(jurisdiction).upper() == "US" else "CA"
    # Jurisdiction-specific line numbers: vehicle (US 9 / CA 9281) and the
    # mixed-use accounts that most often need a business-use % (US utilities 25 /
    # CA utilities 9220), for the "you haven't set an allocation" warning.
    vehicle_lines = ("9",) if juris == "US" else ("9281",)
    candidate_lines = ("25", "9") if juris == "US" else ("9220", "9281")
    allow_sm = juris == "US"
    subs = name_to_subtype or {}
    fqns = name_to_fqn or {}
    # Accounts the taxpayer has explicitly designated as home-indirect (e.g. an
    # electricity account that's really a home cost) — routed to Form 8829 even
    # when neither the name nor the parent chain says "home".
    designated_home = set((profile or {}).get("home_office", {}).get("accounts") or [])
    # Every profile key we EXPECT to match an account this run — so we can warn
    # loudly when a configured allocation matches nothing (a leaf/FQN mismatch, a
    # typo, or a deleted account). A silent non-match over-claims AND lies ("not
    # configured"), which is worse than either alone.
    configured_keys = (
        set((profile or {}).get("account_allocations") or {}) | designated_home
    )
    seen_ids: set = set()
    sc = defaultdict(
        lambda: {
            "amount": 0.0,
            "deductible": 0.0,
            "accounts": [],
            "nondeductible": False,
            "limit_factor": 1.0,
            "limit_cite": "",
            "line": "",
            "allocated": False,
        }
    )
    home_indirect, mileage_excluded, alloc_candidates = [], [], []
    for name, amount in expense_accounts.items():
        amt = abs(amount)
        subtype = subs.get(name, "")
        line, desc, flags = classify_account(name, subtype, juris)
        leaf = name.rsplit(":", 1)[-1]
        fqn = fqns.get(name, name)
        seen_ids.update((name, leaf, fqn))
        # Home-office detection, in the v3.14 taxonomy's resolution order:
        #   1. AccountSubType in QB's home-office family (authoritative) — catches
        #      the case a bare leaf name can't ('Repairs & maintenance');
        #   2. FullyQualifiedName parent chain ('Home office:Property taxes') —
        #      catches members whose subtype is generic (mortgage → InterestPaid);
        #   3. explicit taxpayer designation (home_office_accounts).
        # The extractor's keys are already parent-qualified, so two accounts that
        # share a leaf name no longer collide into one treatment. Designation
        # matches on full name, FQN, OR leaf (profiles store the leaf name).
        if (
            is_home_office_subtype(subtype)
            or is_home_office_account(fqn)
            or is_home_office_account(name)
            or name in designated_home
            or fqn in designated_home
            or leaf in designated_home
        ) and "home_8829" not in flags:
            flags = list(flags) + ["home_8829"]
        treatment, pct, basis = _account_alloc(
            name, line, flags, profile, vehicle_lines, allow_sm
        )
        if treatment == "home_indirect":
            home_indirect.append((name, amt))
            continue
        if treatment == "mileage_excluded":
            mileage_excluded.append((name, amt))
            continue
        factor, cite = line_limitation(line, juris)
        allocated = round(amt * pct, 2)
        ded = round(allocated * factor, 2)
        key = (
            f"Non-deductible — {desc}"
            if line.startswith("NONDED")
            else f"Line {line} — {desc}"
        )
        b = sc[key]
        b["line"] = line
        b["amount"] += amt
        b["deductible"] += ded
        b["accounts"].append((name, amt, allocated, ded, pct, basis, factor, cite))
        b["limit_factor"] = factor
        b["limit_cite"] = cite
        if pct < 0.999:
            b["allocated"] = True
        if "nondeductible" in flags:
            b["nondeductible"] = True
        if pct >= 0.999 and factor >= 0.999 and line in candidate_lines:
            alloc_candidates.append((name, key))
    # Configured allocations that matched no account this run — surfaced loudly so
    # a mismatch never silently over-claims under a false "not configured".
    unmatched_config = sorted(k for k in configured_keys if k not in seen_ids)
    return {
        "lines": sc,
        "home_indirect": home_indirect,
        "mileage_excluded": mileage_excluded,
        "alloc_candidates": alloc_candidates,
        "unmatched_config": unmatched_config,
    }


def _form8829(indirect_total: float, biz_pct: float, tentative_profit: float):
    """Form 8829 business-use-of-home deduction with the gross-income limitation.
    Returns ``(allowed, carryforward, tentative)``. Line 30 ≤ tentative profit
    (Line 29); the excess carries forward — it can't create or increase a loss."""
    tentative = round(indirect_total * biz_pct, 2)
    allowed = round(min(tentative, max(0.0, tentative_profit)), 2)
    return allowed, round(tentative - allowed, 2), tentative


# Jurisdiction-specific labels so ONE renderer serves US Schedule C and CA T2125.
# Only line numbers / form names differ; the allocate→limit→home→reconcile logic
# is identical. Canada's business-use-of-home (line 9945) has the same loss
# limitation + carryforward as Form 8829, so _form8829 is reused verbatim.
_JURIS_RENDER = {
    "US": {
        "sched": "Schedule C",
        "total_line": "Line 28 — Total expenses",
        "home_line": "Line 30 — Home office (Form 8829)",
        "home_form": "Form 8829",
        "income_ref": "Line 29",
        "net_line": "Line 31 — Net profit (loss)",
        "meals_eg": "meals §274(n)",
        "supports_mileage": True,
        "loss": "NOL",
        "loss_note": "This {amt} loss offsets your other income on Form 1040 this year (§461(l) limits apply); it is a carryforward only if total taxable income goes negative.",
    },
    "CA": {
        "sched": "T2125",
        "exp_header": "### Part 4 — Expenses",
        "total_line": "Line 9368 — Total expenses",
        "home_line": "Line 9945 — Business-use-of-home",
        "home_form": "business-use-of-home",
        "income_ref": "Line 9369",
        "net_line": "Line 9369 — Net income (loss)",
        "meals_eg": "meals ITA s.67.1",
        "supports_mileage": False,
        "loss": "loss",
        "loss_note": "This {amt} non-capital loss may be applied to other income "
        "(carry back 3 years / forward 20).",
    },
}


def _append_home_office_comparison(lines: list, comp: dict, chosen_method: str) -> None:
    """Show the simplified-vs-actual home-office choice with the nuances that flip
    it: the gross-income cap, the carryforward (actual carries, simplified is lost
    per Pub 587 — so a smaller actual number can be worth more in a loss year), and
    the depreciation / §1250 recapture trade-off. Only shown when the profile has
    the inputs for at least one method."""
    if not comp:
        return
    s, a = comp["simplified"], comp["actual"]
    lines.append("\n### Home-office method — simplified vs. actual (Form 8829)")
    lines.append(
        f"  - **Simplified:** {comp['office_sqft']:.0f} sq ft × $5 (max 300) = "
        f"{fmt(s['gross'])} → **{fmt(s['allowed'])}** this year"
        + (
            " (excess is permanently LOST — Pub 587, no carryover)"
            if s["gross"] - s["allowed"] > 0.005
            else ""
        )
    )
    lines.append(
        f"  - **Actual:** {fmt(a['gross'])} tentative → **{fmt(a['allowed'])}** this year"
        + (
            f", {fmt(a['carry'])} carries forward to a future profit year"
            if a["carry"] > 0.005
            else ""
        )
    )
    if comp["at_a_loss"]:
        lines.append(
            "  - **At a loss, both cap to $0 this year** — but *actual* is worth more: "
            f"its {fmt(a['gross'])} tentative carries forward, while simplified's "
            f"{fmt(s['gross'])} is lost. Prefer the actual method in a loss year."
        )
    elif s["allowed"] > a["allowed"] + 0.005:
        lines.append(
            f"  - This year, **simplified wins by {fmt(s['allowed'] - a['allowed'])}** on the "
            "recorded numbers. But the actual base is often incomplete (partial-year "
            "utilities/insurance/mortgage) — a full-year base can flip this."
        )
    elif a["allowed"] > s["allowed"] + 0.005:
        lines.append(
            f"  - This year, **actual wins by {fmt(a['allowed'] - s['allowed'])}**."
        )
    lines.append(
        "  - *Actual also permits depreciating the business share of the home (more "
        "deduction now), but that creates §1250 recapture (taxed up to 25% on "
        "depreciation taken — whether or not you claimed it) when you sell. Simplified "
        "avoids recapture. A judgment call for the taxpayer/CPA.*"
    )
    lines.append(
        f"  - *Currently configured: **{chosen_method}** method. Change with "
        "qb_allocation_profile (home_office_method) — set it to match the filed return.*"
    )


def _schedule_c_totals(
    res: dict,
    profile: dict,
    tax_year,
    gross_income: float,
    supports_mileage: bool = True,
) -> dict:
    """Canonical Line 28 (total expenses), home-office allowed + carryforward, and
    Line 31 (net) from a mapped result. THE single source of these totals — shared
    by _render_schedule_c_expenses AND qb_deduction_finder so they can never
    diverge. Non-deductible buckets are EXCLUDED from Line 28 (they are not
    deductions — counting them overstates expenses and the loss)."""
    profile = profile or {}
    pl_deductible = round(
        sum(
            b["deductible"] for b in res["lines"].values() if not b.get("nondeductible")
        ),
        2,
    )
    mileage_ded = 0.0
    veh = profile.get("vehicle") or {}
    if supports_mileage and veh.get("method") == "standard_mileage":
        rate, _n = tax_value_or_latest("STD_MILEAGE_CENTS", int(tax_year))
        mileage_ded = round(float(veh.get("business_miles", 0) or 0) * rate / 100.0, 2)
    line28 = round(pl_deductible + mileage_ded, 2)
    home_indirect_total = round(sum(a for _, a in res["home_indirect"]), 2)
    income_before_home = round(gross_income - line28, 2)
    ho = profile.get("home_office") or {}
    method = (ho.get("method") or "actual").lower()
    pct = float(ho.get("percentage") or 0)
    office_sqft = float(ho.get("office_sqft") or 0)
    limit = max(0.0, income_before_home)  # Line 30 ≤ tentative profit (both methods)

    # BOTH methods, income-limited — so the tools can show the real choice:
    #  · Simplified: $5 × min(office sqft, 300); the gross-income excess is LOST
    #    (Pub 587 — no carryover), and the actual home costs are NOT on Schedule C.
    #  · Actual (Form 8829): business % × real home costs; the excess CARRIES
    #    FORWARD to offset a future year — which is why, in a loss year, the
    #    smaller actual number can be worth more than simplified's larger one.
    simp_gross = (
        round(
            _HOME_OFFICE_SIMPLIFIED["rate_per_sqft"]
            * min(office_sqft, _HOME_OFFICE_SIMPLIFIED["max_sqft"]),
            2,
        )
        if office_sqft
        else 0.0
    )
    simp_allowed = round(min(simp_gross, limit), 2)
    act_allowed, act_carry, act_gross = (0.0, 0.0, 0.0)
    if home_indirect_total > 0.005 and pct > 0:
        act_allowed, act_carry, act_gross = _form8829(
            home_indirect_total, pct, income_before_home
        )

    if method == "simplified":
        # Simplified Line 30 is a FORMULA add (like standard mileage) — not sourced
        # from the P&L home accounts, which stay personal/Schedule A. So it is NOT
        # part of P&L conservation (home_from_pl=False).
        home_allowed, ho_carry, home_from_pl = simp_allowed, 0.0, False
    else:
        home_allowed, ho_carry, home_from_pl = act_allowed, act_carry, True

    net = round(income_before_home - home_allowed, 2)
    comparison = None
    if simp_gross > 0.005 or act_gross > 0.005:
        comparison = {
            "office_sqft": office_sqft,
            "pct": pct,
            "simplified": {"gross": simp_gross, "allowed": simp_allowed, "carry": 0.0},
            "actual": {
                "gross": round(act_gross, 2),
                "allowed": round(act_allowed, 2),
                "carry": round(act_carry, 2),
            },
            "at_a_loss": limit <= 0.005,
        }
    return {
        "line28": line28,
        "deductible_operating": pl_deductible,
        "mileage_ded": mileage_ded,
        "home_indirect_total": home_indirect_total,
        "home_allowed": round(home_allowed, 2),
        "ho_carry": round(ho_carry, 2),
        "home_method": method,
        "home_from_pl": home_from_pl,
        "home_comparison": comparison,
        "net": net,
    }


def _render_schedule_c_expenses(
    res: dict,
    profile: dict,
    tax_year,
    gross_income: float,
    pl_total: float,
    lines: list,
    jurisdiction: str = "US",
) -> float:
    """Append the expense section (allocated + limited lines, standard mileage,
    the home-office form with the income limit + carryforward, totals,
    non-deductibles, and the allocation warning) to ``lines``. Enforces the
    conservation invariant (every P&L dollar in a reported bucket). Returns the
    net profit. Shared by qb_schedule_c, qb_schedule_c_detailed, and
    qb_t2125_summary so the jurisdictions never disagree — only line labels
    differ (see _JURIS_RENDER)."""
    profile = profile or {}
    L = _JURIS_RENDER["US" if str(jurisdiction).upper() == "US" else "CA"]
    sc = res["lines"]

    def _sort(item):
        m = _re.search(r"Line (\d+)([a-z]?)", item[0])
        return (int(m.group(1)) if m else 999, m.group(2) if m else "")

    lines.append(L.get("exp_header", "### Expenses:"))
    pl_deductible = stat_disallowed = alloc_disallowed = nondeduct_total = 0.0
    nondeduct = []
    for key, d in sorted(sc.items(), key=_sort):
        if d.get("nondeductible"):
            nondeduct.append((key, d))
            nondeduct_total += d["amount"]
            continue
        lines.append(f"\n**{key}: {fmt(round(d['deductible'], 2))}**")
        for name, full, alloc, ded, pct, basis, factor, cite in d["accounts"]:
            expr = fmt(full)
            if pct < 0.999:
                expr += f" × {pct * 100:.0f}% ({basis})"
            if factor < 0.999:
                expr += f" × {factor * 100:.0f}% ({cite})"
            if pct < 0.999 or factor < 0.999:
                expr += f" = {fmt(ded)}"
            lines.append(f"  - {name}: {expr}")
            pl_deductible += ded
            alloc_disallowed += round(full - alloc, 2)
            stat_disallowed += round(alloc - ded, 2)

    # Authoritative totals from the SHARED helper (the single source of Line 28 /
    # home / Line 31 — qb_deduction_finder uses the same, so they can't diverge).
    T = _schedule_c_totals(res, profile, tax_year, gross_income, L["supports_mileage"])
    mileage_ded = T["mileage_ded"]
    mileage_excluded_total = round(sum(a for _, a in res["mileage_excluded"]), 2)
    veh = profile.get("vehicle") or {}
    if mileage_ded > 0.005:
        rate, _note = tax_value_or_latest("STD_MILEAGE_CENTS", int(tax_year))
        miles = float(veh.get("business_miles", 0) or 0)
        lines.append(
            f"\n**Line 9 — Car and truck (standard mileage): {fmt(mileage_ded)}**"
        )
        lines.append(
            f"  - {miles:,.0f} business miles × ${rate / 100:.3f}/mi = {fmt(mileage_ded)}"
        )
        if mileage_excluded_total:
            lines.append(
                f"  - *actual vehicle expenses of {fmt(mileage_excluded_total)} are "
                "excluded — you cannot deduct both*"
            )

    total_expenses = T["line28"]
    lines.append(f"\n**{L['total_line']}: {fmt(total_expenses)}**")

    # Home office → the home line. Method-aware: 'actual' (Form 8829, business % of
    # real home costs, excess carries forward) or 'simplified' ($5/sqft, excess
    # LOST). Line 30 ≤ income before home in both.
    home_indirect_total = T["home_indirect_total"]
    income_before_home = round(gross_income - total_expenses, 2)
    ho = profile.get("home_office") or {}
    method = T["home_method"]
    ho_allowed = T["home_allowed"]
    ho_carry = T["ho_carry"]
    ho_personal = 0.0
    if method == "simplified" and ho.get("office_sqft"):
        sqft = min(float(ho["office_sqft"]), _HOME_OFFICE_SIMPLIFIED["max_sqft"])
        lines.append(f"\n**{L['home_line']} — simplified: {fmt(ho_allowed)}**")
        lines.append(
            f"  - {sqft:.0f} sq ft × ${_HOME_OFFICE_SIMPLIFIED['rate_per_sqft']:.0f}/sq ft "
            f"(max {_HOME_OFFICE_SIMPLIFIED['max_sqft']}) = "
            f"{fmt(_HOME_OFFICE_SIMPLIFIED['rate_per_sqft'] * sqft)}"
            + (
                f", capped at income before home {fmt(max(0.0, income_before_home))}"
                if ho_allowed < _HOME_OFFICE_SIMPLIFIED["rate_per_sqft"] * sqft - 0.005
                else ""
            )
        )
        # Simplified: the actual home costs stay off Schedule C (mortgage interest &
        # property taxes go to Schedule A); nothing carries forward.
        ho_personal = home_indirect_total  # all P&L home dollars are personal here
        if home_indirect_total > 0.005:
            lines.append(
                f"  - the {fmt(home_indirect_total)} of recorded home costs are NOT "
                "on Schedule C under this method (mortgage interest / property taxes "
                "→ Schedule A); no carryforward"
            )
    elif home_indirect_total > 0.005 and ho.get("percentage") is not None:
        pct = float(ho["percentage"])
        tentative = round(ho_allowed + ho_carry, 2)
        ho_personal = round(home_indirect_total - tentative, 2)
        lines.append(f"\n**{L['home_line']}: {fmt(ho_allowed)}**")
        lines.append(
            f"  - home expenses {fmt(home_indirect_total)} × {pct * 100:.2f}% "
            f"business use = {fmt(tentative)} tentative"
        )
        if ho_carry > 0.005:
            lines.append(
                f"  - capped at income before home {fmt(max(0.0, income_before_home))} "
                f"({L['income_ref']}) — {fmt(ho_carry)} carries forward "
                "(can't create/increase a loss)"
            )
    elif home_indirect_total > 0.005:
        lines.append(
            f"\n**{L['home_line'].split('(')[0].strip()}: not computed** — "
            f"{fmt(home_indirect_total)} of home-flagged expenses have no "
            "home-office %. Set one with qb_home_office_calculator "
            "(save_to_profile=true) or qb_allocation_profile."
        )

    # The simplified $5/sqft method is US-only (Rev. Proc. 2013-13); Canada has
    # only the actual business-use-of-home method, so no method comparison there.
    if L["supports_mileage"]:
        _append_home_office_comparison(lines, T.get("home_comparison"), method)

    net_profit = T["net"]
    lines.append(f"**{L['net_line']}: {fmt(net_profit)}**")

    disallowed_note = []
    if stat_disallowed > 0.005:
        disallowed_note.append(
            f"{fmt(round(stat_disallowed, 2))} statutory (e.g. {L['meals_eg']})"
        )
    if alloc_disallowed > 0.005:
        disallowed_note.append(
            f"{fmt(round(alloc_disallowed, 2))} personal (allocation)"
        )
    if ho_personal > 0.005:
        disallowed_note.append(f"{fmt(round(ho_personal, 2))} personal home share")
    if ho_carry > 0.005:
        disallowed_note.append(
            f"{fmt(round(ho_carry, 2))} home-office carryforward "
            "(deferred, not lost)"
        )
    if disallowed_note:
        lines.append(
            "*Removed from this year's deductions: " + "; ".join(disallowed_note) + ".*"
        )

    # Conservation: every P&L expense dollar lands in exactly one bucket. The home
    # accounts (home_indirect_total) are ALWAYS fully accounted here — deducted +
    # carried + personal under 'actual', all-personal under 'simplified'. The
    # simplified Line 30 is a FORMULA add (not a P&L dollar), so it is not summed.
    pl_accounted = round(
        pl_deductible
        + stat_disallowed
        + alloc_disallowed
        + home_indirect_total
        + mileage_excluded_total
        + nondeduct_total,
        2,
    )
    if pl_total and abs(pl_accounted - pl_total) > 0.02:
        lines.append(
            f"⚠️ Does not reconcile to P&L expenses ({fmt(pl_total)}) — "
            f"difference {fmt(round(abs(pl_accounted - pl_total), 2))}. Review."
        )

    if nondeduct:
        lines.append(
            f"\n### Not deductible on {L['sched']} — excluded from "
            f"{L['total_line'].split('—')[0].strip()}: ({fmt(round(nondeduct_total, 2))})"
        )
        for key, d in nondeduct:
            for name, full, *_ in d["accounts"]:
                lines.append(f"  - {name}: {fmt(full)}")
        lines.append(
            "*Non-business or separately-claimed items (e.g. charitable "
            "contributions) reduce book profit but not this return's taxable "
            "income.*"
        )

    cands = res["alloc_candidates"]
    if cands:
        seen, uniq = set(), []
        for name, key in cands:
            if name not in seen:
                seen.add(name)
                uniq.append((name, key))
        lines.append(
            "\n### ⚠️ Likely need a business-use % (personal share NOT removed)"
        )
        lines.append(
            "Deducted at **100%** with no allocation configured — set one with "
            "qb_allocation_profile so the personal share isn't over-claimed:"
        )
        for name, key in uniq[:12]:
            lines.append(f"  - {name} → {key}")
        if len(uniq) > 12:
            lines.append(f"  - (+{len(uniq) - 12} more)")

    unmatched = res.get("unmatched_config") or []
    if unmatched:
        lines.append("\n### 🔴 Configured allocations that match NO account")
        lines.append(
            "These are set in your allocation profile but no account this "
            "period matches the name — so the percentage was **not applied** "
            "(the account was deducted at 100%). Fix the name in "
            "qb_allocation_profile (use the exact account name):"
        )
        for k in unmatched:
            lines.append(f"  - {k}")

    if net_profit < 0:
        lines.append(
            f"\n📋 **{L['loss']}:** " + L["loss_note"].format(amt=fmt(abs(net_profit)))
        )
    return net_profit


async def _chart_maps():
    """(name -> AccountSubType, name -> FullyQualifiedName) from one Account
    fetch. The FQN map lets home-office detection key on the PARENT chain
    ('Home office:Property taxes'), not just the leaf name — so a sub-account
    whose own name lacks 'home' is still routed to Form 8829. Returns ({}, {})
    if the chart can't be fetched — callers then classify by name alone."""
    try:
        # INCLUDE inactive accounts — real books carry deleted accounts with
        # balances (e.g. 'Mortgage interest (deleted)' still under Home office).
        # QuickBooks returns active-only by default; the Active IN clause is the
        # documented way to get both. Without it, home routing and subtype
        # resolution silently miss every inactive account.
        accts = (
            (await qb_query_all("SELECT * FROM Account WHERE Active IN (true, false)"))
            .get("QueryResponse", {})
            .get("Account", [])
        )
    except Exception as e:
        logger.debug(f"chart maps fetch failed: {e}")
        return {}, {}
    # Two passes so the FullyQualifiedName (unique) is AUTHORITATIVE and a bare
    # leaf Name (which two accounts can share — 'Repairs & maintenance' under
    # 'Home office' vs. standalone) only fills gaps, never overriding the correct
    # FQN entry. The extractor emits FQN-qualified keys, so these lookups are exact.
    sub, fqn = {}, {}
    for a in accts:
        f = a.get("FullyQualifiedName", "")
        if f:
            sub[f] = a.get("AccountSubType", "") or ""
            fqn[f] = f
    for a in accts:
        n, f = a.get("Name", ""), a.get("FullyQualifiedName", "")
        if n:
            sub.setdefault(n, a.get("AccountSubType", "") or "")
            fqn.setdefault(n, f or n)
    return sub, fqn


async def _account_subtype_map() -> dict:
    """{account name -> AccountSubType}. P&L rows carry only the display name,
    so we join back to the chart of accounts for the authoritative subtype
    (Name first, FullyQualifiedName as a fallback for sub-accounts). Returns {}
    if the chart can't be fetched — callers then classify by name alone."""
    sub, _ = await _chart_maps()
    return sub


def _alloc_local_path():
    return _DATA_DIR / "allocation_profiles.json"


def _loss_framing(entity_type: str, amount: float, revenue: float = 0.0) -> str:
    """Entity-correct framing for a business loss. A Schedule C loss offsets
    the owner's OTHER income (W-2 etc.) on Form 1040 in the CURRENT year,
    subject to the §461(l) excess-business-loss limit — it becomes an NOL only
    if total taxable income goes negative. Telling a sole proprietor the
    benefit was deferred (the old blanket 'NOL carryforward' wording) misled a
    real customer. C-corp losses ARE NOLs; pass-throughs are basis-limited;
    unknown entity type asks instead of asserting either framing."""
    amt = fmt(abs(amount))
    if entity_type in ("sole_prop", "schedule_c"):
        note = (
            f"This {amt} loss offsets your other income (W-2, etc.) on Form "
            "1040 THIS YEAR, subject to the §461(l) excess business loss "
            "limit. It is not a carryforward unless your total taxable income "
            "is negative."
        )
        if revenue >= 0 and abs(amount) > 0 and revenue < 0.1 * (revenue + abs(amount)):
            note += (
                " Note: revenue is small relative to the loss — be ready to "
                "document profit motive (§183 hobby-loss rules; the "
                "3-of-5-profitable-years presumption)."
            )
        return note
    if entity_type in ("corporation", "c_corp"):
        return (
            f"NOL of {amt} can offset up to 80% of future taxable income. "
            "Carries forward indefinitely (federal)."
        )
    if entity_type in ("s_corp", "partnership"):
        return (
            f"This {amt} loss passes through to the owners, limited to each "
            "owner's basis (then at-risk and passive-activity rules). See "
            "qb_form_1120s_summary / qb_form_1065_summary for the workpaper."
        )
    return (
        f"The books show a {amt} loss. How it's treated depends on your entity "
        "type (sole proprietor: offsets other income this year; C-corp: NOL "
        "carryforward; S-corp/partnership: basis-limited pass-through). "
        "Declare it with qb_allocation_profile (entity_type=...) and re-run "
        "for the correct framing."
    )


async def _get_allocation_profile(tax_year) -> dict:
    """The taxpayer allocation profile (home-office %, vehicle %, per-account %)
    for the current realm + tax year. Hosted: fetch from the AccountingQB API
    (keyed by license+realm+year, same broker pattern as tokens). Self-hosted:
    local JSON. Returns {} when none is configured — callers then treat every
    account as 100% (and warn). This is TAXPAYER data, never in the tax ledger."""
    ctx = get_ctx()
    year = int(tax_year)
    realm = ctx.realm_id or QB_REALM_ID
    if ctx.hosted_mode:
        license_key = ctx.license_key or LICENSE_KEY
        if not (license_key and realm):
            return {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{QB_API_URL}/api/allocations/profile",
                    params={
                        "licenseKey": license_key,
                        "realmId": realm,
                        "taxYear": year,
                    },
                )
            if resp.status_code == 200:
                return resp.json().get("profile") or {}
        except Exception as e:
            logger.debug(f"allocation profile fetch failed: {e}")
        return {}
    try:
        path = _alloc_local_path()
        if path.exists():
            return json.loads(path.read_text()).get(f"{realm}:{year}", {}) or {}
    except Exception as e:
        logger.debug(f"local allocation profile read failed: {e}")
    return {}


async def _save_allocation_profile(tax_year, profile: dict) -> bool:
    """Persist the allocation profile for the current realm + tax year."""
    ctx = get_ctx()
    year = int(tax_year)
    realm = ctx.realm_id or QB_REALM_ID
    if ctx.hosted_mode:
        license_key = ctx.license_key or LICENSE_KEY
        if not (license_key and realm):
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{QB_API_URL}/api/allocations/profile",
                    json={
                        "licenseKey": license_key,
                        "realmId": realm,
                        "taxYear": year,
                        "profile": profile,
                    },
                )
            return resp.status_code == 200
        except Exception as e:
            logger.warning(f"allocation profile save failed: {e}")
            return False
    try:
        path = _alloc_local_path()
        store = json.loads(path.read_text()) if path.exists() else {}
        store[f"{realm}:{year}"] = profile
        path.write_text(json.dumps(store, indent=2))
        return True
    except Exception as e:
        logger.warning(f"local allocation profile save failed: {e}")
        return False


def _fmt_allocation_profile(year: int, p: dict) -> str:
    """Human-readable render of a stored allocation profile."""
    if not p:
        return (
            f"## Allocation Profile — {year}\n\nNo profile set. Every account is "
            "deducted at **100%**, so any personal share is over-claimed. Set "
            "percentages with qb_allocation_profile (home-office sqft, vehicle miles, "
            "and per-account business-use %)."
        )
    lines = [f"## Allocation Profile — {year}\n"]
    ho = p.get("home_office") or {}
    if ho.get("percentage") is not None or ho.get("office_sqft"):
        _method = ho.get("method", "actual")
        if _method == "simplified":
            sqft = min(
                float(ho.get("office_sqft") or 0), _HOME_OFFICE_SIMPLIFIED["max_sqft"]
            )
            lines.append(
                f"- **Home office:** simplified — {ho.get('office_sqft', 0):g} sq ft "
                f"(capped at {_HOME_OFFICE_SIMPLIFIED['max_sqft']}) × $5 = "
                f"{fmt(_HOME_OFFICE_SIMPLIFIED['rate_per_sqft'] * sqft)} (before the "
                "net-profit limit; no carryforward)"
            )
        else:
            basis = (
                f" (office {ho.get('office_sqft')} / home {ho.get('home_sqft')} sqft)"
                if ho.get("office_sqft")
                else ""
            )
            lines.append(
                f"- **Home office:** {(ho.get('percentage') or 0) * 100:.2f}%{basis} "
                "· method: actual (Form 8829)"
            )
    if ho.get("accounts"):
        lines.append(
            "  - designated home-indirect accounts (→ Form 8829): "
            + ", ".join(ho["accounts"])
        )
    v = p.get("vehicle") or {}
    if v.get("method"):
        if v["method"] == "standard_mileage":
            lines.append(
                f"- **Vehicle:** standard mileage — {v.get('business_miles', 0):,.0f} "
                "business miles (replaces actual vehicle expenses)"
            )
        else:
            pct = (v.get("percentage") or 0) * 100
            lines.append(
                f"- **Vehicle:** {pct:.1f}% business use "
                f"({v.get('business_miles', 0):,.0f}/{v.get('total_miles', 0):,.0f} mi) "
                "· method: actual"
            )
    acc = p.get("account_allocations") or {}
    if acc:
        lines.append("- **Account allocations:**")
        for name, cfg in acc.items():
            note = f" — {cfg.get('basis_note')}" if cfg.get("basis_note") else ""
            lines.append(f"  - {name}: {cfg.get('percentage', 0) * 100:.0f}%{note}")
    nec = p.get("nec_1099_accounts") or {}
    if nec:
        lines.append("- **1099 account mapping (NEC + MISC):**")
        for name, box in sorted(nec.items()):
            if box == "box1":
                label = "NEC box 1 (comp)"
            elif box == "exclude":
                label = "excluded"
            else:
                label = "MISC " + _MISC_1099_BOXES.get(box, (box,))[0]
            lines.append(f"  - {name}: {label}")
    ent = p.get("entity") or {}
    if ent:
        labels = {
            "sole_prop": "Sole proprietor / SMLLC",
            "s_corp": "S corporation",
            "partnership": "Partnership / multi-member LLC",
            "corporation": "Corporation (Canadian T2)",
        }
        lines.append(
            f"- **Entity:** {labels.get(ent.get('type'), ent.get('type', '?'))}"
        )
        for s in ent.get("shareholders") or []:
            lines.append(
                f"  - shareholder: {s.get('name')} — "
                f"{float(s.get('ownership_pct', 0)) * 100:.2f}%"
            )
        if ent.get("officer_comp_accounts"):
            lines.append(
                "  - officer-comp accounts (→ 1120-S line 7): "
                + ", ".join(ent["officer_comp_accounts"])
            )
        if ent.get("distribution_accounts"):
            lines.append(
                "  - distribution accounts (→ Sch K 16d / 19a): "
                + ", ".join(ent["distribution_accounts"])
            )
        if ent.get("guaranteed_payment_accounts"):
            lines.append(
                "  - guaranteed-payment accounts (→ 1065 line 10): "
                + ", ".join(ent["guaranteed_payment_accounts"])
            )
    prov = p.get("provenance") or {}
    if prov:
        lines.append(
            f"\n*Set by {prov.get('set_by', '?')} on {prov.get('set_at', '?')[:10]}"
            + (f" · source: {prov.get('source')}" if prov.get("source") else "")
            + "*"
        )
    lines.append(
        "\n*A percentage without a documented basis is indefensible under "
        "examination — record what each was derived from.*"
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": False})
async def qb_allocation_profile(
    tax_year: int = 0,
    home_office_sqft: float = 0,
    home_sqft: float = 0,
    home_office_method: str = "",
    vehicle_method: str = "",
    business_miles: float = 0,
    total_miles: float = 0,
    account_allocations_json: str = "",
    home_office_accounts_json: str = "",
    nec_1099_accounts_json: str = "",
    entity_type: str = "",
    shareholders_json: str = "",
    officer_comp_accounts_json: str = "",
    distribution_accounts_json: str = "",
    guaranteed_payment_accounts_json: str = "",
    source: str = "",
) -> str:
    """Get or set this company's TAXPAYER allocation profile for a tax year — the
    business-use percentages that turn mixed personal/business costs into their
    deductible share (home office, vehicle, per-account internet/phone). Call with
    just tax_year to VIEW it. To SET: pass home_office_sqft + home_sqft (derives
    the home-office %), and/or home_office_method ('actual' = Form 8829 business %
    of real costs, carries forward; 'simplified' = $5/sqft max 300, no carryover),
    and/or vehicle_method ('standard_mileage' or 'actual') with business_miles +
    total_miles, and/or account_allocations_json (a JSON object like
    {"Internet & TV": 0.6} or {"Internet & TV": {"percentage":0.6,"basis_note":".."}}),
    and/or home_office_accounts_json (a JSON array of account names to route to the
    home-office form, e.g. ["Electricity"] — for home utilities not under a 'Home
    office' parent), and/or nec_1099_accounts_json (a JSON object mapping expense
    accounts to their 1099 treatment, e.g. {"Contract Labor": "box1",
    "Rent - Equipment": "misc_rents", "Reimbursements": "exclude"} — "box1" =
    nonemployee comp on the 1099-NEC report; misc_rents/misc_royalties/misc_other/
    misc_medical/misc_attorney = the matching 1099-MISC box; "exclude" = not
    reportable. QuickBooks doesn't expose its 1099 box mapping via the API, so this
    is how the 1099 reports know which accounts count). ENTITY (for S-corp / partnership
    tax workpapers, DECLARED never guessed): entity_type ('sole_prop', 's_corp',
    'partnership' — incl. multi-member LLCs — or 'corporation' for a Canadian
    corporation that files a T2, used by qb_t2_summary), shareholders_json (owners/partners, a
    JSON array like [{"name":"A","ownership_pct":0.6},{"name":"B","ownership_pct":
    0.4}] — percentages must sum to 1.0), officer_comp_accounts_json (JSON array of
    the payroll accounts that hold OFFICER wages → 1120-S line 7),
    distribution_accounts_json (JSON array of the equity accounts used for
    shareholder/partner distributions → 1120-S Sch K 16d / 1065 Sch K 19a),
    guaranteed_payment_accounts_json (partnership only: expense accounts holding
    guaranteed payments to partners → 1065 line 10).
    source documents the basis (e.g. 'CPA Form 8829 TY2025'). These are per-realm
    taxpayer inputs, stored outside the statutory tax ledger."""
    from datetime import datetime, timezone

    year = int(tax_year) or datetime.now(timezone.utc).year

    is_set = bool(
        home_office_sqft
        or home_office_method
        or vehicle_method
        or account_allocations_json
        or home_office_accounts_json
        or nec_1099_accounts_json
        or entity_type
        or shareholders_json
        or officer_comp_accounts_json
        or distribution_accounts_json
        or guaranteed_payment_accounts_json
        or business_miles
        or total_miles
    )
    profile = await _get_allocation_profile(year)
    if not is_set:
        return _fmt_allocation_profile(year, profile)

    profile = dict(profile or {})
    warnings = []

    if home_office_method and home_office_method not in ("actual", "simplified"):
        return "home_office_method must be 'actual' or 'simplified'."

    if home_office_sqft or home_sqft or home_office_method:
        ho = dict(profile.get("home_office") or {})
        if home_office_sqft or home_sqft:
            if home_office_sqft <= 0 or home_sqft <= 0:
                return "Home office needs both home_office_sqft and home_sqft (> 0)."
            if home_office_sqft > home_sqft:
                return "home_office_sqft cannot exceed home_sqft."
            ho.update(
                {
                    "office_sqft": home_office_sqft,
                    "home_sqft": home_sqft,
                    "percentage": round(home_office_sqft / home_sqft, 4),
                    "basis_note": f"{home_office_sqft:g} / {home_sqft:g} sqft",
                }
            )
        if home_office_method:
            ho["method"] = home_office_method
        ho.setdefault("method", "actual")
        profile["home_office"] = ho  # preserves any designated "accounts" list

    if vehicle_method:
        if vehicle_method not in ("standard_mileage", "actual"):
            return "vehicle_method must be 'standard_mileage' or 'actual'."
        if total_miles <= 0 or business_miles < 0 or business_miles > total_miles:
            return "Vehicle needs business_miles and total_miles (0 <= business <= total, total > 0)."
        profile["vehicle"] = {
            "method": vehicle_method,
            "business_miles": business_miles,
            "total_miles": total_miles,
            "percentage": round(business_miles / total_miles, 4),
            "basis_note": f"{business_miles:g} / {total_miles:g} miles",
        }

    if account_allocations_json:
        try:
            raw = json.loads(account_allocations_json)
            assert isinstance(raw, dict)
        except Exception:
            return 'account_allocations_json must be a JSON object like {"Internet & TV": 0.6}.'
        chart = await _account_subtype_map()
        acc = profile.get("account_allocations") or {}
        for name, cfg in raw.items():
            pct = cfg.get("percentage") if isinstance(cfg, dict) else cfg
            note = cfg.get("basis_note", "") if isinstance(cfg, dict) else ""
            try:
                pct = float(pct)
            except (ValueError, TypeError):
                return f"Allocation for '{name}' must be a number 0..1."
            if not 0.0 <= pct <= 1.0:
                return f"Allocation for '{name}' must be between 0 and 1 (got {pct})."
            if chart and name not in chart:
                warnings.append(
                    f"'{name}' is not an account in this chart — check the name."
                )
            acc[name] = {"percentage": round(pct, 4), "basis_note": note}
        profile["account_allocations"] = acc

    if home_office_accounts_json:
        try:
            names = json.loads(home_office_accounts_json)
            assert isinstance(names, list) and all(isinstance(n, str) for n in names)
        except Exception:
            return (
                "home_office_accounts_json must be a JSON array of account "
                'names like ["Electricity", "National Grid"].'
            )
        chart = await _account_subtype_map()
        for n in names:
            if chart and n not in chart:
                warnings.append(
                    f"'{n}' is not an account in this chart — check the name."
                )
        ho = dict(profile.get("home_office") or {})
        ho["accounts"] = sorted(set(names))
        profile["home_office"] = ho

    if nec_1099_accounts_json:
        try:
            raw = json.loads(nec_1099_accounts_json)
            assert isinstance(raw, dict)
        except Exception:
            return (
                "nec_1099_accounts_json must be a JSON object like "
                '{"Contract Labor": "box1", "Reimbursements": "exclude"}.'
            )
        chart = await _account_subtype_map()
        mapping = dict(profile.get("nec_1099_accounts") or {})
        valid_boxes = ("box1", "exclude") + tuple(_MISC_1099_BOXES)
        for name, box in raw.items():
            box = str(box).lower().strip()
            if box not in valid_boxes:
                return (
                    f"1099 treatment for '{name}' must be one of "
                    f"{', '.join(valid_boxes)} (got '{box}')."
                )
            if chart and name not in chart:
                warnings.append(
                    f"'{name}' is not an account in this chart — check the name."
                )
            mapping[name] = box
        profile["nec_1099_accounts"] = mapping

    if (
        entity_type
        or shareholders_json
        or officer_comp_accounts_json
        or distribution_accounts_json
        or guaranteed_payment_accounts_json
    ):
        ent = dict(profile.get("entity") or {})
        if entity_type:
            et = entity_type.lower().strip()
            if et not in ("sole_prop", "s_corp", "partnership", "corporation"):
                return (
                    "entity_type must be 'sole_prop', 's_corp', 'partnership' or "
                    "'corporation' (a Canadian corporation that files a T2)."
                )
            ent["type"] = et
        if shareholders_json:
            try:
                sh = json.loads(shareholders_json)
                assert isinstance(sh, list) and sh
                assert all(isinstance(s, dict) and s.get("name") for s in sh)
                pcts = [float(s["ownership_pct"]) for s in sh]
            except Exception:
                return (
                    "shareholders_json must be a JSON array like "
                    '[{"name":"A","ownership_pct":0.6},{"name":"B","ownership_pct":0.4}].'
                )
            if any(p <= 0 or p > 1 for p in pcts):
                return "Each ownership_pct must be > 0 and <= 1."
            if abs(sum(pcts) - 1.0) > 0.0001:
                # Never pro-rate silently — K-1 allocations must be exact.
                return (
                    f"Shareholder ownership must sum to exactly 1.0 "
                    f"(got {sum(pcts):.4f}). Fix the percentages — they are the "
                    "K-1 allocation basis and are never auto-scaled."
                )
            ent["shareholders"] = [
                {
                    "name": str(s["name"]).strip(),
                    "ownership_pct": round(float(s["ownership_pct"]), 6),
                }
                for s in sh
            ]
        for param, key, target in (
            (officer_comp_accounts_json, "officer_comp_accounts", "1120-S line 7"),
            (
                distribution_accounts_json,
                "distribution_accounts",
                "Schedule K 16d / 19a",
            ),
            (
                guaranteed_payment_accounts_json,
                "guaranteed_payment_accounts",
                "1065 line 10",
            ),
        ):
            if not param:
                continue
            try:
                names = json.loads(param)
                assert isinstance(names, list) and all(
                    isinstance(n, str) for n in names
                )
            except Exception:
                return (
                    f"{key}_json must be a JSON array of account names "
                    f"(these accounts feed {target})."
                )
            chart = await _account_subtype_map()
            for n in names:
                if chart and n not in chart:
                    warnings.append(
                        f"'{n}' is not an account in this chart — check the name."
                    )
            ent[key] = sorted(set(names))
        profile["entity"] = ent

    ctx = get_ctx()
    profile["provenance"] = {
        "set_by": getattr(ctx, "user_id", "") or ctx.license_key or "self-hosted",
        "set_at": datetime.now(timezone.utc).isoformat(),
        "source": source or (profile.get("provenance") or {}).get("source", ""),
    }

    if not await _save_allocation_profile(year, profile):
        return "⚠️ Could not save the allocation profile — try again."
    out = "✅ Allocation profile saved.\n\n" + _fmt_allocation_profile(year, profile)
    if warnings:
        out += "\n\n⚠️ " + " ".join(warnings)
    return out


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "For Canadian books use qb_t2125_summary.")
async def qb_tax_summary(
    tax_year: int = 0, start_date: str = "", end_date: str = ""
) -> str:
    """Generate a tax-oriented Schedule C summary. Uses the SAME canonical taxonomy
    + allocation/limitation engine as qb_schedule_c, so the two can never disagree
    (previously this tool classified by name only, with no subtype, and routed
    meals to Line 24a — skipping the §274(n) 50% limit). Pass tax_year (e.g. 2025)
    for a full-year view, or start_date/end_date (YYYY-MM-DD) for a custom range
    (default: current year-to-date)."""
    if tax_year:
        start_date, end_date = f"{int(tax_year)}-01-01", f"{int(tax_year)}-12-31"
    else:
        start_date, end_date = _ytd_range(start_date, end_date)
    year = int(tax_year) or int(str(start_date)[:4])

    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={
            "start_date": start_date,
            "end_date": end_date,
            "summarize_column_by": "Total",
        },
    )

    # Same pipeline as qb_schedule_c: chart maps (subtype + FQN) → income split →
    # classify → allocate → limit → render (with Form 8829, net, non-deductibles,
    # conservation). One taxonomy, one engine — no two-tools-disagree class.
    name_sub, name_fqn = await _chart_maps()
    gross_receipts, returns_allow, cogs, other_income = _pl_income_breakdown(
        result, name_sub
    )
    net_receipts = round(gross_receipts - returns_allow, 2)
    gross_profit = round(net_receipts - cogs, 2)
    gross_income = round(gross_profit + other_income, 2)

    profile = await _get_allocation_profile(year)
    expense_dict = _extract_pl_expense_accounts(result)
    res = _map_expenses_to_schedule_c(expense_dict, name_sub, profile, name_fqn)
    pl_total = _pl_expense_total(result)

    lines = [f"## Tax Summary (Schedule C): {start_date} to {end_date}\n"]
    lines.append(f"**Line 1 — Gross receipts or sales:** {fmt(gross_receipts)}")
    if returns_allow:
        lines.append(f"**Line 2 — Returns and allowances:** {fmt(returns_allow)}")
        lines.append(f"**Line 3 — Net receipts:** {fmt(net_receipts)}")
    if cogs:
        lines.append(f"**Line 4 — Cost of goods sold:** {fmt(cogs)}")
        lines.append(f"**Line 5 — Gross profit:** {fmt(gross_profit)}")
    if other_income:
        lines.append(f"**Line 6 — Other income (interest, etc.):** {fmt(other_income)}")
    lines.append(f"**Line 7 — Gross income:** {fmt(gross_income)}\n")

    _render_schedule_c_expenses(res, profile, year, gross_income, pl_total, lines)
    return "\n".join(lines) + tax_data_footer(year)


# ===================================================================
# ENTITY MANAGEMENT — Accounts
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_accounts(
    account_type: str = "", active_only: bool = False, max_results: int = 0
) -> str:
    """List the chart of accounts. Fetches the FULL chart (paginated) so a large
    CoA isn't silently truncated. Optionally filter by account_type (e.g. 'Bank',
    'Credit Card', 'Expense', 'Income', 'Accounts Payable', 'Fixed Asset') and/or
    active_only. max_results > 0 caps only the number of rows displayed."""
    if _demo_active():
        accounts = list(DEMO_ACCOUNTS)
        if account_type:
            accounts = [a for a in accounts if a.get("AccountType") == account_type]
        if active_only:
            accounts = [a for a in accounts if a.get("Active", True)]
    else:
        where = []
        if account_type:
            where.append(
                f"AccountType = '{account_type.replace(chr(39), chr(92) + chr(39))}'"
            )
        if active_only:
            where.append("Active = true")
        query = "SELECT * FROM Account" + (
            " WHERE " + " AND ".join(where) if where else ""
        )
        result = await qb_query_all(query)
        accounts = result.get("QueryResponse", {}).get("Account", [])

    if not accounts:
        filt = ", ".join(
            filter(None, [account_type, "active only" if active_only else ""])
        )
        return "No accounts found." + (f" (filter: {filt})" if filt else "")

    total = len(accounts)
    if max_results and total > max_results:
        accounts = accounts[:max_results]

    grouped = {}
    for a in accounts:
        atype = a.get("AccountType", "Other")
        grouped.setdefault(atype, []).append(a)

    hdr = f"## Chart of Accounts ({total} account{'s' if total != 1 else ''}"
    if len(accounts) < total:
        hdr += f", showing {len(accounts)}"
    if account_type:
        hdr += f", type={account_type}"
    if active_only:
        hdr += ", active only"
    lines = [hdr + ")\n"]
    for atype in sorted(grouped.keys()):
        lines.append(f"### {atype}")
        for a in grouped[atype]:
            aname = a.get("FullyQualifiedName", a.get("Name", "Unknown"))
            balance = fmt(a.get("CurrentBalance", 0))
            sub = a.get("AccountSubType", "")
            lines.append(f"- {aname} (ID: {a.get('Id')}) | {sub} | Balance: {balance}")
        lines.append("")
    return "\n".join(lines)


# ===================================================================
# ENTITY MANAGEMENT — Vendors
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_vendors(name: str = "", max_results: int = 50) -> str:
    """List vendors/suppliers in QuickBooks. Optionally filter by name.
    max_results caps how many are shown (0 = all); the true total is always
    reported, and truncation is disclosed rather than hidden."""
    # Demo mode: return mock vendors (filter BEFORE limiting).
    if _demo_active():
        vendors = DEMO_VENDORS
        if name:
            vendors = [
                v for v in vendors if name.lower() in v.get("DisplayName", "").lower()
            ]
    else:
        # Page through EVERY vendor (a bare MAXRESULTS silently truncates and
        # stops mid-alphabet with no disclosure); cap the DISPLAY, not the fetch.
        query = "SELECT * FROM Vendor"
        if name:
            query += f" WHERE DisplayName LIKE '%{_q_escape(name)}%'"
        result = await qb_query_all(query)
        vendors = result.get("QueryResponse", {}).get("Vendor", [])

    if not vendors:
        return "No vendors found."

    total = len(vendors)
    shown = vendors[:max_results] if max_results and max_results > 0 else vendors
    lines = [f"## Vendors ({total} found)\n"]
    for v in shown:
        vname = v.get("DisplayName", "Unknown")
        balance = fmt(v.get("Balance", 0))
        active = "Active" if v.get("Active", True) else "Inactive"
        email = v.get("PrimaryEmailAddr", {}).get("Address", "")
        lines.append(
            f"- **{vname}** (ID: {v.get('Id')}) | Balance: {balance} | {active}"
            + (f" | {email}" if email else "")
        )
    if len(shown) < total:
        lines.append(
            f"\n*Showing the first {len(shown)} of {total}. Pass "
            "max_results (0 = all) or a name filter to see the rest.*"
        )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_vendor(
    display_name: str, email: str = "", phone: str = "", company_name: str = ""
) -> str:
    """Create a new vendor/supplier in QuickBooks. display_name is required. Optionally include email, phone, company_name."""
    vendor_body = {"DisplayName": display_name}
    if email:
        vendor_body["PrimaryEmailAddr"] = {"Address": email}
    if phone:
        vendor_body["PrimaryPhone"] = {"FreeFormNumber": phone}
    if company_name:
        vendor_body["CompanyName"] = company_name

    result = await qb_request("POST", "vendor", json_body=vendor_body)
    v = result.get("Vendor", {})
    return (
        f"Vendor created!\n"
        f"- Name: {v.get('DisplayName')}\n"
        f"- ID: {v.get('Id')}\n"
        f"- Balance: {fmt(v.get('Balance', 0))}"
    )


# ===================================================================
# ENTITY MANAGEMENT — Customers
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_customers(name: str = "", max_results: int = 50) -> str:
    """List customers in QuickBooks. Optionally filter by name.
    max_results caps how many are shown (0 = all); the true total is always
    reported, and truncation is disclosed rather than hidden."""
    # Demo mode: return mock customers (filter BEFORE limiting).
    if _demo_active():
        customers = DEMO_CUSTOMERS
        if name:
            customers = [
                c for c in customers if name.lower() in c.get("DisplayName", "").lower()
            ]
    else:
        # Page through EVERY customer; cap the DISPLAY, not the fetch.
        query = "SELECT * FROM Customer"
        if name:
            query += f" WHERE DisplayName LIKE '%{_q_escape(name)}%'"
        result = await qb_query_all(query)
        customers = result.get("QueryResponse", {}).get("Customer", [])

    if not customers:
        return "No customers found."

    total = len(customers)
    shown = customers[:max_results] if max_results and max_results > 0 else customers
    lines = [f"## Customers ({total} found)\n"]
    for c in shown:
        cname = c.get("DisplayName", "Unknown")
        balance = fmt(c.get("Balance", 0))
        active = "Active" if c.get("Active", True) else "Inactive"
        email = c.get("PrimaryEmailAddr", {}).get("Address", "")
        lines.append(
            f"- **{cname}** (ID: {c.get('Id')}) | Balance: {balance} | {active}"
            + (f" | {email}" if email else "")
        )
    if len(shown) < total:
        lines.append(
            f"\n*Showing the first {len(shown)} of {total}. Pass "
            "max_results (0 = all) or a name filter to see the rest.*"
        )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_customer(
    display_name: str, email: str = "", phone: str = "", company_name: str = ""
) -> str:
    """Create a new customer in QuickBooks. display_name is required. Optionally include email, phone, company_name."""
    customer_body = {"DisplayName": display_name}
    if email:
        customer_body["PrimaryEmailAddr"] = {"Address": email}
    if phone:
        customer_body["PrimaryPhone"] = {"FreeFormNumber": phone}
    if company_name:
        customer_body["CompanyName"] = company_name

    result = await qb_request("POST", "customer", json_body=customer_body)
    c = result.get("Customer", {})
    return (
        f"Customer created!\n"
        f"- Name: {c.get('DisplayName')}\n"
        f"- ID: {c.get('Id')}\n"
        f"- Balance: {fmt(c.get('Balance', 0))}"
    )


# ===================================================================
# ENTITY MANAGEMENT — Items / Products & Services
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_items(name: str = "", max_results: int = 100) -> str:
    """List products and services (items) in QuickBooks. Optionally filter by name. Items are used on invoices and sales receipts. ALL matching items are fetched (paged, no silent cap); max_results caps only how many are DISPLAYED — the count always covers every match."""
    query = "SELECT * FROM Item"
    if name:
        query += f" WHERE Name LIKE '%{_q_escape(name)}%'"

    result = await qb_query_all(query)
    items = result.get("QueryResponse", {}).get("Item", [])

    if not items:
        return "No items found."

    shown = items[:max_results] if max_results else items
    cap = (
        f" — showing the first {len(shown)}; filter by name to see the rest"
        if len(shown) < len(items)
        else ""
    )
    lines = [f"## Items/Products ({len(items)} found{cap})\n"]
    for item in shown:
        iname = item.get("Name", "Unknown")
        itype = item.get("Type", "")
        price = fmt(item.get("UnitPrice", 0))
        active = "Active" if item.get("Active", True) else "Inactive"
        income_acct = item.get("IncomeAccountRef", {}).get("name", "")
        expense_acct = item.get("ExpenseAccountRef", {}).get("name", "")

        lines.append(
            f"- **{iname}** (ID: {item.get('Id')}) | {itype} | Price: {price} | {active}"
        )
        if income_acct:
            lines.append(f"  Income account: {income_acct}")
        if expense_acct:
            lines.append(f"  Expense account: {expense_acct}")
    return "\n".join(lines)


# ===================================================================
# TRANSACTION CREATION — Expenses / Purchases
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_expense(
    vendor_name: str,
    amount: float,
    account_name: str,
    date: str,
    description: str = "",
    payment_method: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
    allow_duplicate: bool = False,
) -> str:
    """Create a new expense/purchase in QuickBooks. vendor_name: payee, amount: total, account_name: any category account — usually an expense, but balance-sheet accounts (e.g. a shareholder loan for owner draws) are allowed, as in QuickBooks. date: YYYY-MM-DD, description: memo, payment_method: bank/card account name.
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; tax_inclusive=True when amount already includes tax.
    If a purchase with the same date and total already exists, creation is refused unless allow_duplicate=True.
    """
    # Demo mode: simulate success
    if _demo_active():
        return (
            f"🎭 *Demo Mode* — Expense simulated!\n\n"
            f"- ID: DEMO-{hash(vendor_name + date) % 10000}\n"
            f"- Vendor: {vendor_name}\n"
            f"- Amount: {fmt(amount)}\n"
            f"- Category: {account_name}\n"
            f"- Date: {date}\n\n"
            f"*In production, this would create a real expense in QuickBooks.*"
        )
    vendors = await qb_query(
        f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 1"
    )
    vendor_list = vendors.get("QueryResponse", {}).get("Vendor", [])
    if not vendor_list:
        return f"Vendor '{vendor_name}' not found. Use qb_list_vendors to find existing vendors, or qb_create_vendor to create one."
    vendor = vendor_list[0]

    # Prefer an Expense account, but accept ANY account type — QuickBooks
    # allows balance-sheet categories on purchase lines (e.g. a shareholder
    # loan for owner draws / personal charges), and rejecting them forced
    # users into payee-less journal entries (user-reported).
    account, err = await _resolve_account(account_name, account_type="Expense")
    non_expense_note = ""
    if err:
        account, err2 = await _resolve_account(account_name)
        if err2:
            return err  # keep the clearer Expense-first error
        non_expense_note = (
            f"\n- Note: '{account['Name']}' is a "
            f"{account.get('AccountType', '?')} account (not an expense) — "
            "allowed, posting there as the category."
        )

    dup = await _duplicate_guard("Purchase", date, amount, allow_duplicate)
    if dup:
        return dup

    purchase_body = {
        "PaymentType": "Cash",
        "TxnDate": date,
        "EntityRef": {"value": vendor["Id"], "name": vendor["DisplayName"]},
        "Line": [
            {
                "DetailType": "AccountBasedExpenseLineDetail",
                "Amount": amount,
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": account["Id"], "name": account["Name"]}
                },
                "Description": description or "",
            }
        ],
    }
    if description:
        purchase_body["PrivateNote"] = description

    region = (await _get_region())["region"]
    if region != "US":
        if not tax_code:
            return _TAX_CODE_REQUIRED_MSG
        try:
            tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)
        _apply_global_tax(
            purchase_body,
            "Line",
            "AccountBasedExpenseLineDetail",
            tax_id,
            tax_inclusive,
            region,
        )

    if payment_method:
        pay_acct, pay_err = await _resolve_account(payment_method)
        if pay_err:
            return f"Payment method: {pay_err}"
        purchase_body["AccountRef"] = {
            "value": pay_acct["Id"],
            "name": pay_acct["Name"],
        }

    result = await qb_request("POST", "purchase", json_body=purchase_body)
    p = result.get("Purchase", {})
    return (
        f"Expense created!\n"
        f"- ID: {p.get('Id')}\n"
        f"- Vendor: {vendor['DisplayName']}\n"
        f"- Amount: {fmt(amount)}\n"
        f"- Category: {account['Name']}\n"
        f"- Date: {date}" + non_expense_note
    )


# ===================================================================
# TRANSACTION CREATION — Invoices
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_invoice(
    customer_name: str,
    line_items: str,
    due_date: str = "",
    memo: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
    txn_date: str = "",
    invoice_number: str = "",
    allow_duplicate: bool = False,
) -> str:
    """Create a customer invoice. line_items is a JSON string: [{"description": "...", "amount": 100}]. due_date in YYYY-MM-DD.
    txn_date: invoice date YYYY-MM-DD (default: today) — set this when importing historical invoices. invoice_number: explicit invoice/doc number (default: QuickBooks auto-numbers).
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; per-line override via 'tax_code' key in line_items JSON; tax_inclusive=True when amounts already include tax.
    If an invoice with the same customer, date, and total already exists, creation is refused unless allow_duplicate=True.
    """
    # Demo mode: simulate success
    if _demo_active():
        items = json.loads(line_items) if isinstance(line_items, str) else line_items
        total = sum(item.get("amount", 0) for item in items)
        return (
            f"🎭 *Demo Mode* — Invoice simulated!\n\n"
            f"- Invoice #: DEMO-{1046 + hash(customer_name) % 100}\n"
            f"- Customer: {customer_name}\n"
            f"- Total: {fmt(total)}\n"
            f"- Due: {due_date or 'Net 30'}\n\n"
            f"*In production, this would create a real invoice in QuickBooks.*"
        )
    customers = await qb_query(
        f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(customer_name)}%' MAXRESULTS 1"
    )
    customer_list = customers.get("QueryResponse", {}).get("Customer", [])
    if not customer_list:
        return f"Customer '{customer_name}' not found. Use qb_list_customers or qb_create_customer."
    customer = customer_list[0]

    items = json.loads(line_items) if isinstance(line_items, str) else line_items

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    inv_lines = []
    for item in items:
        line = {
            "DetailType": "SalesItemLineDetail",
            "Amount": item.get("amount", 0),
            "Description": item.get("description", ""),
            "SalesItemLineDetail": {
                "Qty": item.get("quantity", 1),
                "UnitPrice": item.get("amount", 0) / max(item.get("quantity", 1), 1),
            },
        }
        try:
            line_tax = await _line_tax_code_ref(item, region, tax_cache)
        except ValueError as e:
            return str(e)
        if line_tax:
            line["SalesItemLineDetail"]["TaxCodeRef"] = line_tax
        inv_lines.append(line)

    if (
        region != "US"
        and not default_tax_id
        and not any("TaxCodeRef" in l["SalesItemLineDetail"] for l in inv_lines)
    ):
        return _TAX_CODE_REQUIRED_MSG

    invoice_body = {
        "CustomerRef": {"value": customer["Id"]},
        "Line": inv_lines,
    }
    if txn_date:
        invoice_body["TxnDate"] = _validate_date(txn_date, "txn_date")
    if invoice_number:
        invoice_body["DocNumber"] = _sanitize_input(invoice_number, "invoice_number")[
            :21
        ]  # QBO DocNumber max length
    if due_date:
        invoice_body["DueDate"] = due_date
    if memo:
        invoice_body["CustomerMemo"] = {"value": memo}

    dup = await _duplicate_guard(
        "Invoice",
        txn_date or None,
        sum(i.get("amount", 0) for i in items),
        allow_duplicate,
        extra_where=f"CustomerRef = '{customer['Id']}'",
    )
    if dup:
        return dup
    _apply_global_tax(
        invoice_body,
        "Line",
        "SalesItemLineDetail",
        default_tax_id,
        tax_inclusive,
        region,
    )

    result = await qb_request("POST", "invoice", json_body=invoice_body)
    inv = result.get("Invoice", {})
    return (
        f"Invoice created!\n"
        f"- Invoice #: {inv.get('DocNumber', 'N/A')}\n"
        f"- Customer: {customer['DisplayName']}\n"
        f"- Total: {fmt(inv.get('TotalAmt'))}\n"
        f"- Due: {inv.get('DueDate', 'N/A')}"
    )


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_sales_receipt(
    customer_name: str,
    line_items: str,
    txn_date: str = "",
    receipt_number: str = "",
    deposit_to_account: str = "",
    memo: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
    allow_duplicate: bool = False,
) -> str:
    """Create a sales receipt — a completed sale paid at the time of sale (the
    right record for Stripe/card/cash sales; recording these as deposits makes
    GST/HST returns misstate lines 101/103/108 because the tax posts as a
    negative ITC instead of tax collected). line_items is a JSON string:
    [{"description": "...", "amount": 100, "quantity": 1, "tax_code": "HST ON"}].
    txn_date: sale date YYYY-MM-DD (default today) — set when importing
    historical sales. receipt_number: explicit doc number (default
    auto-numbered). deposit_to_account: where the money lands (default:
    Undeposited Funds, so qb_create_deposit can batch it to the bank later).
    Canada/global editions: tax_code applies to all lines (per-line override in
    line_items); tax_inclusive=True when amounts already include tax.
    Same-customer/date/total duplicates are refused unless allow_duplicate=True."""
    customers = await qb_query(
        f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(customer_name)}%' MAXRESULTS 1"
    )
    customer_list = customers.get("QueryResponse", {}).get("Customer", [])
    if not customer_list:
        return (
            f"Customer '{customer_name}' not found. Use qb_list_customers or "
            "qb_create_customer."
        )
    customer = customer_list[0]

    items = json.loads(line_items) if isinstance(line_items, str) else line_items

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    sr_lines = []
    for item in items:
        line = {
            "DetailType": "SalesItemLineDetail",
            "Amount": item.get("amount", 0),
            "Description": item.get("description", ""),
            "SalesItemLineDetail": {
                "Qty": item.get("quantity", 1),
                "UnitPrice": item.get("amount", 0) / max(item.get("quantity", 1), 1),
            },
        }
        try:
            line_tax = await _line_tax_code_ref(item, region, tax_cache)
        except ValueError as e:
            return str(e)
        if line_tax:
            line["SalesItemLineDetail"]["TaxCodeRef"] = line_tax
        sr_lines.append(line)

    if (
        region != "US"
        and not default_tax_id
        and not any("TaxCodeRef" in l["SalesItemLineDetail"] for l in sr_lines)
    ):
        return _TAX_CODE_REQUIRED_MSG

    sr_body: dict = {
        "CustomerRef": {"value": customer["Id"]},
        "Line": sr_lines,
    }
    if txn_date:
        sr_body["TxnDate"] = _validate_date(txn_date, "txn_date")
    if receipt_number:
        sr_body["DocNumber"] = _sanitize_input(receipt_number, "receipt_number")[:21]
    if memo:
        sr_body["CustomerMemo"] = {"value": memo}
    if deposit_to_account:
        dep_acct, dep_err = await _resolve_account(deposit_to_account)
        if dep_err:
            return dep_err
        sr_body["DepositToAccountRef"] = {
            "value": dep_acct["Id"],
            "name": dep_acct["Name"],
        }
    _apply_global_tax(
        sr_body, "Line", "SalesItemLineDetail", default_tax_id, tax_inclusive, region
    )

    dup = await _duplicate_guard(
        "SalesReceipt",
        txn_date or None,
        sum(i.get("amount", 0) for i in items),
        allow_duplicate,
        extra_where=f"CustomerRef = '{customer['Id']}'",
    )
    if dup:
        return dup

    result = await qb_request("POST", "salesreceipt", json_body=sr_body)
    sr = result.get("SalesReceipt", {})
    _audit_log(
        "CREATE_SALES_RECEIPT",
        f"id={sr.get('Id')} customer={customer['Id']} total={sr.get('TotalAmt')}",
    )
    return (
        f"Sales receipt created!\n"
        f"- ID: {sr.get('Id')}\n"
        f"- Receipt #: {sr.get('DocNumber', 'auto')}\n"
        f"- Customer: {customer.get('DisplayName', customer_name)}\n"
        f"- Date: {sr.get('TxnDate', txn_date or 'today')}\n"
        f"- Total: {fmt(sr.get('TotalAmt'))}\n"
        f"- Deposited to: {deposit_to_account or 'Undeposited Funds (batch to the bank with qb_create_deposit)'}"
    )


# ===================================================================
# TRANSACTION CREATION — Journal Entries (Reclassify)
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_journal_entry(
    date: str, lines_json: str, memo: str = "", allow_duplicate: bool = False
) -> str:
    """Create a journal entry for reclassifications or adjustments. date: YYYY-MM-DD. lines_json is a JSON string: [{"account_name": "...", "amount": 100.00, "type": "Debit"}, {"account_name": "...", "amount": 100.00, "type": "Credit"}]. Debits and credits must balance. Optional per-line keys:
    - "class_name" (or "class_id") — class tracking; omit to leave the line unclassed. Different lines may use different classes.
    - "customer_name" / "vendor_name" / "employee_name" — the NAME on the line. REQUIRED by QuickBooks for lines hitting Accounts Receivable (customer) or Accounts Payable (vendor); also makes the entry appear in vendor/customer reports and name searches.
    - "tax_code" (Canada/global editions) — sales tax code on the line (e.g. 'HST ON') so GST/HST adjustments flow to the Sales Tax Centre return; optional "tax_applicable_on": "Sales" or "Purchase" (default: Purchase on debits, Sales on credits).
    If a journal entry with the same date and total already exists, creation is refused unless allow_duplicate=True.
    """
    entries = json.loads(lines_json) if isinstance(lines_json, str) else lines_json

    je_lines = []
    line_classes = []
    total_debit = 0.0
    total_credit = 0.0
    region = None  # detected lazily, only when a line carries a tax_code
    name_cache: dict = {}
    _allowed_keys = {
        "account_name",
        "account_id",
        "amount",
        "type",
        "description",
        "class_name",
        "class_id",
        "customer_name",
        "vendor_name",
        "employee_name",
        "tax_code",
        "tax_applicable_on",
    }

    for i, entry in enumerate(entries, 1):
        unknown = set(entry) - _allowed_keys
        if unknown:
            return (
                f"Journal line {i} has unrecognized field(s): "
                f"{', '.join(sorted(unknown))}. Allowed per line: account_name "
                "(or account_id), amount, type ('Debit' or 'Credit'), "
                "description, class_name/class_id, customer_name/vendor_name/"
                "employee_name, tax_code, tax_applicable_on."
            )
        posting_type = entry.get("type", "Debit")
        if posting_type not in ("Debit", "Credit"):
            return (
                f"Journal line {i}: type must be 'Debit' or 'Credit' "
                f"(got '{posting_type}')."
            )
        amount = float(entry.get("amount", 0))

        acct_id = str(entry.get("account_id", "") or "").strip()
        if acct_id:
            acct = (await qb_read("account", acct_id)).get("Account")
            if not acct:
                return f"Journal line {i}: account_id '{acct_id}' not found."
        else:
            acct, err = await _resolve_account(entry.get("account_name", ""))
            if err:
                return f"Journal line {i}: {err}"

        # Depreciation must credit an Accumulated Depreciation contra
        # account — crediting the asset itself corrupts its cost basis.
        text = f"{entry.get('description', '')} {memo}".lower()
        if (
            posting_type == "Credit"
            and acct.get("AccountType") == "Fixed Asset"
            and acct.get("AccountSubType") != "AccumulatedDepreciation"
            and "deprec" in text
        ):
            return (
                f"This looks like a depreciation entry, but it credits the fixed "
                f"asset '{acct.get('Name')}' directly — that reduces the asset's "
                f"cost basis instead of accumulating depreciation. Use "
                f"qb_record_depreciation, which credits an Accumulated "
                f"Depreciation contra account (created automatically if needed)."
            )

        if posting_type == "Debit":
            total_debit += amount
        else:
            total_credit += amount

        line_detail = {
            "PostingType": posting_type,
            "AccountRef": {"value": acct["Id"], "name": acct["Name"]},
        }
        # Optional per-line class (QBO carries ClassRef on each
        # JournalEntryLineDetail). Omitting both leaves the line unclassed.
        class_ref, cerr = await _resolve_class(
            entry.get("class_name", ""), entry.get("class_id", "")
        )
        if cerr:
            return f"Journal line {i}: {cerr}"
        if class_ref:
            line_detail["ClassRef"] = class_ref
        line_classes.append(class_ref["name"] if class_ref else "")

        # Optional per-line NAME (customer/vendor/employee). QuickBooks
        # requires one on A/R (customer) and A/P (vendor) lines, and without
        # it the entry never shows in vendor/customer reports or searches.
        entity_specs = [
            ("Customer", entry.get("customer_name", "")),
            ("Vendor", entry.get("vendor_name", "")),
            ("Employee", entry.get("employee_name", "")),
        ]
        named = [(k, n) for k, n in entity_specs if n]
        if len(named) > 1:
            return (
                f"Journal line {i}: give ONE of customer_name / vendor_name / "
                "employee_name, not several."
            )
        if named:
            kind, nm = named[0]
            cache_key = f"{kind}:{nm}"
            if cache_key not in name_cache:
                name_cache[cache_key] = await _resolve_name_entity(kind, nm)
            ref, nerr = name_cache[cache_key]
            if nerr:
                return f"Journal line {i}: {nerr}"
            line_detail["Entity"] = {"Type": kind, "EntityRef": ref}

        # Optional per-line sales tax code (Canada/global) so GST/HST
        # adjustments posted by JE flow to the Sales Tax Centre return.
        line_tax = str(entry.get("tax_code", "") or "").strip()
        if line_tax:
            if region is None:
                region = (await _get_region())["region"]
            if region == "US":
                return (
                    f"Journal line {i}: tax_code on journal-entry lines is for "
                    "Canada/global tax editions — US journal entries don't "
                    "carry sales tax codes."
                )
            try:
                tax_id, _ = await _resolve_tax_code(line_tax)
            except ValueError as e:
                return f"Journal line {i}: {e}"
            line_detail["TaxCodeRef"] = {"value": tax_id}
            applicable = str(entry.get("tax_applicable_on", "") or "").strip() or (
                "Purchase" if posting_type == "Debit" else "Sales"
            )
            if applicable not in ("Sales", "Purchase"):
                return (
                    f"Journal line {i}: tax_applicable_on must be 'Sales' or "
                    f"'Purchase' (got '{applicable}')."
                )
            line_detail["TaxApplicableOn"] = applicable

        je_lines.append(
            {
                "DetailType": "JournalEntryLineDetail",
                "Amount": amount,
                "Description": entry.get("description", ""),
                "JournalEntryLineDetail": line_detail,
            }
        )

    if abs(total_debit - total_credit) > 0.01:
        return f"Journal entry does not balance. Debits: {fmt(total_debit)}, Credits: {fmt(total_credit)}. They must be equal."

    dup = await _duplicate_guard("JournalEntry", date, total_debit, allow_duplicate)
    if dup:
        return dup

    je_body = {
        "TxnDate": date,
        "Line": je_lines,
    }
    if memo:
        je_body["PrivateNote"] = memo

    result = await qb_request("POST", "journalentry", json_body=je_body)
    je = result.get("JournalEntry", {})

    classed = [c for c in line_classes if c]
    class_line = f"\n- Classes: {', '.join(sorted(set(classed)))}" if classed else ""
    _audit_log(
        "CREATE_JE",
        f"id={je.get('Id')} date={date} total={fmt(total_debit)} "
        f"lines={len(je_lines)} classes={sorted(set(classed))}",
    )
    return (
        f"Journal entry created!\n"
        f"- ID: {je.get('Id')}\n"
        f"- Date: {date}\n"
        f"- Total: {fmt(total_debit)}\n"
        f"- Lines: {len(je_lines)}" + class_line + (f"\n- Memo: {memo}" if memo else "")
    )


@mcp.tool(annotations={"destructiveHint": True})
async def qb_record_depreciation(
    asset_account: str, amount: float, date: str, memo: str = ""
) -> str:
    """Record period depreciation for a fixed asset the CORRECT way:
    debit Depreciation Expense, credit an Accumulated Depreciation contra
    account (auto-created as a sub-account of the asset if missing) — never
    the asset itself. Requires the asset's cost basis to already be on the
    books. asset_account: fixed-asset account name. date: YYYY-MM-DD."""
    amount = _validate_amount(amount, "amount")
    date = _validate_date(date, "date")

    asset, err = await _resolve_account(asset_account)
    if err:
        return err
    if asset.get("AccountType") != "Fixed Asset":
        return (
            f"'{asset.get('Name')}' is a {asset.get('AccountType')} account, "
            f"not a Fixed Asset — depreciation applies to fixed assets only."
        )
    if asset.get("AccountSubType") == "AccumulatedDepreciation":
        return (
            f"'{asset.get('Name')}' is itself an Accumulated Depreciation "
            f"account — pass the asset's cost account instead."
        )

    # Cost basis must be on the books before depreciating against it
    basis = float(asset.get("CurrentBalance", 0) or 0)
    if basis <= 0:
        return (
            f"'{asset.get('Name')}' has no cost basis on the books (balance "
            f"{fmt(basis)}). Record the asset purchase first (qb_create_expense "
            f"or a journal entry debiting the asset account), then depreciate."
        )

    # Find or create the Accumulated Depreciation contra sub-account
    accum_name = f"Accumulated Depreciation - {asset.get('Name')}"
    accum, _ = await _resolve_account(accum_name)
    created_accum = False
    if not accum or accum.get("AccountSubType") != "AccumulatedDepreciation":
        result = await qb_request(
            "POST",
            "account",
            json_body={
                "Name": accum_name,
                "AccountType": "Fixed Asset",
                "AccountSubType": "AccumulatedDepreciation",
                "SubAccount": True,
                "ParentRef": {"value": asset["Id"]},
            },
        )
        accum = result.get("Account", {})
        if not accum.get("Id"):
            return "Failed to create the Accumulated Depreciation sub-account."
        created_accum = True

    # Find or create Depreciation Expense
    expense, _ = await _resolve_account("Depreciation Expense")
    created_exp = False
    if not expense or expense.get("AccountType") != "Expense":
        result = await qb_request(
            "POST",
            "account",
            json_body={
                "Name": "Depreciation Expense",
                "AccountType": "Other Expense",
                "AccountSubType": "Depreciation",
            },
        )
        expense = result.get("Account", {})
        if not expense.get("Id"):
            return "Failed to create the Depreciation Expense account."
        created_exp = True

    je_body = {
        "TxnDate": date,
        "PrivateNote": memo or f"Depreciation — {asset.get('Name')}",
        "Line": [
            {
                "DetailType": "JournalEntryLineDetail",
                "Amount": amount,
                "Description": f"Depreciation expense — {asset.get('Name')}",
                "JournalEntryLineDetail": {
                    "PostingType": "Debit",
                    "AccountRef": {"value": expense["Id"]},
                },
            },
            {
                "DetailType": "JournalEntryLineDetail",
                "Amount": amount,
                "Description": f"Accumulated depreciation — {asset.get('Name')}",
                "JournalEntryLineDetail": {
                    "PostingType": "Credit",
                    "AccountRef": {"value": accum["Id"]},
                },
            },
        ],
    }
    result = await qb_request("POST", "journalentry", json_body=je_body)
    je = result.get("JournalEntry", {})

    _audit_log(
        "RECORD_DEPRECIATION",
        f"asset={asset.get('Name')} amount={fmt(amount)} je={je.get('Id')}",
    )
    notes = []
    if created_accum:
        notes.append(f"created contra account '{accum_name}'")
    if created_exp:
        notes.append("created 'Depreciation Expense' account")
    return (
        f"Depreciation recorded (JE #{je.get('Id')}, {date})\n"
        f"- Debit: Depreciation Expense {fmt(amount)}\n"
        f"- Credit: {accum_name} {fmt(amount)}\n"
        f"- Asset cost basis untouched: {fmt(basis)}"
        + (f"\n- Setup: {'; '.join(notes)}" if notes else "")
    )


# ===================================================================
# TRANSACTION CREATION — Deposits
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_deposit(
    date: str,
    deposit_to_account: str,
    lines_json: str = "",
    memo: str = "",
    tax_code: str = "",
    linked_txns_json: str = "",
) -> str:
    """Create a bank deposit. date: YYYY-MM-DD. deposit_to_account: name of bank account receiving deposit.
    lines_json: JSON string for direct lines [{"account_name": "...", "amount": 100.00, "description": "...", "customer_name": "..."}] — the optional customer_name puts the NAME on the deposit line so customer sales reports stay complete.
    linked_txns_json: JSON string to deposit payments/sales receipts sitting in UNDEPOSITED FUNDS — the API equivalent of ticking them on the Bank Deposit screen: [{"txn_id": "123", "txn_type": "Payment", "amount": 50.00}] (txn_type: Payment or SalesReceipt; find IDs with qb_list_payments / qb_list_sales_receipts). Either or both of lines_json / linked_txns_json may be given.
    Canada/global editions: optional tax_code applies a sales tax code to each direct deposit line, e.g. 'HST ON' (deposits do not require one).
    """
    dep_acct, dep_err = await _resolve_account(deposit_to_account)
    if dep_err:
        return dep_err

    entries = (
        (json.loads(lines_json) if isinstance(lines_json, str) else lines_json)
        if lines_json
        else []
    )
    linked = (
        (
            json.loads(linked_txns_json)
            if isinstance(linked_txns_json, str)
            else linked_txns_json
        )
        if linked_txns_json
        else []
    )
    if not entries and not linked:
        return "Give lines_json (direct lines) and/or linked_txns_json (Undeposited Funds payments) — the deposit needs at least one line."

    dep_lines = []
    linked_count = 0
    for lt in linked:
        txn_type = str(lt.get("txn_type", "Payment")).strip()
        if txn_type not in ("Payment", "SalesReceipt"):
            return (
                f"linked_txns_json: txn_type must be 'Payment' or 'SalesReceipt' "
                f"(got '{txn_type}')."
            )
        txn_id = str(lt.get("txn_id", "")).strip()
        if not txn_id:
            return "linked_txns_json: each entry needs a txn_id."
        line: dict = {
            "Amount": float(lt.get("amount", 0)),
            "LinkedTxn": [{"TxnId": txn_id, "TxnType": txn_type, "TxnLineId": "0"}],
        }
        dep_lines.append(line)
        linked_count += 1

    for entry in entries:
        acct_name = entry.get("account_name", "")
        amount = float(entry.get("amount", 0))
        desc = entry.get("description", "")

        acct, err = await _resolve_account(acct_name)
        if err:
            return err

        detail: dict = {
            "AccountRef": {"value": acct["Id"], "name": acct["Name"]},
        }
        # Optional NAME on the line — keeps customer sales reports complete.
        cust_name = str(entry.get("customer_name", "") or "").strip()
        if cust_name:
            ref, nerr = await _resolve_name_entity("Customer", cust_name)
            if nerr:
                return nerr
            detail["Entity"] = {"value": ref["value"], "name": ref["name"]}

        dep_lines.append(
            {
                "DetailType": "DepositLineDetail",
                "Amount": amount,
                "Description": desc,
                "DepositLineDetail": detail,
            }
        )

    deposit_body = {
        "TxnDate": date,
        "DepositToAccountRef": {"value": dep_acct["Id"], "name": dep_acct["Name"]},
        "Line": dep_lines,
    }
    if memo:
        deposit_body["PrivateNote"] = memo

    if tax_code:
        region = (await _get_region())["region"]
        if region != "US":
            try:
                tax_id, _ = await _resolve_tax_code(tax_code)
            except ValueError as e:
                return str(e)
            _apply_global_tax(
                deposit_body, "Line", "DepositLineDetail", tax_id, False, region
            )

    result = await qb_request("POST", "deposit", json_body=deposit_body)
    dep = result.get("Deposit", {})
    linked_note = (
        f"\n- Linked from Undeposited Funds: {linked_count} payment(s)"
        if linked_count
        else ""
    )
    return (
        f"Deposit created!{linked_note}\n"
        f"- ID: {dep.get('Id')}\n"
        f"- Date: {date}\n"
        f"- Total: {fmt(dep.get('TotalAmt'))}\n"
        f"- Deposited to: {dep_acct['Name']}"
    )


# ===================================================================
# TRANSACTION CREATION — Transfers
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_transfer(
    date: str, from_account: str, to_account: str, amount: float, memo: str = ""
) -> str:
    """Create a transfer between two accounts. date: YYYY-MM-DD. from_account and to_account are account names. amount is the transfer amount."""
    from_acct, from_err = await _resolve_account(from_account)
    if from_err:
        return f"From account: {from_err}"

    to_acct, to_err = await _resolve_account(to_account)
    if to_err:
        return f"To account: {to_err}"

    transfer_body = {
        "TxnDate": date,
        "Amount": amount,
        "FromAccountRef": {"value": from_acct["Id"], "name": from_acct["Name"]},
        "ToAccountRef": {"value": to_acct["Id"], "name": to_acct["Name"]},
    }
    if memo:
        transfer_body["PrivateNote"] = memo

    result = await qb_request("POST", "transfer", json_body=transfer_body)
    t = result.get("Transfer", {})
    return (
        f"Transfer created!\n"
        f"- ID: {t.get('Id')}\n"
        f"- Date: {date}\n"
        f"- Amount: {fmt(amount)}\n"
        f"- From: {from_acct['Name']} → To: {to_acct['Name']}"
    )


# ===================================================================
# TRANSACTION UPDATE — Generic entity updater
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_update_transaction(
    entity_type: str, entity_id: str, updates_json: str
) -> str:
    """Update an existing transaction. entity_type: Purchase, Deposit, Transfer, JournalEntry, Bill, Invoice, etc. entity_id: the transaction ID. updates_json: JSON string of fields to update (e.g., {"PrivateNote": "new memo", "TxnDate": "2025-01-15"}). Fetches current version first to ensure SyncToken is correct."""
    entity_lower = entity_type.lower()
    current = await qb_read(entity_lower, entity_id)
    entity_data = current.get(entity_type, {})

    if not entity_data:
        return f"{entity_type} with ID {entity_id} not found."

    updates = (
        json.loads(updates_json) if isinstance(updates_json, str) else updates_json
    )
    entity_data.update(updates)

    # A JournalEntry carries server-managed tax fields (TxnTaxDetail /
    # GlobalTaxCalculation) that QBO rejects when echoed back on CA/global-tax
    # books; drop them so an existing JE line (e.g. its AccountRef) can be
    # changed without recreating the JE. See _prepare_journalentry_write.
    result = await qb_request(
        "POST",
        entity_lower,
        json_body=_prepare_journalentry_write(entity_type, entity_data),
    )
    updated = result.get(entity_type, {})
    return (
        f"{entity_type} updated!\n"
        f"- ID: {updated.get('Id')}\n"
        f"- SyncToken: {updated.get('SyncToken')}\n"
        f"- Updated fields: {', '.join(updates.keys())}"
    )


# ===================================================================
# TRANSACTION VOID
# ===================================================================


VOIDABLE_TYPES = {"Invoice", "Payment", "SalesReceipt", "BillPayment", "Check"}


@mcp.tool(annotations={"destructiveHint": True})
async def qb_void_transaction(entity_type: str, entity_id: str) -> str:
    """Void a transaction (keeps it in records but zeroes the amount).
    entity_type: Invoice, Payment, SalesReceipt, BillPayment, or Check — the
    ONLY types QuickBooks can void. Purchases (card charges) and journal
    entries cannot be voided via the API: use qb_delete_transaction, or reduce
    the amount with qb_update_transaction if you need an audit trail."""
    matched = next(
        (t for t in VOIDABLE_TYPES if t.lower() == entity_type.strip().lower()), None
    )
    if matched is None:
        # Refuse BEFORE calling QBO — the old path listed Purchase in its own
        # docstring and let the customer discover the truth via a 500
        # "Unsupported Operation" (user-reported).
        return (
            f"QuickBooks cannot void a {entity_type} — void is supported only "
            f"for: {', '.join(sorted(VOIDABLE_TYPES))}. Use "
            "qb_delete_transaction to remove it, or qb_update_transaction to "
            "reduce the amount if you need an audit trail."
        )
    entity_type = matched
    entity_lower = entity_type.lower()
    current = await qb_read(entity_lower, entity_id)
    entity_data = current.get(entity_type, {})

    if not entity_data:
        return f"{entity_type} with ID {entity_id} not found."

    void_body = {
        "Id": entity_data["Id"],
        "SyncToken": entity_data["SyncToken"],
    }

    try:
        result = await qb_request(
            "POST", f"{entity_lower}?operation=void", json_body=void_body
        )
        voided = result.get(entity_type, {})
        return f"{entity_type} voided!\n- ID: {voided.get('Id')}\n- Original amount: {fmt(entity_data.get('TotalAmt', entity_data.get('Amount')))}"
    except Exception as e:
        return f"Could not void {entity_type} {entity_id}: {str(e)}. Not all transaction types support void."


# ===================================================================
# RECONCILIATION
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_reconcile_invoices(
    start_date: str, end_date: str, invoice_data: str
) -> str:
    """Compare email-extracted invoices against QuickBooks transactions. invoice_data is a JSON string: [{"vendor": "...", "amount": 100.00, "date": "2025-01-15"}]. Dates in YYYY-MM-DD."""
    query = (
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' "
        f"AND TxnDate <= '{end_date}' MAXRESULTS 1000"
    )
    result = await qb_query_all(query)
    qb_purchases = result.get("QueryResponse", {}).get("Purchase", [])

    qb_by_vendor = {}
    for p in qb_purchases:
        vendor = p.get("EntityRef", {}).get("name", "Unknown").lower()
        qb_by_vendor.setdefault(vendor, []).append(
            {
                "amount": float(p.get("TotalAmt", 0)),
                "date": p.get("TxnDate", ""),
                "id": p.get("Id", ""),
            }
        )

    try:
        invoices = (
            json.loads(invoice_data) if isinstance(invoice_data, str) else invoice_data
        )
    except json.JSONDecodeError:
        return (
            "invoice_data must be a JSON array like "
            '[{"vendor": "Acme", "amount": 100.00, "date": "2026-01-15"}].'
        )
    matched = []
    missing = []
    mismatched = []

    for inv in invoices:
        vendor = inv.get("vendor", "").lower()
        amount = float(inv.get("amount", 0))
        date = inv.get("date", "")

        found = False
        for key in qb_by_vendor:
            if vendor in key or key in vendor:
                for qb_txn in qb_by_vendor[key]:
                    if abs(qb_txn["amount"] - amount) < 0.02:
                        matched.append(
                            {
                                "vendor": inv["vendor"],
                                "amount": amount,
                                "qb_id": qb_txn["id"],
                            }
                        )
                        found = True
                        break
                if not found:
                    qb_total = sum(t["amount"] for t in qb_by_vendor[key])
                    mismatched.append(
                        {
                            "vendor": inv["vendor"],
                            "invoice_amount": amount,
                            "qb_total": qb_total,
                        }
                    )
                    found = True
                break

        if not found:
            missing.append({"vendor": inv["vendor"], "amount": amount, "date": date})

    lines = [f"## Reconciliation: {start_date} to {end_date}\n"]
    lines.append(
        f"**Matched:** {len(matched)} | **Missing from QB:** {len(missing)} | **Mismatched:** {len(mismatched)}\n"
    )

    if missing:
        lines.append("### Missing from QuickBooks")
        for m in missing:
            lines.append(f"- {m['vendor']}: {fmt(m['amount'])} ({m['date']})")

    if mismatched:
        lines.append("\n### Amount Mismatches")
        for m in mismatched:
            lines.append(
                f"- {m['vendor']}: Invoice {fmt(m['invoice_amount'])} vs QB {fmt(m['qb_total'])}"
            )

    if matched:
        lines.append(f"\n### Matched ({len(matched)})")
        for m in matched[:10]:
            lines.append(f"- {m['vendor']}: {fmt(m['amount'])}")
        if len(matched) > 10:
            lines.append(f"  ... and {len(matched) - 10} more")

    return "\n".join(lines)


# ===================================================================
# ACCOUNT BALANCE LOOKUP
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_account_balance(account_name: str) -> str:
    """Get the current balance of a specific account by name. Returns account details and balance."""
    accounts = await qb_query(
        f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(account_name)}%' MAXRESULTS 5"
    )
    acct_list = accounts.get("QueryResponse", {}).get("Account", [])

    if not acct_list:
        return f"No account matching '{account_name}' found."

    lines = [f"## Account Balance: '{account_name}'\n"]
    for a in acct_list:
        lines.append(f"- **{a.get('Name')}** (ID: {a.get('Id')})")
        lines.append(f"  Type: {a.get('AccountType')} / {a.get('AccountSubType', '')}")
        lines.append(f"  Balance: {fmt(a.get('CurrentBalance', 0))}")
        lines.append("")
    return "\n".join(lines)


# ===================================================================
# SMART FEATURES — Uncategorized / Duplicates / Auto-Categorize
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_uncategorized_transactions(
    start_date: str = "", end_date: str = "", max_results: int = 100
) -> str:
    """Find transactions that are uncategorized or booked to 'Uncategorized Expense/Income/Asset'.
    Useful for cleaning up books. Dates in YYYY-MM-DD format. If omitted, searches all time.
    """
    # Find uncategorized accounts
    accts = await qb_query(
        "SELECT Id, Name FROM Account WHERE Name LIKE '%ncategorized%' MAXRESULTS 10"
    )
    acct_list = accts.get("QueryResponse", {}).get("Account", [])
    if not acct_list:
        return "No uncategorized accounts found — your books look clean!"

    acct_ids = [a["Id"] for a in acct_list]
    acct_names = {a["Id"]: a["Name"] for a in acct_list}

    # Query purchases hitting those accounts
    date_filter = ""
    if start_date:
        date_filter += f" AND TxnDate >= '{start_date}'"
    if end_date:
        date_filter += f" AND TxnDate <= '{end_date}'"

    all_uncategorized = []
    for acct_id in acct_ids:
        # Fetch every matching purchase (paginated) — a cap here would understate
        # how much is uncategorized, defeating the point of the tool.
        q = f"SELECT * FROM Purchase WHERE AccountRef = '{acct_id}'{date_filter}"
        try:
            result = await qb_query_all(q)
            purchases = result.get("QueryResponse", {}).get("Purchase", [])
            for p in purchases:
                all_uncategorized.append(
                    {
                        "id": p.get("Id"),
                        "date": p.get("TxnDate"),
                        "amount": float(p.get("TotalAmt", 0)),
                        "vendor": p.get("EntityRef", {}).get("name", "Unknown"),
                        "account": acct_names.get(acct_id, "Uncategorized"),
                        "memo": p.get("PrivateNote", ""),
                    }
                )
        except Exception:
            continue

    if not all_uncategorized:
        return "No uncategorized transactions found — everything is categorized!"

    all_uncategorized.sort(key=lambda x: x["date"] or "", reverse=True)
    total = sum(t["amount"] for t in all_uncategorized)  # true total, all rows
    shown = all_uncategorized[:max_results] if max_results else all_uncategorized
    cap_note = (
        f" — showing the first {len(shown)}"
        if len(shown) < len(all_uncategorized)
        else ""
    )
    lines = [
        f"## Uncategorized Transactions ({len(all_uncategorized)} found){cap_note}\n"
    ]
    for t in shown:
        lines.append(
            f"- **{t['date']}** | {t['vendor']} | {fmt(t['amount'])} | {t['account']} | ID: {t['id']}"
        )
        if t["memo"]:
            lines.append(f"  Memo: {t['memo']}")
    lines.append(f"\n**Total uncategorized: {fmt(total)}**")
    return "\n".join(lines)


def _purchase_dup_clusters(purchases, tolerance_days: int = 0):
    """Cluster likely-duplicate purchases: same vendor + same amount within
    ``tolerance_days`` (0 = same day). A vendor+amount combination spread across
    ≥4 distinct days is treated as recurring (subscription/daily spend) — only a
    true same-day repeat within it counts. Returns
    ``(clusters, recurring_suppressed)`` where each cluster is
    ``(vendor, amount, [txns])``. Shared by qb_find_duplicates AND
    qb_books_health_audit so their duplicate counts always agree."""
    from collections import defaultdict

    by_va = defaultdict(list)
    for p in purchases:
        if not p.get("TxnDate"):
            continue
        key = (
            (p.get("EntityRef", {}).get("name", "") or "").lower().strip(),
            round(float(p.get("TotalAmt", 0)), 2),
        )
        by_va[key].append(p)

    def _day_clusters(txns, tol):
        clusters = []
        for t in sorted(txns, key=lambda x: x["TxnDate"]):
            d = datetime.strptime(t["TxnDate"], "%Y-%m-%d")
            for c in clusters:
                if (
                    abs((d - datetime.strptime(c[0]["TxnDate"], "%Y-%m-%d")).days)
                    <= tol
                ):
                    c.append(t)
                    break
            else:
                clusters.append([t])
        return clusters

    clusters, recurring_suppressed = [], 0
    for (vendor, amt), txns in by_va.items():
        if len(txns) < 2:
            continue
        distinct_days = {t["TxnDate"] for t in txns}
        if len(distinct_days) >= 4:
            hits = [c for c in _day_clusters(txns, 0) if len(c) >= 2]
            if hits:
                clusters.extend((vendor, amt, c) for c in hits)
            else:
                recurring_suppressed += 1
            continue
        clusters.extend(
            (vendor, amt, c) for c in _day_clusters(txns, tolerance_days) if len(c) >= 2
        )
    return clusters, recurring_suppressed


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_find_duplicates(
    start_date: str = "",
    end_date: str = "",
    tolerance_days: int = 0,
    max_results: int = 200,
) -> str:
    """Find likely duplicate purchases. By default a duplicate is same VENDOR +
    same AMOUNT + same DAY (tolerance_days=0) — the pattern that is almost always
    a double-entry. Widen tolerance_days to catch near-day repeats. Vendor+amount
    combinations that recur across many days (subscriptions, daily spend) are
    treated as recurring, not duplicates. Dates YYYY-MM-DD (default: current
    year-to-date)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    # Duplicate detection over a TRUNCATED set is meaningless — fetch the whole
    # range (paginated). max_results caps only the displayed clusters below.
    result = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
    )
    purchases = result.get("QueryResponse", {}).get("Purchase", [])
    if not purchases:
        return f"No transactions found between {start_date} and {end_date}."

    clusters, recurring_suppressed = _purchase_dup_clusters(purchases, tolerance_days)
    extra = sum(len(c) - 1 for _, _, c in clusters)
    if not clusters:
        note = (
            f" ({recurring_suppressed} recurring vendor+amount pattern(s) "
            "treated as legitimate)"
            if recurring_suppressed
            else ""
        )
        return (
            f"No likely duplicates between {start_date} and {end_date}"
            f"{note}. Books look clean!"
        )

    clusters.sort(key=lambda x: (len(x[2]), x[1]), reverse=True)
    shown = clusters[:max_results]
    win = "same day" if tolerance_days == 0 else f"within {tolerance_days} day(s)"
    lines = [
        f"## Potential Duplicates — {len(clusters)} cluster(s), "
        f"{extra} extra transaction(s)\n",
        f"*Matched on same vendor + same amount + {win}. "
        "The extra-transaction count is directly comparable to "
        "qb_books_health_audit's duplicate check.*",
    ]
    if recurring_suppressed:
        lines.append(
            f"*Suppressed {recurring_suppressed} recurring vendor+amount "
            "pattern(s) (spread across many days — likely legitimate).*"
        )
    if len(shown) < len(clusters):
        lines.append(f"*Showing the {len(shown)} largest of {len(clusters)} clusters.*")
    lines.append("")
    import re as _re2

    descriptor = _re2.compile(
        r"X{2,}\d{3,4}|\bper (Amex|card|bank) (stat|feed)", _re2.I
    )
    for vendor, amt, txns in shown:
        name = txns[0].get("EntityRef", {}).get("name", "Unknown")
        lines.append(f"**{name}** — {fmt(amt)} × {len(txns)}:")
        for t in txns:
            lines.append(
                f"  - {t['TxnDate']} (ID: {t['Id']}) — "
                f"{t.get('PrivateNote', '') or 'no memo'}"
            )
        # Both-from-feed clusters: bank descriptors on 2+ members with
        # near-adjacent IDs usually means two REAL charges (pending+posted
        # pairs bulk-accepted) — deleting one loses a real transaction, and
        # feed-matched rows can't be deleted via the API anyway (error 6480).
        feedish = [t for t in txns if descriptor.search(t.get("PrivateNote", "") or "")]
        ids = sorted(int(t["Id"]) for t in txns if str(t.get("Id", "")).isdigit())
        adjacent = len(ids) >= 2 and (ids[-1] - ids[0]) <= 10
        if len(feedish) >= 2 and adjacent:
            lines.append(
                "  ⚠️ *Both entries carry bank-feed descriptors with adjacent "
                "IDs — likely two REAL charges (a pending+posted pair). Verify "
                "on the statement before removing anything; if truly "
                "duplicated, fix it in QBO Banking (Undo → Exclude), not by "
                "deleting.*"
            )
        lines.append("")
    lines.append(
        "To remove a confirmed extra copy use `qb_delete_transaction` "
        "(purchases cannot be voided). Feed-matched copies must be fixed in "
        "QBO Banking via Undo → Exclude."
    )
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_auto_categorize_suggestions(
    start_date: str = "", end_date: str = "", max_results: int = 100
) -> str:
    """Suggest categories for uncategorized transactions based on vendor history.
    Analyzes past categorization patterns to recommend correct accounts. Dates in YYYY-MM-DD (default: current year-to-date).
    """
    start_date, end_date = _ytd_range(start_date, end_date)
    # Get uncategorized purchases
    accts = await qb_query(
        "SELECT Id FROM Account WHERE Name LIKE '%ncategorized%' MAXRESULTS 10"
    )
    acct_list = accts.get("QueryResponse", {}).get("Account", [])
    if not acct_list:
        return "No uncategorized accounts found."

    uncategorized = []
    for acct in acct_list:
        q = (
            f"SELECT * FROM Purchase WHERE AccountRef = '{acct['Id']}' "
            f"AND TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        )
        try:
            result = await qb_query_all(q)
            uncategorized.extend(result.get("QueryResponse", {}).get("Purchase", []))
        except Exception:
            continue

    if not uncategorized:
        return "No uncategorized transactions found to categorize."

    # Build vendor → account history from categorized purchases
    all_purchases = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
    )
    categorized = all_purchases.get("QueryResponse", {}).get("Purchase", [])

    from collections import Counter

    vendor_history = {}
    for p in categorized:
        vendor = (p.get("EntityRef", {}).get("name", "") or "").lower().strip()
        if not vendor:
            continue
        line_items = p.get("Line", [])
        for li in line_items:
            detail = li.get("AccountBasedExpenseLineDetail", {})
            acct_name = detail.get("AccountRef", {}).get("name", "")
            if acct_name and "uncategorized" not in acct_name.lower():
                if vendor not in vendor_history:
                    vendor_history[vendor] = Counter()
                vendor_history[vendor][acct_name] += 1

    shown = uncategorized[:max_results] if max_results else uncategorized
    cap = (
        f" — showing the first {len(shown)}; narrow the dates to see the rest"
        if len(shown) < len(uncategorized)
        else ""
    )
    lines = [
        f"## Auto-Categorize Suggestions ({len(uncategorized)} transactions{cap})\n"
    ]
    for p in shown:
        vendor = (p.get("EntityRef", {}).get("name", "") or "").lower().strip()
        date = p.get("TxnDate", "")
        amt = float(p.get("TotalAmt", 0))
        suggestion = "No history — manual review needed"
        if vendor in vendor_history:
            top = vendor_history[vendor].most_common(1)
            if top:
                suggestion = (
                    f"→ **{top[0][0]}** (based on {top[0][1]} past transactions)"
                )

        lines.append(
            f"- {date} | {p.get('EntityRef', {}).get('name', 'Unknown')} | {fmt(amt)} | {suggestion} | ID: {p.get('Id')}"
        )

    lines.append("\nUse `qb_update_transaction` to apply the suggested categories.")
    lines.append(
        "To make a categorization PERMANENT, save it as a rule with "
        "qb_categorization_rules — then qb_apply_categorization_rules clears "
        "future uncategorized batches consistently in one pass."
    )
    return "\n".join(lines)


# Categorization rules are COMPANY-wide (not per-year), so they live in the
# tax_year=0 bucket of the same cross-surface taxpayer store the allocation
# profile uses (local JSON self-hosted; the broker for hosted/stateless).
async def _get_categorization_rules() -> dict:
    return (await _get_allocation_profile(0)).get("categorization_rules") or {}


@mcp.tool(annotations={"destructiveHint": False})
async def qb_categorization_rules(rules_json: str = "", remove_json: str = "") -> str:
    """View, add, or remove this company's saved categorization rules — the
    bookkeeper's memory. A rule maps a vendor/description match to an account:
    when qb_apply_categorization_rules runs, any uncategorized transaction whose
    vendor or memo CONTAINS the pattern (case-insensitive) is reclassified to
    that account. Call with no arguments to VIEW. rules_json: a JSON object like
    {"uber": "Travel", "aws": "Software & Subscriptions"}. remove_json: a JSON
    array of patterns to delete. Rules are company-wide and persist across
    sessions and machines."""
    profile = dict(await _get_allocation_profile(0) or {})
    rules = dict(profile.get("categorization_rules") or {})

    if not rules_json and not remove_json:
        if not rules:
            return (
                "## Categorization rules\n\nNo rules saved yet. Add some:\n"
                '  qb_categorization_rules(rules_json=\'{"uber": "Travel", '
                '"aws": "Software & Subscriptions"}\')\n\n'
                "Tip: run qb_auto_categorize_suggestions first — it proposes "
                "categories from your own history; save the ones you confirm."
            )
        lines = [f"## Categorization rules ({len(rules)})\n"]
        for pat, acct in sorted(rules.items()):
            lines.append(f'  - "{pat}" → {acct}')
        lines.append(
            "\nApply them with qb_apply_categorization_rules (preview first, "
            "then apply=True)."
        )
        return "\n".join(lines)

    warnings = []
    if rules_json:
        try:
            raw = json.loads(rules_json)
            assert isinstance(raw, dict) and raw
            assert all(
                isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                for k, v in raw.items()
            )
        except Exception:
            return (
                'rules_json must be a JSON object like {"uber": "Travel", '
                '"aws": "Software & Subscriptions"} (pattern → account name).'
            )
        chart = await _account_subtype_map()
        for pat, acct in raw.items():
            if chart and acct not in chart:
                warnings.append(
                    f"'{acct}' is not an account in this chart — check the name."
                )
            rules[pat.strip().lower()] = acct.strip()
    if remove_json:
        try:
            gone = json.loads(remove_json)
            assert isinstance(gone, list)
        except Exception:
            return 'remove_json must be a JSON array of patterns, e.g. ["uber"].'
        for pat in gone:
            rules.pop(str(pat).strip().lower(), None)

    profile["categorization_rules"] = rules
    if not await _save_allocation_profile(0, profile):
        return "⚠️ Could not save the rules — try again."
    _audit_log("CATEGORIZATION_RULES", f"count={len(rules)}")
    out = f"✅ Saved — {len(rules)} rule(s) now active.\n"
    for pat, acct in sorted(rules.items()):
        out += f'\n  - "{pat}" → {acct}'
    if warnings:
        out += "\n\n⚠️ " + " ".join(warnings)
    return out


@mcp.tool(annotations={"destructiveHint": True})
async def qb_apply_categorization_rules(
    start_date: str = "",
    end_date: str = "",
    apply: bool = False,
    max_changes: int = 50,
) -> str:
    """Clear the uncategorized backlog using the company's saved rules — the
    daily bookkeeping loop, at scale and CONSISTENT. Scans transactions booked to
    Uncategorized accounts, matches each vendor/memo against the saved rules
    (qb_categorization_rules), and reclassifies the matches. DEFAULTS TO A
    PREVIEW: shows exactly what would change and touches nothing until you re-run
    with apply=True (human confirms every batch — no silent writes). Unmatched
    transactions are listed so you can add rules or use
    qb_auto_categorize_suggestions. Dates YYYY-MM-DD (default all time);
    max_changes caps one batch."""
    rules = await _get_categorization_rules()
    if not rules:
        return (
            "No categorization rules saved yet — add them first:\n"
            '  qb_categorization_rules(rules_json=\'{"uber": "Travel"}\')\n'
            "Then re-run. (qb_auto_categorize_suggestions proposes candidates "
            "from your own history.)"
        )

    accts = await qb_query(
        "SELECT Id, Name FROM Account WHERE Name LIKE '%ncategorized%' MAXRESULTS 10"
    )
    acct_list = accts.get("QueryResponse", {}).get("Account", [])
    if not acct_list:
        return "No uncategorized accounts found — your books look clean!"

    date_filter = ""
    if start_date:
        date_filter += f" AND TxnDate >= '{_sanitize_input(start_date, 'start_date')}'"
    if end_date:
        date_filter += f" AND TxnDate <= '{_sanitize_input(end_date, 'end_date')}'"
    txns = []
    for acct in acct_list:
        q = f"SELECT * FROM Purchase WHERE AccountRef = '{acct['Id']}'{date_filter}"
        try:
            txns.extend(
                (await qb_query_all(q)).get("QueryResponse", {}).get("Purchase", [])
            )
        except Exception:
            continue
    if not txns:
        return "No uncategorized transactions found — nothing to do."

    # Deterministic matching: case-insensitive substring on vendor then memo;
    # the LONGEST matching pattern wins so "amazon web services" beats "amazon".
    ordered = sorted(rules.items(), key=lambda kv: len(kv[0]), reverse=True)

    def _match(txn):
        hay = " ".join(
            [
                txn.get("EntityRef", {}).get("name", ""),
                txn.get("PrivateNote", ""),
                " ".join(
                    ln.get("Description", "") or "" for ln in txn.get("Line", []) or []
                ),
            ]
        ).lower()
        for pat, acct in ordered:
            if pat in hay:
                return pat, acct
        return None, None

    matched, unmatched = [], []
    for t in txns:
        pat, acct = _match(t)
        (matched if pat else unmatched).append((t, pat, acct))

    over_cap = max(0, len(matched) - max_changes)
    batch = matched[:max_changes]

    if not apply:
        lines = [
            f"## Categorization preview — {len(txns)} uncategorized, "
            f"{len(matched)} match a rule\n",
            "**Nothing has been changed.** Review below, then re-run with "
            "apply=True to reclassify this batch.\n",
        ]
        for t, pat, acct in batch:
            lines.append(
                f"  - {t.get('TxnDate', '?')} | "
                f"{t.get('EntityRef', {}).get('name', '?')} | "
                f"{fmt(float(t.get('TotalAmt', 0) or 0))} → **{acct}** "
                f'(rule "{pat}") | ID {t.get("Id")}'
            )
        if over_cap:
            lines.append(f"  … and {over_cap} more beyond max_changes={max_changes}.")
        if unmatched:
            lines.append(f"\n**No rule matched ({len(unmatched)}):**")
            for t, _p, _a in unmatched[:15]:
                lines.append(
                    f"  - {t.get('TxnDate', '?')} | "
                    f"{t.get('EntityRef', {}).get('name', '?')} | "
                    f"{fmt(float(t.get('TotalAmt', 0) or 0))}"
                )
            lines.append(
                "  Add rules for these (qb_categorization_rules) or get AI "
                "proposals from qb_auto_categorize_suggestions."
            )
        return "\n".join(lines)

    ok = failed = 0
    fail_notes = []
    for t, pat, acct in batch:
        res = await qb_reclassify_transaction(
            "Purchase", str(t.get("Id")), acct, memo=f"rule:{pat}"
        )
        if isinstance(res, str) and res.lstrip().startswith("✅"):
            ok += 1
        else:
            failed += 1
            if len(fail_notes) < 5:
                fail_notes.append(f"  - ID {t.get('Id')} → {acct}: {str(res)[:120]}")
    _audit_log("APPLY_CATEGORIZATION_RULES", f"applied={ok} failed={failed}")
    lines = [
        "## Applied categorization rules\n",
        f"  Reclassified: {ok}",
        *([f"  Failed: {failed}"] + fail_notes if failed else []),
        *(
            [f"  Remaining beyond this batch: {over_cap} — re-run to continue."]
            if over_cap
            else []
        ),
        *([f"  Still unmatched (need rules): {len(unmatched)}"] if unmatched else []),
    ]
    return "\n".join(lines)


# ===================================================================
# BATCH OPERATIONS
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_batch_create_expenses(expenses_json: str, tax_code: str = "") -> str:
    """Create multiple expenses in one call. expenses_json is a JSON array of objects:
    [{"vendor_name": "...", "amount": 100, "account_name": "...", "date": "YYYY-MM-DD", "description": "..."}].
    Useful for importing invoices or bulk expense entry.
    Canada/global editions: tax_code applies a sales tax code to every expense, e.g. 'HST ON'; per-item override via a 'tax_code' key in the JSON objects.
    """
    try:
        expenses = json.loads(expenses_json)
    except json.JSONDecodeError:
        return "Error: Invalid JSON. Provide a JSON array of expense objects."

    if not isinstance(expenses, list):
        return "Error: expenses_json must be a JSON array."

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    results = []
    errors = []
    for i, exp in enumerate(expenses):
        try:
            vendor_name = exp.get("vendor_name", "Unknown")
            amount = float(exp.get("amount", 0))
            account_name = exp.get("account_name", "")
            date = exp.get("date", datetime.now().strftime("%Y-%m-%d"))
            description = exp.get("description", "")
            payment_method = exp.get("payment_method", "")

            # Resolve this item's tax code before any create calls
            item_tax_id = default_tax_id
            if region != "US":
                item_code = str(exp.get("tax_code", "") or "").strip()
                if item_code:
                    if item_code not in tax_cache:
                        tax_cache[item_code] = (await _resolve_tax_code(item_code))[0]
                    item_tax_id = tax_cache[item_code]
                if not item_tax_id:
                    errors.append(
                        f"#{i+1}: ❌ {vendor_name} — {_TAX_CODE_REQUIRED_MSG}"
                    )
                    continue

            # Look up vendor
            vendors = await qb_query(
                f"SELECT Id, DisplayName FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 1"
            )
            vendor_list = vendors.get("QueryResponse", {}).get("Vendor", [])
            if not vendor_list:
                # Create vendor
                new_vendor = await qb_request(
                    "POST", "vendor", json_body={"DisplayName": vendor_name}
                )
                vendor_ref = {"value": new_vendor["Vendor"]["Id"], "name": vendor_name}
            else:
                vendor_ref = {
                    "value": vendor_list[0]["Id"],
                    "name": vendor_list[0]["DisplayName"],
                }

            # Look up expense account
            accounts = await qb_query(
                f"SELECT Id, Name FROM Account WHERE Name LIKE '%{_q_escape(account_name)}%' MAXRESULTS 1"
            )
            acct_list = accounts.get("QueryResponse", {}).get("Account", [])
            if not acct_list:
                errors.append(f"#{i+1}: Account '{account_name}' not found")
                continue
            acct_ref = {"value": acct_list[0]["Id"], "name": acct_list[0]["Name"]}

            # Look up payment account if specified
            pay_ref = None
            if payment_method:
                pay_accts = await qb_query(
                    f"SELECT Id, Name FROM Account WHERE Name LIKE '%{_q_escape(payment_method)}%' MAXRESULTS 1"
                )
                pay_list = pay_accts.get("QueryResponse", {}).get("Account", [])
                if pay_list:
                    pay_ref = {"value": pay_list[0]["Id"], "name": pay_list[0]["Name"]}

            body = {
                "PaymentType": "Cash",
                "TxnDate": date,
                "EntityRef": vendor_ref,
                "Line": [
                    {
                        "Amount": amount,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {"AccountRef": acct_ref},
                        "Description": description,
                    }
                ],
            }
            if pay_ref:
                body["AccountRef"] = pay_ref
            _apply_global_tax(
                body,
                "Line",
                "AccountBasedExpenseLineDetail",
                item_tax_id,
                False,
                region,
            )

            resp = await qb_request("POST", "purchase", json_body=body)
            txn_id = resp.get("Purchase", {}).get("Id", "?")
            results.append(
                f"#{i+1}: ✅ {date} | {vendor_name} | {fmt(amount)} → {account_name} (ID: {txn_id})"
            )

        except Exception as e:
            errors.append(f"#{i+1}: ❌ {exp.get('vendor_name', '?')} — {str(e)}")

    lines = ["## Batch Expense Creation Results\n"]
    lines.append(f"**Succeeded:** {len(results)} | **Failed:** {len(errors)}\n")
    if results:
        lines.append("### Created:")
        lines.extend(results)
    if errors:
        lines.append("\n### Errors:")
        lines.extend(errors)
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_batch_create_bills(bills_json: str, tax_code: str = "") -> str:
    """Create multiple bills (accounts payable) in one call. bills_json is a JSON array:
    [{"vendor_name": "...", "amount": 100, "account_name": "...", "date": "YYYY-MM-DD", "due_date": "YYYY-MM-DD", "description": "..."}].
    Useful for importing vendor invoices from email extraction.
    Canada/global editions: tax_code applies a sales tax code to every bill, e.g. 'HST ON'; per-item override via a 'tax_code' key in the JSON objects.
    """
    try:
        bills = json.loads(bills_json)
    except json.JSONDecodeError:
        return "Error: Invalid JSON. Provide a JSON array of bill objects."

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    results = []
    errors = []
    for i, bill in enumerate(bills):
        try:
            vendor_name = bill.get("vendor_name", "Unknown")
            amount = float(bill.get("amount", 0))
            account_name = bill.get("account_name", "")
            date = bill.get("date", datetime.now().strftime("%Y-%m-%d"))
            due_date = bill.get("due_date", date)
            description = bill.get("description", "")

            # Resolve this item's tax code before any create calls
            item_tax_id = default_tax_id
            if region != "US":
                item_code = str(bill.get("tax_code", "") or "").strip()
                if item_code:
                    if item_code not in tax_cache:
                        tax_cache[item_code] = (await _resolve_tax_code(item_code))[0]
                    item_tax_id = tax_cache[item_code]
                if not item_tax_id:
                    errors.append(
                        f"#{i+1}: ❌ {vendor_name} — {_TAX_CODE_REQUIRED_MSG}"
                    )
                    continue

            # Look up or create vendor
            vendors = await qb_query(
                f"SELECT Id, DisplayName FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 1"
            )
            vendor_list = vendors.get("QueryResponse", {}).get("Vendor", [])
            if not vendor_list:
                new_vendor = await qb_request(
                    "POST", "vendor", json_body={"DisplayName": vendor_name}
                )
                vendor_ref = {"value": new_vendor["Vendor"]["Id"], "name": vendor_name}
            else:
                vendor_ref = {
                    "value": vendor_list[0]["Id"],
                    "name": vendor_list[0]["DisplayName"],
                }

            # Look up expense account
            accounts = await qb_query(
                f"SELECT Id, Name FROM Account WHERE Name LIKE '%{_q_escape(account_name)}%' MAXRESULTS 1"
            )
            acct_list = accounts.get("QueryResponse", {}).get("Account", [])
            if not acct_list:
                errors.append(f"#{i+1}: Account '{account_name}' not found")
                continue
            acct_ref = {"value": acct_list[0]["Id"], "name": acct_list[0]["Name"]}

            body = {
                "VendorRef": vendor_ref,
                "TxnDate": date,
                "DueDate": due_date,
                "Line": [
                    {
                        "Amount": amount,
                        "DetailType": "AccountBasedExpenseLineDetail",
                        "AccountBasedExpenseLineDetail": {"AccountRef": acct_ref},
                        "Description": description,
                    }
                ],
            }
            _apply_global_tax(
                body,
                "Line",
                "AccountBasedExpenseLineDetail",
                item_tax_id,
                False,
                region,
            )

            resp = await qb_request("POST", "bill", json_body=body)
            bill_id = resp.get("Bill", {}).get("Id", "?")
            results.append(
                f"#{i+1}: ✅ {date} | {vendor_name} | {fmt(amount)} → {account_name} (Bill ID: {bill_id})"
            )

        except Exception as e:
            errors.append(f"#{i+1}: ❌ {bill.get('vendor_name', '?')} — {str(e)}")

    lines = ["## Batch Bill Creation Results\n"]
    lines.append(f"**Succeeded:** {len(results)} | **Failed:** {len(errors)}\n")
    if results:
        lines.append("### Created:")
        lines.extend(results)
    if errors:
        lines.append("\n### Errors:")
        lines.extend(errors)
    return "\n".join(lines)


# ===================================================================
# ADVANCED REPORTS — Period Comparison, Runway, Burn Rate
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_compare_periods(
    report_type: str,
    period1_start: str,
    period1_end: str,
    period2_start: str,
    period2_end: str,
) -> str:
    """Compare two time periods side-by-side. report_type: 'ProfitAndLoss' or 'BalanceSheet'.
    Shows each period's totals and the dollar/percentage change. Dates in YYYY-MM-DD."""
    if report_type not in ("ProfitAndLoss", "BalanceSheet"):
        return "Error: report_type must be 'ProfitAndLoss' or 'BalanceSheet'."

    def extract_rows(report_data):
        rows = {}

        def _walk(row_list, prefix=""):
            for section in row_list:
                col_data = section.get("ColData", [])
                if len(col_data) >= 2:
                    name = col_data[0].get("value", "")
                    try:
                        val = float(col_data[-1].get("value", "0"))
                    except (ValueError, TypeError):
                        val = 0
                    full_name = f"{prefix}{name}" if prefix else name
                    rows[full_name] = val
                summary = section.get("Summary", {})
                if summary:
                    cols = summary.get("ColData", [])
                    if len(cols) >= 2:
                        try:
                            rows[cols[0].get("value", "")] = float(
                                cols[-1].get("value", "0")
                            )
                        except (ValueError, TypeError):
                            pass
                nested = section.get("Rows", {}).get("Row", [])
                if nested:
                    header = section.get("Header", {}).get("ColData", [{}])
                    group_name = header[0].get("value", "") if header else ""
                    _walk(nested, f"{group_name} > " if group_name else prefix)
            return rows

        report_rows = report_data.get("Rows", {}).get("Row", [])
        _walk(report_rows)
        return rows

    r1 = await qb_request(
        "GET",
        f"reports/{report_type}",
        params={"start_date": period1_start, "end_date": period1_end},
    )
    r2 = await qb_request(
        "GET",
        f"reports/{report_type}",
        params={"start_date": period2_start, "end_date": period2_end},
    )

    rows1 = extract_rows(r1)
    rows2 = extract_rows(r2)
    all_keys = sorted(set(list(rows1.keys()) + list(rows2.keys())))

    lines = [f"## {report_type} Period Comparison\n"]
    lines.append(
        f"| Account | {period1_start}→{period1_end} | {period2_start}→{period2_end} | Change | % Change |"
    )
    lines.append("|---|---|---|---|---|")

    for key in all_keys:
        v1 = rows1.get(key, 0)
        v2 = rows2.get(key, 0)
        change = v2 - v1
        pct = (change / abs(v1) * 100) if v1 != 0 else 0
        sign = "+" if change >= 0 else ""
        lines.append(
            f"| {key} | {fmt(v1)} | {fmt(v2)} | {sign}{fmt(change)} | {sign}{pct:.1f}% |"
        )

    return "\n".join(lines)


def _pl_income_expense_totals(pl_result: dict) -> tuple:
    """(total_income, total_expenses) as positive magnitudes from a P&L report.

    Income comes from the **Total Income** section ONLY — summary labels
    containing net/gross/operating (Net Income, Gross Profit, Net Operating
    Income) are excluded, because matching a bare "income" substring on those is
    how the burn/runway tools were silently reading *Net Income* (a negative) as
    revenue and double-counting the burn. Expenses are summed across all expense
    sections. Both are >= 0 so callers compute burn = expenses - income."""
    income = 0.0
    expenses = 0.0
    for section in pl_result.get("Rows", {}).get("Row", []):
        cols = section.get("Summary", {}).get("ColData", [])
        if len(cols) < 2:
            continue
        label = cols[0].get("value", "").lower().strip()
        try:
            val = float(cols[-1].get("value", "0") or 0)
        except (ValueError, TypeError):
            val = 0.0
        if "income" in label and not any(
            w in label for w in ("net", "gross", "operating")
        ):
            income += val
        elif "expense" in label and "net" not in label:
            expenses += abs(val)
    return max(0.0, income), expenses


async def _bank_cash_on_hand() -> float:
    """Sum of Bank-type account balances (cash on hand). Queries Account
    directly — the balance-sheet 'bank' section-header scan missed nested rows."""
    try:
        r = await qb_query(
            "SELECT * FROM Account WHERE AccountType = 'Bank' MAXRESULTS 50"
        )
        return sum(
            float(a.get("CurrentBalance", 0) or 0)
            for a in r.get("QueryResponse", {}).get("Account", [])
        )
    except Exception:
        return 0.0


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_monthly_burn_rate(months_back: int = 6) -> str:
    """Calculate monthly burn rate based on the last N months of expenses.
    Returns monthly totals, average burn, and trend. Useful for runway planning."""
    from datetime import date

    today = date.today()
    monthly_data = []

    for i in range(months_back, 0, -1):
        # Calculate month start/end
        m = today.month - i
        y = today.year
        while m <= 0:
            m += 12
            y -= 1
        month_start = f"{y}-{m:02d}-01"
        if m == 12:
            month_end = f"{y}-12-31"
        else:
            next_m_start = date(y if m < 12 else y + 1, (m % 12) + 1, 1)
            month_end = (next_m_start - timedelta(days=1)).strftime("%Y-%m-%d")

        result = await qb_request(
            "GET",
            "reports/ProfitAndLoss",
            params={"start_date": month_start, "end_date": month_end},
        )

        # Income (Total Income, not Net Income) + summed expenses, both positive
        total_income, total_expense = _pl_income_expense_totals(result)

        from calendar import month_abbr

        monthly_data.append(
            {
                "month": f"{month_abbr[m]} {y}",
                "expenses": total_expense,
                "income": total_income,
                "net": total_income - total_expense,
            }
        )

    avg_burn = (
        sum(d["expenses"] for d in monthly_data) / len(monthly_data)
        if monthly_data
        else 0
    )
    avg_income = (
        sum(d["income"] for d in monthly_data) / len(monthly_data)
        if monthly_data
        else 0
    )
    avg_net = (
        sum(d["net"] for d in monthly_data) / len(monthly_data) if monthly_data else 0
    )

    lines = ["## Monthly Burn Rate Analysis\n"]
    lines.append("| Month | Income | Expenses | Net |")
    lines.append("|---|---|---|---|")
    for d in monthly_data:
        lines.append(
            f"| {d['month']} | {fmt(d['income'])} | {fmt(d['expenses'])} | {fmt(d['net'])} |"
        )
    lines.append(f"\n**Average Monthly Burn:** {fmt(avg_burn)}")
    lines.append(f"**Average Monthly Income:** {fmt(avg_income)}")
    lines.append(f"**Average Monthly Net:** {fmt(avg_net)}")

    # Trend (is burn increasing or decreasing?)
    if len(monthly_data) >= 3:
        first_half = sum(d["expenses"] for d in monthly_data[: len(monthly_data) // 2])
        second_half = sum(d["expenses"] for d in monthly_data[len(monthly_data) // 2 :])
        if second_half > first_half * 1.1:
            lines.append(
                "\n⚠️ **Trend: Expenses increasing** — burn rate growing over time."
            )
        elif second_half < first_half * 0.9:
            lines.append(
                "\n✅ **Trend: Expenses decreasing** — spending is tightening."
            )
        else:
            lines.append("\n📊 **Trend: Stable** — expenses roughly consistent.")

    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_runway_calculator(
    current_cash: float = 0, monthly_revenue: float = 0, monthly_expenses: float = 0
) -> str:
    """Calculate runway (months until cash runs out). If amounts are 0, auto-calculates from last 3 months of QB data.
    Returns months of runway and recommendations."""
    if current_cash == 0:
        current_cash = await _bank_cash_on_hand()

    if monthly_expenses == 0 or monthly_revenue == 0:
        from datetime import date

        today = date.today()
        start_3mo = (today - timedelta(days=90)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        result = await qb_request(
            "GET",
            "reports/ProfitAndLoss",
            params={"start_date": start_3mo, "end_date": end},
        )
        income, expenses = _pl_income_expense_totals(result)
        monthly_revenue = income / 3
        monthly_expenses = expenses / 3

    net_burn = monthly_expenses - monthly_revenue

    header = (
        f"## Runway Calculator\n\n"
        f"**Cash on hand:** {fmt(current_cash)}\n"
        f"**Monthly revenue:** {fmt(monthly_revenue)}\n"
        f"**Monthly expenses:** {fmt(monthly_expenses)}\n"
    )

    if net_burn <= 0:
        return (
            header + f"\n✅ **Cash-flow positive!** Revenue covers expenses "
            f"with {fmt(abs(net_burn))}/month to spare — no cash runway limit "
            f"at the current rate."
        )

    if current_cash <= 0:
        return (
            header + f"**Net monthly burn:** {fmt(net_burn)}\n\n"
            f"🔴 **No runway** — the cash balance is {fmt(current_cash)} "
            f"(zero or negative) while burning {fmt(net_burn)}/month. Raise "
            f"cash or cut costs immediately."
        )

    runway_months = current_cash / net_burn

    lines = ["## Runway Calculator\n"]
    lines.append(f"**Cash on hand:** {fmt(current_cash)}")
    lines.append(f"**Monthly revenue:** {fmt(monthly_revenue)}")
    lines.append(f"**Monthly expenses:** {fmt(monthly_expenses)}")
    lines.append(f"**Net monthly burn:** {fmt(net_burn)}")
    lines.append(f"\n### 🏃 Runway: {runway_months:.1f} months")

    if runway_months < 3:
        lines.append(
            "\n🔴 **CRITICAL** — Less than 3 months of runway. Immediate action needed."
        )
    elif runway_months < 6:
        lines.append(
            "\n🟡 **WARNING** — Less than 6 months. Begin fundraising or cost-cutting."
        )
    elif runway_months < 12:
        lines.append(
            "\n🟢 **OK** — 6-12 months of runway. Plan ahead for sustainability."
        )
    else:
        lines.append("\n✅ **HEALTHY** — 12+ months of runway.")

    return "\n".join(lines)


# ===================================================================
# TAX TOOLS — Schedule C, Quarterly Estimates, Deductions, Depreciation
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "For Canadian books use qb_t2125_summary.")
async def qb_schedule_c(tax_year: str = "2024") -> str:
    """Generate IRS Schedule C (Profit or Loss from Business) line-by-line mapping.
    Maps QuickBooks expense categories to Schedule C lines for tax filing. tax_year: YYYY format.
    """
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"

    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start, "end_date": end, "summarize_column_by": "Total"},
    )

    # Chart-of-accounts maps (P&L rows carry only names) — subtype for
    # classification, FQN so home-office sub-accounts are caught by parent chain.
    name_sub, name_fqn = await _chart_maps()

    # Income lines, split correctly (the old code read section summaries in a
    # loop, so 'Total Other Income' overwrote 'Total Income' and every Sales /
    # Refund account was dropped). Sales → Line 1; refunds/discounts → Line 2;
    # interest & other income → Line 6 (NOT gross receipts).
    gross_receipts, returns_allow, cogs, other_income = _pl_income_breakdown(
        result, name_sub
    )
    net_receipts = round(gross_receipts - returns_allow, 2)  # Line 3
    gross_profit = round(net_receipts - cogs, 2)  # Line 5
    gross_income = round(gross_profit + other_income, 2)  # Line 7

    # Expenses: classify → ALLOCATE (taxpayer %) → LIMIT (statutory %). Home
    # accounts route to Form 8829; the profile supplies the business-use %.
    profile = await _get_allocation_profile(int(tax_year))
    expense_dict = _extract_pl_expense_accounts(result)
    res = _map_expenses_to_schedule_c(expense_dict, name_sub, profile, name_fqn)
    pl_total = _pl_expense_total(result)

    lines = [f"## IRS Schedule C — {tax_year}\n"]
    lines.append(f"**Line 1 — Gross receipts or sales:** {fmt(gross_receipts)}")
    if returns_allow:
        lines.append(f"**Line 2 — Returns and allowances:** {fmt(returns_allow)}")
        lines.append(f"**Line 3 — Net receipts:** {fmt(net_receipts)}")
    if cogs:
        lines.append(f"**Line 4 — Cost of goods sold:** {fmt(cogs)}")
        lines.append(f"**Line 5 — Gross profit:** {fmt(gross_profit)}")
    if other_income:
        lines.append(f"**Line 6 — Other income (interest, etc.):** {fmt(other_income)}")
    lines.append(f"**Line 7 — Gross income:** {fmt(gross_income)}\n")

    _render_schedule_c_expenses(res, profile, tax_year, gross_income, pl_total, lines)
    return "\n".join(lines) + tax_data_footer(int(tax_year))


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Use qb_estimate_instalments for CRA instalments + CPP.")
async def qb_estimate_quarterly_tax(
    tax_year: str = "2025", filing_status: str = "single", state: str = ""
) -> str:
    """Estimate quarterly tax payments (federal + state) based on YTD P&L.
    filing_status: single, married_joint, married_separate. state: two-letter
    code (MA, CA, ...); auto-detected from the QuickBooks company address
    when omitted."""
    from datetime import date

    today = date.today()
    year = int(tax_year)
    start = f"{year}-01-01"
    end = min(today.strftime("%Y-%m-%d"), f"{year}-12-31")

    result = await qb_request(
        "GET", "reports/ProfitAndLoss", params={"start_date": start, "end_date": end}
    )

    # Income split correctly (never let 'Other Income' overwrite Sales); gross
    # income = net receipts − COGS + other income. Expenses summed across BOTH
    # 'Total Expenses' and 'Total Other Expenses' (the old `=` kept only the
    # last section, understating expenses).
    gr, ret, cogs, oth = _pl_income_breakdown(result)
    total_income = round(gr - ret - cogs + oth, 2)
    total_expenses = 0.0
    report_rows = result.get("Rows", {}).get("Row", [])
    for section in report_rows:
        cols = section.get("Summary", {}).get("ColData", [])
        if len(cols) >= 2:
            label = cols[0].get("value", "").lower()
            try:
                val = float(cols[-1].get("value", "0") or 0)
            except (ValueError, TypeError):
                val = 0.0
            if "expense" in label and "net" not in label:
                total_expenses += abs(val)

    net_income = round(total_income - total_expenses, 2)

    # Self-employment tax + federal brackets from the tax-data registry.
    # Future years fall back to the latest tables WITH a visible note
    # (Constitution: never silently reuse stale rates).
    try:
        ss_wage_base, _ss_note = tax_value_or_latest("SS_WAGE_BASE", year)
        params, _fed_note = tax_value_or_latest("FED_BRACKETS", year)
    except TaxDataError as e:
        return str(e)
    vintage_notes = [n for n in (_ss_note, _fed_note) if n]

    se_base = net_income * _SE_NET_EARNINGS_FACTOR if net_income > 0 else 0
    se_tax = min(se_base, ss_wage_base) * _SE_SS_RATE + se_base * _SE_MEDICARE_RATE

    adjusted_income = net_income - (se_tax / 2)  # SE deduction
    standard_deduction = (
        params["std_single"]
        if filing_status in ("single", "married_separate")
        else params["std_married"]
    )

    taxable = max(0, adjusted_income - standard_deduction)
    thresholds = (
        params["single"]
        if filing_status in ("single", "married_separate")
        else params["married_joint"]
    )
    sizes = (
        [thresholds[0]]
        + [thresholds[i] - thresholds[i - 1] for i in range(1, len(thresholds))]
        + [float("inf")]
    )
    brackets = list(zip(sizes, _RATES))
    federal_tax = 0

    remaining = taxable
    for bracket_size, rate in brackets:
        if remaining <= 0:
            break
        amount = min(remaining, bracket_size)
        federal_tax += amount * rate
        remaining -= amount

    # State tax estimate
    state = state.strip().upper()
    if not state:
        state = (await _get_region()).get("subdivision", "")
    entry = _US_STATE_TAX.get(state)
    if entry:
        rate, kind = entry
        state_tax = max(0, net_income) * rate
        if kind == "none":
            state_rate_desc = f"{state} — no state income tax on earned income"
        elif kind == "flat":
            state_rate_desc = f"{state} flat {rate * 100:g}% income tax"
        else:
            state_rate_desc = (
                f"{state} progressive — ~{rate * 100:g}% effective-rate approximation"
            )
    else:
        state_tax = max(0, net_income) * 0.05  # Generic estimate
        state_rate_desc = (
            f"{state or 'state unknown'} — generic ~5% estimate "
            f"(pass state=XX for a better one)"
        )

    total_annual = federal_tax + se_tax + state_tax
    quarterly = total_annual / 4

    # Determine which quarters remain
    quarter_due = {1: "Apr 15", 2: "Jun 15", 3: "Sep 15", 4: "Jan 15 (next year)"}
    current_quarter = (today.month - 1) // 3 + 1

    lines = [f"## Estimated Quarterly Tax — {tax_year}\n"]
    for note in vintage_notes:
        lines.append(f"⚠️ {note}")
    lines.append(f"**YTD Net Income:** {fmt(net_income)} ({start} to {end})")
    lines.append(f"**Filing Status:** {filing_status}")
    lines.append(f"**State:** {state or '(unknown)'}\n")

    lines.append("### Tax Breakdown:")
    lines.append(f"- Federal income tax: {fmt(federal_tax)}")
    lines.append(f"- Self-employment tax: {fmt(se_tax)}")
    lines.append(
        f"  (Social Security: {fmt(min(se_base, ss_wage_base) * 0.124)}, Medicare: {fmt(se_base * 0.029)})"
    )
    lines.append(f"- {state_rate_desc}: {fmt(state_tax)}")
    lines.append(f"\n**Total estimated annual tax: {fmt(total_annual)}**")
    lines.append(f"**Each quarterly payment: {fmt(quarterly)}**")
    lines.append(
        "\n*State tax is a planning approximation — flat-state rates "
        "are statutory; progressive states use a rough effective rate.*"
    )

    lines.append("\n### Quarterly Due Dates:")
    for q, due in quarter_due.items():
        status = (
            "✅ Past"
            if q < current_quarter
            else ("⏳ Current" if q == current_quarter else "📅 Upcoming")
        )
        lines.append(f"  Q{q}: {due} — {fmt(quarterly)} ({status})")

    if net_income <= 0:
        profile_q = await _get_allocation_profile(str(year))
        lines.append(
            "\n📋 **Note:** With a net loss, no estimated payments are due. "
            + _loss_framing(str(profile_q.get("entity_type", "") or ""), net_income)
        )

    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "CA deduction guidance will come from qb_t2125_summary.")
async def qb_deduction_finder(tax_year: str = "") -> str:
    """Analyze books for commonly missed tax deductions. Checks for home office,
    vehicle expenses, health insurance, retirement contributions, startup costs,
    Section 179, and more. Returns suggestions with estimated savings.
    tax_year defaults to the current year."""
    from datetime import date as _date

    if not tax_year:
        tax_year = str(_date.today().year)
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"

    result = await qb_request(
        "GET", "reports/ProfitAndLoss", params={"start_date": start, "end_date": end}
    )

    expense_dict = {}
    total_income = 0
    total_expenses = 0
    report_rows = result.get("Rows", {}).get("Row", [])

    def extract_all(rows, out):
        for section in rows:
            col_data = section.get("ColData", [])
            if len(col_data) >= 2:
                name = col_data[0].get("value", "")
                try:
                    val = float(col_data[-1].get("value", "0"))
                except (ValueError, TypeError):
                    val = 0
                if val != 0:
                    out[name] = val
            nested = section.get("Rows", {}).get("Row", [])
            if nested:
                extract_all(nested, out)

    for section in report_rows:
        summary = section.get("Summary", {})
        cols = summary.get("ColData", [])
        if len(cols) >= 2:
            label = cols[0].get("value", "").lower()
            try:
                val = float(cols[-1].get("value", "0"))
            except (ValueError, TypeError):
                val = 0
            # Accumulate across ALL income/expense sections — a P&L has both
            # "Expenses" and "Other Expenses" as separate top-level sections, so
            # assigning (=) here kept only the last one ("Other Expenses"), badly
            # understating the total and the NOL. Sum them instead.
            if "income" in label and "net" not in label:
                total_income += val
            elif "expense" in label and "net" not in label:
                total_expenses += abs(val)
        nested = section.get("Rows", {}).get("Row", [])
        if nested:
            extract_all(nested, expense_dict)

    findings = []
    estimated_savings = 0

    # Canonical net (SAME engine as qb_schedule_c) so the loss figure and the
    # limitation gating reflect LIMITED deductions (meals at 50%), not the raw
    # book total. Income-limited items are capped at net SE income; at a loss
    # they resolve to $0 this year rather than a fabricated gross value.
    name_sub, name_fqn = await _chart_maps()
    profile = await _get_allocation_profile(int(tax_year))
    gr, ra, cogs_c, oi = _pl_income_breakdown(result, name_sub)
    gross_income = round(gr - ra - cogs_c + oi, 2)
    res = _map_expenses_to_schedule_c(
        _extract_pl_expense_accounts(result), name_sub, profile, name_fqn
    )
    # Totals from the SHARED helper — identical to qb_schedule_c's Line 28 / 31, so
    # this tool can't diverge. Non-deductible items (charitable, entertainment) are
    # excluded from Line 28 by the helper (they inflated it and the loss before).
    T = _schedule_c_totals(res, profile, tax_year, gross_income)
    deductible = T["line28"]
    home_allowed = T["home_allowed"]
    home_total = T["home_indirect_total"]
    ho = profile.get("home_office") or {}
    ho_pct = float(ho.get("percentage") or 0)
    se_net = T["net"]  # Schedule C Line 31 — matches qb_schedule_c
    income_cap = max(0.0, se_net)  # income-limited deductions can't exceed this
    net_income = se_net  # report the TAX net, not the raw book net
    at_a_loss = se_net < 0

    # Home office — read the PROFILE (and the books), not just account names. If a
    # percentage or designated accounts are configured, it IS being claimed.
    home_configured = (
        ho_pct > 0
        or bool(ho.get("accounts"))
        or bool(res["home_indirect"])
        or any("home" in k.lower() and "office" in k.lower() for k in expense_dict)
        or any("rent" in k.lower() for k in expense_dict)
    )
    if home_configured:
        claimed = fmt(home_allowed) if ho_pct > 0 else "see qb_schedule_c Line 30"
        findings.append(
            {
                "deduction": "Home Office Deduction (IRS Form 8829)",
                "status": "✅ CONFIGURED",
                "details": (
                    f"An allocation profile and/or home accounts are present — Line 30 "
                    f"= {claimed} this year"
                    + (
                        " (limited to income; the excess carries forward)"
                        if home_total * ho_pct > home_allowed + 0.005
                        else ""
                    )
                    + ". Not an unclaimed deduction."
                ),
                "estimate": 0,
            }
        )
    else:
        # Simplified method — but Form 8829 can't create/increase a loss.
        simplified = round(min(1500.0, income_cap), 2)
        findings.append(
            {
                "deduction": "Home Office Deduction (IRS Form 8829)",
                "status": (
                    "🔴 NOT CLAIMED"
                    if not at_a_loss
                    else "🟡 NOT CLAIMED — $0 this year"
                ),
                "details": (
                    "Simplified: $5/sq ft up to 300 sq ft = $1,500 (regular method may be "
                    "higher). "
                    + (
                        "Limited to net profit — you're at a loss this year, so it "
                        "would be $0 and carry forward."
                        if at_a_loss
                        else f"Capped at this year's net profit → {fmt(simplified)}."
                    )
                ),
                "estimate": simplified,
            }
        )
        estimated_savings += simplified

    # Check for vehicle expenses. A prompt to TRACK mileage, not a found deduction
    # — we can't estimate a dollar value without the miles, so don't fabricate one.
    has_vehicle = any(
        "auto" in k.lower()
        or "vehicle" in k.lower()
        or "car" in k.lower()
        or "mileage" in k.lower()
        for k in expense_dict
    )
    if not has_vehicle:
        findings.append(
            {
                "deduction": "Vehicle Expenses (Standard Mileage or Actual)",
                "status": "🟡 CONSIDER",
                "details": (
                    "No vehicle account found. Standard mileage: "
                    + ", ".join(
                        f"{c}¢/mile ({y})"
                        for y, c in sorted(_STD_MILEAGE_CENTS.items())
                    )
                    + ". If you drive for business, track the miles — value depends on them."
                ),
                "estimate": 0,
            }
        )

    # Self-employed health insurance — above-the-line but LIMITED to net SE income.
    # We don't know their premiums (don't invent a number); flag the limit honestly.
    has_health = any(
        "health" in k.lower() or "medical" in k.lower() or "dental" in k.lower()
        for k in expense_dict
    )
    if not has_health:
        findings.append(
            {
                "deduction": "Self-Employed Health Insurance (Schedule 1, Line 17)",
                "status": "🟡 CHECK IF APPLICABLE",
                "details": (
                    "100% of health/dental/vision premiums deductible above-the-line "
                    "(must not have employer coverage) — but capped at net SE income. "
                    + (
                        "You're at a loss this year, so the deduction is $0 (it does not carry "
                        "forward)."
                        if at_a_loss
                        else f"Up to {fmt(income_cap)} this year based on your net profit."
                    )
                ),
                "estimate": 0,
            }
        )

    # Check for retirement contributions
    has_retirement = any(
        "retire" in k.lower()
        or "401k" in k.lower()
        or "sep" in k.lower()
        or "ira" in k.lower()
        for k in expense_dict
    )
    if not has_retirement:
        # Use the finder's tax year (not max()) so 2026 books show 2026 limits
        # even after 2027 values are tabulated — future year falls back to the
        # latest with a mandatory note (Constitution: never silently restate).
        ret_year = int(tax_year)
        ret, _ret_note = tax_value_or_latest("RETIREMENT_LIMITS", ret_year)
        sep_room = round(min(0.25 * income_cap, ret["sep_max"]), 2)
        findings.append(
            {
                "deduction": "Retirement Contributions (SEP-IRA / Solo 401k)",
                "status": "🟡 OPPORTUNITY" if not at_a_loss else "🟡 $0 this year",
                "details": (
                    f"SEP-IRA: up to 25% of net SE income (max ${ret['sep_max']:,} "
                    f"for {ret_year}). Solo 401k: ${ret['solo_401k_deferral']:,} "
                    f"employee + 25% employer. "
                    + (
                        "At a loss this year, so the SEP-IRA employer contribution room "
                        "is $0 (a Solo 401k employee deferral may still be possible from "
                        "other earned income — check with your CPA)."
                        if at_a_loss
                        else f"Your ~25%-of-net-profit room this year: {fmt(sep_room)}."
                    )
                ),
                "estimate": 0,
            }
        )

    # Check for depreciation
    has_depreciation = any(
        "deprec" in k.lower() or "section 179" in k.lower() for k in expense_dict
    )
    if not has_depreciation:
        # Check if there are asset purchases
        findings.append(
            {
                "deduction": "Section 179 / Bonus Depreciation",
                "status": "🟡 CHECK ASSETS",
                "details": "Equipment, computers, furniture can be expensed immediately: §179 up to $2.56M (2026, active business required) or 100% bonus depreciation (permanent under OBBBA for property acquired after Jan 19, 2025; no income limit).",
                "estimate": 0,
            }
        )

    # Check for education/training — a qualitative prompt; no invented dollar value.
    has_education = any(
        "education" in k.lower() or "training" in k.lower() or "course" in k.lower()
        for k in expense_dict
    )
    if not has_education:
        findings.append(
            {
                "deduction": "Education & Training",
                "status": "🟡 CHECK",
                "details": "Courses, certifications, books, conferences related to your business are "
                "deductible if you incurred them — no such expense is on the books yet.",
                "estimate": 0,
            }
        )

    # Check for startup costs (pre-revenue only). net_income is the canonical
    # Schedule C net computed above — not the raw book total.
    if net_income < 0 and total_income == 0:
        findings.append(
            {
                "deduction": "Section 195 Startup Costs",
                "status": "🟡 MAY APPLY",
                "details": "First $5,000 of startup costs deductible in year 1 (phased out dollar-for-dollar above $50K). Remainder amortized over 180 months from commencement — run qb_startup_cost_analysis for the schedule.",
                "estimate": 5000,
            }
        )
        estimated_savings += 5000

    # R&D Tax Credit check (for tech/AI companies)
    has_software = any(
        "software" in k.lower() or "cloud" in k.lower() or "hosting" in k.lower()
        for k in expense_dict
    )
    if has_software:
        sw_total = sum(
            abs(v)
            for k, v in expense_dict.items()
            if any(kw in k.lower() for kw in ["software", "cloud", "hosting", "api"])
        )
        findings.append(
            {
                "deduction": "R&D Tax Credit (Form 6765)",
                "status": "🟡 REVIEW ELIGIBILITY",
                "details": (
                    f"You have {fmt(sw_total)} of software/cloud spend. Note: §41 qualified "
                    "research expenses are WAGES for research, supplies, and contract "
                    "research — third-party SaaS subscriptions generally do NOT qualify. "
                    "This is not an automatic credit; a study is needed to identify any "
                    "qualifying wages/contract research before claiming a dollar figure."
                ),
                "estimate": 0,  # do NOT present a % of SaaS spend as a credit
            }
        )
        findings.append(
            {
                "deduction": "§174A Domestic R&E Expensing",
                "status": "🟢 RESTORED",
                "details": "OBBBA restored 100% immediate expensing of domestic research & software development costs (§174A), ending the 5-year amortization required for 2022–2024. Small businesses may amend/elect to accelerate remaining unamortized 2022–2024 R&E. Foreign R&E remains 15-year.",
                "estimate": 0,
            }
        )

    # Business loss — framing depends on ENTITY TYPE (declared via
    # qb_allocation_profile, never guessed). The old blanket "NOL carryforward"
    # wording told a Schedule C filer his current-year offset was deferred.
    if net_income < 0:
        profile = await _get_allocation_profile(tax_year)
        etype = str(profile.get("entity_type", "") or "")
        findings.append(
            {
                "deduction": "Business Loss Treatment",
                "status": "📋 REVIEW",
                "details": _loss_framing(etype, net_income, revenue=gross_income),
                "estimate": 0,
            }
        )

    lines = [f"## Deduction Finder — {tax_year}\n"]
    lines.append(
        f"**Gross income:** {fmt(gross_income)} | **Deductible expenses:** "
        f"{fmt(deductible)}"
        + (f" + home office {fmt(home_allowed)}" if home_allowed > 0.005 else "")
        + f" | **Net (Schedule C Line 31):** {fmt(net_income)}"
        + ("  ⚠️ a loss" if at_a_loss else "")
        + "\n"
    )

    for f in findings:
        lines.append(f"### {f['status']} {f['deduction']}")
        lines.append(f"{f['details']}")
        if f["estimate"] > 0:
            lines.append(f"**Estimated value this year: {fmt(f['estimate'])}**")
        lines.append("")

    if estimated_savings > 0:
        lines.append(
            f"\n### 💰 Additional deductions identified (income-permitted): "
            f"{fmt(round(estimated_savings, 2))}"
        )
        if at_a_loss:
            lines.append(
                "*You're at a loss this year, so these reduce the loss / carry "
                "forward rather than produce current-year tax savings.*"
            )
        else:
            lines.append(
                f"**Rough tax savings: ~{fmt(round(estimated_savings * 0.30, 2))}** "
                "(at ~30% effective rate)."
            )
    else:
        lines.append(
            "\n*No additional dollar-quantified deductions this year — the items "
            "above are qualitative prompts, or are limited to $0 by your net profit "
            "(they don't create savings at a loss). Review each with your CPA.*"
        )

    return "\n".join(lines) + tax_data_footer()


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Use qb_cca_schedule for CCA classes.")
async def qb_depreciation_schedule(tax_year: str = "") -> str:
    """Generate a depreciation schedule for all fixed assets. Shows Section 179,
    MACRS, and accumulated depreciation for tax year (defaults to the current
    year). Pulls from QB asset accounts."""
    from datetime import date as _date

    if not tax_year:
        tax_year = str(_date.today().year)
    # Fetch fixed-asset accounts (cost accounts + accumulated-depreciation contras)
    assets = await qb_query(
        "SELECT * FROM Account WHERE AccountType IN ('Fixed Asset', 'Other Asset') "
        "MAXRESULTS 100"
    )
    acct_list = assets.get("QueryResponse", {}).get("Account", [])
    if not acct_list:
        return f"No fixed asset accounts found for {tax_year}."

    def _is_contra(nm: str) -> bool:
        low = (nm or "").lower()
        return ("accum" in low and "dep" in low) or low.strip().startswith("less")

    def _tokens(nm: str) -> set:
        stripped = _re.sub(
            r"accumulated|accum\.?|depreciation|deprec\.?|amortization|less|"
            r"[-–—:()]",
            " ",
            nm or "",
            flags=_re.IGNORECASE,
        )
        return {t.lower() for t in stripped.split() if len(t) > 2}

    contras, costs = [], []
    for a in acct_list:
        nm = a.get("Name", "")
        bal = float(a.get("CurrentBalance", 0) or 0)
        (contras if _is_contra(nm) else costs).append((nm, bal, _tokens(nm)))

    def _accum_for(cost_tokens: set) -> float:
        return sum(abs(cb) for _, cb, ct in contras if ct & cost_tokens)

    def _method_life(nm: str):
        low = nm.lower()
        if any(
            k in low for k in ("computer", "laptop", "tablet", "server", "hardware")
        ):
            return "MACRS 5-yr", 5
        if "furniture" in low or "fixture" in low:
            return "MACRS 7-yr", 7
        if any(k in low for k in ("vehicle", "auto", "truck", "car")):
            return "MACRS 5-yr", 5
        if any(k in low for k in ("building", "improvement", "real property")):
            return "SL 39-yr", 39
        if any(k in low for k in ("land",)):
            return "Not depreciable", 0
        return "MACRS 5-yr (default)", 5

    lines = [
        f"## Fixed-Asset Register — {tax_year}\n",
        "### On the books (from QuickBooks)",
        "| Asset | Cost basis | Accumulated deprec. | Net book value | Est. method / life |",
        "|---|---|---|---|---|",
    ]
    total_cost = total_accum = total_net = 0.0
    asset_rows = []  # (name, cost_basis, method, life)
    for name, bal, toks in costs:
        accum = _accum_for(toks)
        if abs(bal) < 1 and accum == 0:
            continue
        net = bal
        cost = net + accum  # QBO CurrentBalance is net book value; gross = net + accum
        method, life = _method_life(name)
        total_cost += cost
        total_accum += accum
        total_net += net
        asset_rows.append((name, cost, method, life))
        life_s = f"{method}" if life else method
        lines.append(f"| {name} | {fmt(cost)} | {fmt(accum)} | {fmt(net)} | {life_s} |")
    lines.append(
        f"| **Totals** | **{fmt(total_cost)}** | **{fmt(total_accum)}** | "
        f"**{fmt(total_net)}** | |"
    )
    lines.append(
        "\n*Cost basis = net book value + the matched “Accumulated "
        "Depreciation” contra account; where the books don’t separate "
        "them, cost ≈ net. QuickBooks Online’s API does **not** expose "
        "per-asset **acquisition / in-service dates** or the elected "
        "**depreciation method** — confirm those from the purchase invoice "
        "and prior-year Form 4562 before filing. Land is not depreciable.*"
    )

    # Forward-looking tax estimate (illustrative straight-line on cost basis)
    lines.append("\n### Forward-looking tax depreciation estimate")
    lines.append("| Asset | Cost basis | Method | Est. annual (SL) |")
    lines.append("|---|---|---|---|")
    total_est = 0.0
    for name, cost, method, life in asset_rows:
        annual = (cost / life) if life else 0.0
        total_est += annual
        lines.append(f"| {name} | {fmt(cost)} | {method} | {fmt(annual)} |")
    lines.append(f"| **Total** | | | **{fmt(total_est)}** |")
    lines.append(
        "\n*Illustrative straight-line estimate on cost basis. Actual **MACRS**, "
        "**§179** (full first-year expensing up to $2,560,000 for 2026), and "
        "**100% bonus** (permanent for property acquired after Jan 19, 2025) depend "
        "on the in-service year and elections and are applied by your CPA on Form "
        "4562. This estimate will **not** match depreciation **booked in your P&L** "
        "(actual recorded entries) — the two are reconciled at tax time.*"
    )

    return "\n".join(lines) + tax_data_footer()


# ===================================================================
# RECONCILIATION & MATCHING
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_match_invoices_to_transactions(
    invoices_json: str, start_date: str, end_date: str, tolerance: float = 2.0
) -> str:
    """Match extracted invoices against QuickBooks transactions. invoices_json is a JSON array:
    [{"vendor": "...", "amount": 100, "date": "YYYY-MM-DD", "description": "..."}].
    tolerance: dollar amount for fuzzy matching. Returns matched, unmatched, and suggestions.
    """
    try:
        invoices = json.loads(invoices_json)
    except json.JSONDecodeError:
        return "Error: Invalid JSON for invoices."

    # Get all transactions in range
    purchases = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    txns = purchases.get("QueryResponse", {}).get("Purchase", [])

    matched = []
    unmatched_invoices = []
    used_txn_ids = set()

    for inv in invoices:
        inv_vendor = (inv.get("vendor", "") or "").lower().strip()
        inv_amount = float(inv.get("amount", 0))
        inv_date = inv.get("date", "")
        best_match = None
        best_score = 0

        for txn in txns:
            if txn["Id"] in used_txn_ids:
                continue
            txn_vendor = (
                (txn.get("EntityRef", {}).get("name", "") or "").lower().strip()
            )
            txn_amount = float(txn.get("TotalAmt", 0))
            txn_date = txn.get("TxnDate", "")

            # Score the match
            score = 0
            if abs(txn_amount - inv_amount) <= tolerance:
                score += 50
            if (
                inv_vendor
                and txn_vendor
                and (inv_vendor in txn_vendor or txn_vendor in inv_vendor)
            ):
                score += 30
            if inv_date == txn_date:
                score += 20
            elif inv_date and txn_date:
                try:
                    d1 = datetime.strptime(inv_date, "%Y-%m-%d")
                    d2 = datetime.strptime(txn_date, "%Y-%m-%d")
                    if abs((d2 - d1).days) <= 7:
                        score += 10
                except (ValueError, TypeError):
                    pass

            if score > best_score and score >= 50:
                best_score = score
                best_match = txn

        if best_match:
            used_txn_ids.add(best_match["Id"])
            matched.append(
                {
                    "invoice": inv,
                    "transaction": best_match,
                    "score": best_score,
                }
            )
        else:
            unmatched_invoices.append(inv)

    lines = ["## Invoice Matching Results\n"]
    lines.append(
        f"**Matched:** {len(matched)} | **Unmatched:** {len(unmatched_invoices)} | **Total invoices:** {len(invoices)}\n"
    )

    if matched:
        lines.append("### Matched Invoices:")
        for m in matched:
            inv = m["invoice"]
            txn = m["transaction"]
            lines.append(
                f"- ✅ {inv.get('vendor', '?')} | Invoice: {fmt(inv.get('amount', 0))} ({inv.get('date', '?')}) → QB: {fmt(float(txn.get('TotalAmt', 0)))} ({txn.get('TxnDate', '?')}) [Score: {m['score']}]"
            )

    if unmatched_invoices:
        lines.append(
            f"\n### Unmatched Invoices ({len(unmatched_invoices)} — need to be created):"
        )
        total_unmatched = 0
        for inv in unmatched_invoices:
            amt = float(inv.get("amount", 0))
            lines.append(
                f"- ❌ {inv.get('vendor', '?')} | {fmt(amt)} | {inv.get('date', '?')} | {inv.get('description', '')}"
            )
            total_unmatched += amt
        lines.append(f"\n**Total unmatched: {fmt(total_unmatched)}**")
        lines.append(
            "\nUse `qb_batch_create_expenses` or `qb_batch_create_bills` to import these."
        )

    return "\n".join(lines)


# ===================================================================
# UTILITIES — Account Management, Vendor Merge, Fiscal Year Close
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_inactivate_account(account_name: str) -> str:
    """Inactivate a QuickBooks account (hide it from active lists without deleting).
    Useful for cleaning up unused or personal accounts. Accepts an exact name, a
    'Parent:Child' full name, or an unambiguous leaf name."""
    # Shared resolver: exact Name → exact FullyQualifiedName → unambiguous leaf,
    # refusing to guess between multiple matches (never silently wrong-account).
    acct, err = await _resolve_account(account_name)
    if err:
        return err

    if not acct.get("Active", True):
        return f"Account '{account_name}' is already inactive."

    balance = float(acct.get("CurrentBalance", 0))
    if abs(balance) > 0.01:
        return f"Cannot inactivate '{account_name}' — it has a balance of {fmt(balance)}. Zero it out first with a journal entry."

    body = {
        "Id": acct["Id"],
        "SyncToken": acct["SyncToken"],
        "Active": False,
        "Name": acct["Name"],
        "AccountType": acct["AccountType"],
    }
    if "AccountSubType" in acct:
        body["AccountSubType"] = acct["AccountSubType"]

    await qb_request("POST", "account", json_body=body)
    return f"✅ Account '{account_name}' (ID: {acct['Id']}) has been inactivated."


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_account(
    name: str,
    account_type: str,
    account_sub_type: str = "",
    description: str = "",
    account_number: str = "",
) -> str:
    """Create a new account in the chart of accounts.
    account_type: Bank, Accounts Receivable, Other Current Asset, Fixed Asset, Other Asset,
    Accounts Payable, Credit Card, Other Current Liability, Long Term Liability, Equity,
    Income, Cost of Goods Sold, Expense, Other Income, Other Expense.
    account_sub_type: varies by type (e.g., 'Checking' for Bank, 'OfficeGeneralAdministrativeExpenses' for Expense).
    """
    # QuickBooks caps these locally — validate before POST so the caller gets a
    # useful message instead of raw QBO error 2050.
    if len(name) > 100:
        return f"Account name is {len(name)} characters; QuickBooks allows at most 100."
    if len(description) > 100:
        return f"Description is {len(description)} characters; QuickBooks allows at most 100."
    body = {
        "Name": name,
        "AccountType": account_type,
    }
    if account_sub_type:
        body["AccountSubType"] = account_sub_type
    if description:
        body["Description"] = description
    if account_number:
        body["AcctNum"] = _sanitize_input(account_number, "account_number")[:20]

    result = await qb_request("POST", "account", json_body=body)
    new_acct = result.get("Account", {})
    num = f" · #{new_acct.get('AcctNum')}" if new_acct.get("AcctNum") else ""
    return (
        f"✅ Created account '{new_acct.get('Name')}' (ID: {new_acct.get('Id')}){num}\n"
        f"  Type: {new_acct.get('AccountType')} / {new_acct.get('AccountSubType', '')}"
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_vendor_summary(
    start_date: str = "", end_date: str = "", top_n: int = 20
) -> str:
    """Rank vendors by total spend within a date range. Shows top N vendors with
    transaction count and total amount. Useful for negotiation and cost analysis.
    Dates in YYYY-MM-DD (default: current year-to-date)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    result = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    purchases = result.get("QueryResponse", {}).get("Purchase", [])

    if not purchases:
        return f"No transactions found between {start_date} and {end_date}."

    from collections import defaultdict

    vendor_totals = defaultdict(lambda: {"count": 0, "total": 0.0})
    for p in purchases:
        vendor = p.get("EntityRef", {}).get("name", "Unknown")
        amt = float(p.get("TotalAmt", 0))
        vendor_totals[vendor]["count"] += 1
        vendor_totals[vendor]["total"] += amt

    sorted_vendors = sorted(
        vendor_totals.items(), key=lambda x: x[1]["total"], reverse=True
    )[:top_n]

    lines = [f"## Top Vendors by Spend: {start_date} to {end_date}\n"]
    lines.append("| Rank | Vendor | Transactions | Total Spend |")
    lines.append("|---|---|---|---|")
    grand_total = 0
    for i, (vendor, data) in enumerate(sorted_vendors, 1):
        lines.append(f"| {i} | {vendor} | {data['count']} | {fmt(data['total'])} |")
        grand_total += data["total"]

    lines.append(
        f"\n**Total across top {len(sorted_vendors)} vendors: {fmt(grand_total)}**"
    )
    lines.append(f"**Total vendors in period: {len(vendor_totals)}**")
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_bill(
    vendor_name: str,
    amount: float,
    account_name: str,
    date: str,
    due_date: str = "",
    description: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
) -> str:
    """Create a single bill (accounts payable) in QuickBooks.
    vendor_name: payee, amount: total, account_name: expense category, date: YYYY-MM-DD.
    due_date: when payment is due (defaults to date if empty).
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; tax_inclusive=True when amount already includes tax.
    """
    if not due_date:
        due_date = date

    # Look up or create vendor
    vendors = await qb_query(
        f"SELECT Id, DisplayName FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 1"
    )
    vendor_list = vendors.get("QueryResponse", {}).get("Vendor", [])
    if not vendor_list:
        new_vendor = await qb_request(
            "POST", "vendor", json_body={"DisplayName": vendor_name}
        )
        vendor_ref = {"value": new_vendor["Vendor"]["Id"], "name": vendor_name}
    else:
        vendor_ref = {
            "value": vendor_list[0]["Id"],
            "name": vendor_list[0]["DisplayName"],
        }

    # Look up expense account
    acct, acct_err = await _resolve_account(account_name)
    if acct_err:
        return acct_err
    acct_ref = {"value": acct["Id"], "name": acct["Name"]}

    body = {
        "VendorRef": vendor_ref,
        "TxnDate": date,
        "DueDate": due_date,
        "Line": [
            {
                "Amount": amount,
                "DetailType": "AccountBasedExpenseLineDetail",
                "AccountBasedExpenseLineDetail": {"AccountRef": acct_ref},
                "Description": description,
            }
        ],
    }

    region = (await _get_region())["region"]
    if region != "US":
        if not tax_code:
            return _TAX_CODE_REQUIRED_MSG
        try:
            tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)
        _apply_global_tax(
            body, "Line", "AccountBasedExpenseLineDetail", tax_id, tax_inclusive, region
        )

    resp = await qb_request("POST", "bill", json_body=body)
    bill = resp.get("Bill", {})
    return (
        f"✅ Created bill #{bill.get('Id')}\n"
        f"  Vendor: {vendor_name} | Amount: {fmt(amount)} | Due: {due_date}\n"
        f"  Category: {acct['Name']}"
    )


async def _profit_loss_by_dimension(start_date, end_date, column, label, needs):
    """Shared P&L-by-dimension. column is the QBO summarize_column_by value —
    which is PLURAL ('Classes'/'Departments'); the singular form is silently
    ignored by QBO and yields a non-columnar P&L (the old 'No class data' bug)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={
            "start_date": start_date,
            "end_date": end_date,
            "summarize_column_by": column,
        },
    )
    col_names = [
        c.get("ColTitle", "") for c in result.get("Columns", {}).get("Column", [])
    ]
    # The dimension columns are those between the Account column and the Total.
    # When tracking is OFF, QuickBooks ignores the grouping and returns either a
    # plain P&L (Account + Total) OR a single "Not Specified" column — both of
    # which would otherwise render as a misleading single-<dimension> P&L.
    dim_cols = [c.strip() for c in col_names[1:-1]] if len(col_names) >= 2 else []
    meaningful = [
        c for c in dim_cols if c and c.lower() not in ("not specified", "total")
    ]
    if not meaningful:
        return (
            f"No {label} breakdown available — this requires QuickBooks {needs} "
            f"and transactions tagged to a {label}. "
            f"(QuickBooks returned an ungrouped P&L, which is NOT a single-{label} "
            f"result.) Use qb_profit_loss for the standard statement."
        )
    lines = [f"## Profit & Loss by {label.title()}: {start_date} to {end_date}\n"]
    _parse_report_rows(result.get("Rows", {}).get("Row", []), lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_profit_loss_by_class(start_date: str = "", end_date: str = "") -> str:
    """Generate a P&L broken down by class (segment/program). Useful for
    multi-segment businesses. Dates in YYYY-MM-DD (default: current year-to-date).
    Returns nothing if class tracking isn't enabled."""
    return await _profit_loss_by_dimension(
        start_date, end_date, "Classes", "class", "class tracking to be enabled"
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_profit_loss_by_department(start_date: str = "", end_date: str = "") -> str:
    """Generate a P&L broken down by department/location. Dates in YYYY-MM-DD
    (default: current year-to-date). Returns nothing if location tracking isn't
    enabled."""
    return await _profit_loss_by_dimension(
        start_date,
        end_date,
        "Departments",
        "department",
        "location tracking to be enabled",
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_balance_sheet_by_class(as_of_date: str = "", basis: str = "") -> str:
    """Balance Sheet with a column per CLASS — the 'Balance Sheet by Class' view
    for spotting offsetting amounts stranded in different class columns (e.g. an
    asset sitting in 'Not Specified' against a matching entry in a program class),
    the thing class-only reclassification entries clean up. as_of_date: YYYY-MM-DD
    (defaults to today). basis: '' (QuickBooks default), 'cash', or 'accrual'.
    Requires class tracking ON in QuickBooks. NOTE: QuickBooks' own Balance Sheet
    by Class can be out of balance within a column when transactions aren't fully
    classed — this reports exactly what QuickBooks returns and never rebalances
    it (Constitution: never fabricate numbers)."""
    as_of_date = _as_of_or_today(as_of_date)
    params = {
        "start_date": as_of_date,
        "end_date": as_of_date,
        # PLURAL 'Classes' — the singular is silently ignored by QBO (same quirk
        # as the by-class P&L).
        "summarize_column_by": "Classes",
    }
    method = _accounting_method(basis)
    if method:
        params["accounting_method"] = method
    report = await qb_request("GET", "reports/BalanceSheet", params=params)

    col_names = [
        c.get("ColTitle", "") for c in report.get("Columns", {}).get("Column", [])
    ]
    dim_cols = [c.strip() for c in col_names[1:-1]] if len(col_names) >= 2 else []
    meaningful = [
        c for c in dim_cols if c and c.lower() not in ("not specified", "total")
    ]
    if not meaningful:
        return (
            "No class breakdown available — Balance Sheet by Class requires class "
            "tracking ON in QuickBooks and balances carrying a class. (QuickBooks "
            "returned an ungrouped Balance Sheet, which is NOT a single-class "
            "result.) Use qb_balance_sheet for the standard statement."
        )

    basis_note = f" · {method} basis" if method else ""
    lines = [f"## Balance Sheet by Class — as of {as_of_date}{basis_note}\n"]
    _parse_report_rows(report.get("Rows", {}).get("Row", []), lines)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_income_summary(start_date: str = "", end_date: str = "") -> str:
    """Get income grouped by source/category for a date range. Complements qb_expense_summary.
    Shows all income accounts and their totals. Dates in YYYY-MM-DD (default: current year-to-date).
    """
    start_date, end_date = _ytd_range(start_date, end_date)
    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start_date, "end_date": end_date},
    )

    income_items = {}
    report_rows = result.get("Rows", {}).get("Row", [])

    def extract_income(rows, out):
        for section in rows:
            col_data = section.get("ColData", [])
            if len(col_data) >= 2:
                name = col_data[0].get("value", "")
                try:
                    val = float(col_data[-1].get("value", "0"))
                except (ValueError, TypeError):
                    val = 0
                if val != 0:
                    out[name] = val
            nested = section.get("Rows", {}).get("Row", [])
            if nested:
                extract_income(nested, out)

    for section in report_rows:
        header = section.get("Header", {}).get("ColData", [{}])
        label = header[0].get("value", "").lower() if header else ""
        if "income" in label and "net" not in label:
            nested = section.get("Rows", {}).get("Row", [])
            if nested:
                extract_income(nested, income_items)

    if not income_items:
        return f"No income found between {start_date} and {end_date}."

    lines = [f"## Income Summary: {start_date} to {end_date}\n"]
    total = 0
    for name, amount in sorted(income_items.items(), key=lambda x: x[1], reverse=True):
        lines.append(f"- **{name}:** {fmt(amount)}")
        total += amount
    lines.append(f"\n**Total Income: {fmt(total)}**")
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_fiscal_year_close_checklist(tax_year: str = "2024") -> str:
    """Generate a year-end close checklist with status checks against QuickBooks data.
    Verifies key items are in order for tax filing: uncategorized transactions, open invoices,
    undeposited funds, equity cleanup, and more."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"

    checks = []

    # 1. Check for uncategorized transactions
    accts = await qb_query(
        "SELECT Id, Name FROM Account WHERE Name LIKE '%ncategorized%' MAXRESULTS 10"
    )
    uncat_accts = accts.get("QueryResponse", {}).get("Account", [])
    uncat_total = 0
    for a in uncat_accts:
        uncat_total += abs(float(a.get("CurrentBalance", 0)))
    if uncat_total > 0:
        checks.append(
            f"🔴 **Uncategorized transactions:** {fmt(uncat_total)} needs categorization"
        )
    else:
        checks.append("✅ **No uncategorized transactions**")

    # 2. Check for open invoices
    open_invoices = await qb_query(
        "SELECT * FROM Invoice WHERE Balance > '0' MAXRESULTS 100"
    )
    inv_list = open_invoices.get("QueryResponse", {}).get("Invoice", [])
    open_balance = sum(float(i.get("Balance", 0)) for i in inv_list)
    if open_balance > 0:
        checks.append(
            f"🟡 **Open invoices:** {len(inv_list)} invoices, {fmt(open_balance)} outstanding"
        )
    else:
        checks.append("✅ **No open invoices**")

    # 3. Check for undeposited funds
    udf = await qb_query(
        "SELECT * FROM Account WHERE Name = 'Undeposited Funds' MAXRESULTS 1"
    )
    udf_accts = udf.get("QueryResponse", {}).get("Account", [])
    if udf_accts:
        udf_balance = float(udf_accts[0].get("CurrentBalance", 0))
        if abs(udf_balance) > 0:
            checks.append(
                f"🟡 **Undeposited funds:** {fmt(udf_balance)} — should be deposited or cleared"
            )
        else:
            checks.append("✅ **Undeposited funds: $0.00**")

    # 4. Check Opening Balance Equity
    obe = await qb_query(
        "SELECT * FROM Account WHERE Name = 'Opening Balance Equity' MAXRESULTS 1"
    )
    obe_accts = obe.get("QueryResponse", {}).get("Account", [])
    if obe_accts:
        obe_balance = float(obe_accts[0].get("CurrentBalance", 0))
        if abs(obe_balance) > 0:
            checks.append(
                f"🟡 **Opening Balance Equity:** {fmt(obe_balance)} — CPA should close to Retained Earnings"
            )
        else:
            checks.append("✅ **Opening Balance Equity: $0.00**")

    # 5. Check for personal accounts still active
    personal_keywords = ["personal", "mortgage", "student loan"]
    all_accts = await qb_query_all(
        "SELECT * FROM Account WHERE Active = true MAXRESULTS 200"
    )
    all_list = all_accts.get("QueryResponse", {}).get("Account", [])
    personal_active = [
        a
        for a in all_list
        if any(kw in a.get("Name", "").lower() for kw in personal_keywords)
    ]
    if personal_active:
        names = ", ".join(a["Name"] for a in personal_active)
        checks.append(f"🟡 **Personal accounts still active:** {names}")
    else:
        checks.append("✅ **No personal accounts active**")

    # 6. P&L summary
    pnl = await qb_request(
        "GET", "reports/ProfitAndLoss", params={"start_date": start, "end_date": end}
    )
    net_income = 0
    for section in pnl.get("Rows", {}).get("Row", []):
        summary = section.get("Summary", {})
        cols = summary.get("ColData", [])
        if len(cols) >= 2 and "net" in cols[0].get("value", "").lower():
            try:
                net_income = float(cols[-1].get("value", "0"))
            except (ValueError, TypeError):
                pass
    checks.append(f"📊 **{tax_year} Net Income (Loss):** {fmt(net_income)}")

    lines = [f"## Fiscal Year-End Close Checklist — {tax_year}\n"]
    for c in checks:
        lines.append(c)

    lines.append("\n### Recommended Next Steps:")
    lines.append("1. Resolve any 🔴 items immediately")
    lines.append("2. Address 🟡 items before filing taxes")
    lines.append("3. Run `qb_schedule_c` for Schedule C line mapping")
    lines.append("4. Run `qb_deduction_finder` for missed deductions")
    lines.append("5. Send CPA handoff package with all reports")

    return "\n".join(lines)


# ===================================================================
# ATTACHMENT / RECEIPT UPLOAD
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_upload_receipt(
    entity_type: str,
    entity_id: str,
    file_name: str,
    file_url: str,
    content_type: str = "image/jpeg",
) -> str:
    """Attach a receipt or document to a QuickBooks transaction.
    entity_type: Purchase, Bill, Invoice, etc. entity_id: transaction ID.
    file_url: public URL of the receipt image/PDF. content_type: MIME type."""
    if _demo_active():
        # This tool uploads via a raw multipart request, so the qb_request
        # demo fallback never sees it — simulate here instead.
        return (
            f"🎭 *Demo Mode* — Attachment simulated!\n\n- File: {file_name}\n"
            f"- Attached to: {entity_type} #{entity_id}\n"
            f"- (No real upload was performed.)"
        )
    token = await get_access_token()
    url = f"{BASE_URL}/v3/company/{get_ctx().realm_id}/upload"

    # Download the file first
    async with httpx.AsyncClient(timeout=30.0) as client:
        file_resp = await client.get(file_url)
        if file_resp.status_code != 200:
            return f"Error: Could not download file from {file_url} (status {file_resp.status_code})"
        file_data = file_resp.content

    # Upload as multipart

    boundary = "----QuickBooksAttachment"
    metadata = json.dumps(
        {
            "AttachableRef": [{"EntityRef": {"type": entity_type, "value": entity_id}}],
            "FileName": file_name,
            "ContentType": content_type,
        }
    )

    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file_metadata_0"\r\n'
            f"Content-Type: application/json\r\n\r\n"
            f"{metadata}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file_content_0"; filename="{file_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        + file_data
        + f"\r\n--{boundary}--\r\n".encode()
    )

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            url,
            content=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
        )
        resp.raise_for_status()
        result = resp.json()

    attachable = result.get("AttachableResponse", [{}])[0].get("Attachable", {})
    return (
        f"✅ Receipt attached to {entity_type} #{entity_id}\n"
        f"  File: {file_name}\n"
        f"  Attachment ID: {attachable.get('Id', '?')}"
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_attachments(
    entity_type: str = "", entity_id: str = "", max_results: int = 25
) -> str:
    """List attachments/receipts. Filter by entity_type and entity_id to see attachments
    for a specific transaction, or leave empty to list all recent attachments."""
    if entity_type and entity_id:
        query = (
            f"SELECT * FROM Attachable WHERE AttachableRef.EntityRef.Type = '{entity_type}' "
            f"AND AttachableRef.EntityRef.Value = '{entity_id}'"
        )
    else:
        query = "SELECT * FROM Attachable"

    result = await qb_query_all(query)
    attachments = result.get("QueryResponse", {}).get("Attachable", [])

    if not attachments:
        return "No attachments found."

    shown = attachments[:max_results] if max_results else attachments
    cap = f" — showing the first {len(shown)}" if len(shown) < len(attachments) else ""
    lines = [f"## Attachments ({len(attachments)} found{cap})\n"]
    for a in shown:
        refs = a.get("AttachableRef", [])
        ref_str = ", ".join(
            f"{r.get('EntityRef', {}).get('type', '?')} #{r.get('EntityRef', {}).get('value', '?')}"
            for r in refs
        )
        lines.append(f"- **{a.get('FileName', 'Unknown')}** (ID: {a.get('Id')})")
        lines.append(
            f"  Size: {a.get('Size', '?')} bytes | Type: {a.get('ContentType', '?')}"
        )
        if ref_str:
            lines.append(f"  Linked to: {ref_str}")
        lines.append("")
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_missing_receipts(
    threshold: float = 75.0, start_date: str = "", end_date: str = ""
) -> str:
    """Find expense transactions at/above a dollar threshold that have NO
    receipt attached in QuickBooks — the IRS substantiation gap (receipts are
    generally required for expenses >= $75; lodging at any amount). threshold:
    default $75. Dates YYYY-MM-DD (default: current year-to-date)."""
    start_date, end_date = _ytd_range(start_date, end_date)
    threshold = _validate_amount(threshold, "threshold")

    # Set of (entity, id) that already have an attachment.
    attached = set()
    try:
        att = await qb_query_all("SELECT * FROM Attachable MAXRESULTS 1000")
        for a in att.get("QueryResponse", {}).get("Attachable", []):
            for r in a.get("AttachableRef", []):
                ref = r.get("EntityRef", {})
                if ref.get("value"):
                    attached.add(
                        (str(ref.get("type", "")).lower(), str(ref.get("value")))
                    )
    except Exception as e:
        logger.debug(f"Attachable query failed: {e}")

    # Account-type map so we can tell a real expense from a credit-card PAYMENT
    # or bank transfer (categorized to a Bank/Equity/liability account) — those
    # don't need a receipt. Same signal qb_books_hygiene uses. INCLUDE inactive
    # accounts: a payment categorized to a *deleted* credit-card account would
    # otherwise resolve to an unknown type and get flagged as a missing receipt.
    active = (
        (await qb_query_all("SELECT * FROM Account"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    inactive = (
        (await qb_query_all("SELECT * FROM Account WHERE Active = false"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    accts = active + inactive
    atype = {a["Id"]: a.get("AccountType", "") for a in accts}
    aname = {a["Id"]: (a.get("Name", "") or "").lower() for a in accts}
    _NON_EXPENSE = {
        "Bank",
        "Equity",
        "Credit Card",
        "Accounts Payable",
        "Accounts Receivable",
        "Other Current Liability",
        "Long Term Liability",
        "Other Current Asset",
        "Fixed Asset",
    }

    def _needs_receipt(t) -> bool:
        """True only if the transaction has a genuine, non-interest expense line.
        A card payment / transfer (category = Bank/Equity/liability) or interest
        is not a substantiation gap."""
        cats = []
        for l in t.get("Line", []):
            d = (
                l.get("AccountBasedExpenseLineDetail")
                or l.get("ItemBasedExpenseLineDetail")
                or {}
            )
            aid = (d.get("AccountRef") or {}).get("value")
            if aid:
                cats.append(aid)
        if not cats:
            return True  # can't tell — don't hide a real gap
        for aid in cats:
            if atype.get(aid, "") in _NON_EXPENSE:
                continue
            if "interest" in aname.get(aid, ""):
                continue
            return True  # a real, non-interest expense line
        return False

    missing = []
    excluded = 0
    for entity in ("Purchase", "Bill"):
        r = await qb_query_all(
            f"SELECT * FROM {entity} WHERE TxnDate >= '{start_date}' AND "
            f"TxnDate <= '{end_date}' MAXRESULTS 1000"
        )
        for t in r.get("QueryResponse", {}).get(entity, []):
            amt = float(t.get("TotalAmt", 0) or 0)
            if amt < threshold:
                continue
            if (entity.lower(), str(t.get("Id", ""))) in attached:
                continue
            if not _needs_receipt(t):
                excluded += 1
                continue
            payee = (t.get("EntityRef") or t.get("VendorRef") or {}).get(
                "name", "(no payee)"
            )
            missing.append(
                {
                    "type": entity,
                    "id": t.get("Id"),
                    "date": t.get("TxnDate", "?"),
                    "payee": payee,
                    "amount": amt,
                }
            )

    missing.sort(key=lambda x: x["amount"], reverse=True)
    excl_note = (
        f" · excluded {excluded} card-payment/transfer/interest "
        "transaction(s) that don't need a receipt"
        if excluded
        else ""
    )
    lines = [
        f"## Transactions Missing Receipts — {start_date} to {end_date}",
        f"*Threshold: {fmt(threshold)} (IRS substantiation guideline){excl_note}.*\n",
    ]
    if not missing:
        lines.append(
            f"✅ Every expense at or above {fmt(threshold)} has a receipt "
            "attached in QuickBooks."
        )
        return "\n".join(lines)
    total = sum(m["amount"] for m in missing)
    lines.append(
        f"**{len(missing)} transactions ({fmt(total)}) are missing a receipt:**\n"
    )
    lines.append("| Date | Payee | Amount | Transaction |")
    lines.append("|---|---|---|---|")
    for m in missing[:100]:
        lines.append(
            f"| {m['date']} | {m['payee']} | {fmt(m['amount'])} | {m['type']} #{m['id']} |"
        )
    if len(missing) > 100:
        lines.append(f"\n*(showing the 100 largest of {len(missing)})*")
    lines.append(
        "\n*Attach receipts with qb_upload_receipt or in QuickBooks. Lodging "
        "requires a receipt at any amount; keep documentation for every "
        "deduction you claim.*"
    )
    return "\n".join(lines)


def _cdc_iter(cdc_response: dict):
    """Yield transaction dicts (with an injected '_entity' key) from a
    QuickBooks CDC response, whatever entity buckets it contains."""
    for block in cdc_response.get("CDCResponse", []) or []:
        for qr in block.get("QueryResponse", []) or []:
            for key, rows in qr.items():
                if isinstance(rows, list):
                    for t in rows:
                        if isinstance(t, dict):
                            t = dict(t)
                            t["_entity"] = key
                            yield t


def _cdc_txn_amount(t: dict):
    """Best transaction amount for a CDC record. A JournalEntry carries TotalAmt
    of 0 — its real amount is the sum of the DEBIT lines — so fall back to the
    line total when TotalAmt is missing/zero (otherwise every JE showed $0.00)."""
    amt = t.get("TotalAmt")
    try:
        if amt not in (None, "") and abs(float(amt)) > 0.005:
            return amt
    except (ValueError, TypeError):
        pass
    total = 0.0
    for ln in t.get("Line", []) or []:
        det = ln.get("JournalEntryLineDetail") or {}
        if det.get("PostingType") == "Debit":
            try:
                total += float(ln.get("Amount", 0) or 0)
            except (ValueError, TypeError):
                pass
    if total > 0.005:
        return round(total, 2)
    return amt if amt not in (None, "") else ""


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_change_audit_trail(since_date: str = "", entities: str = "") -> str:
    """What changed in the books since a date — created, updated, and **deleted**
    transactions, via QuickBooks Change Data Capture. Answers "what changed since
    I last closed this period." since_date: YYYY-MM-DD (default: 7 days ago;
    QuickBooks allows up to ~31 days back). entities: comma-separated (default:
    the common transaction types)."""
    from datetime import date as _d
    from datetime import timedelta as _td

    since = since_date[:10] if since_date else (_d.today() - _td(days=7)).isoformat()
    ent = entities.strip() or (
        "Purchase,Bill,Invoice,JournalEntry,Payment,"
        "Deposit,CreditMemo,VendorCredit,BillPayment"
    )
    try:
        r = await qb_request(
            "GET", "cdc", params={"entities": ent, "changedSince": f"{since}T00:00:00"}
        )
    except Exception as e:
        return (
            f"Change data capture unavailable: {e}. QuickBooks CDC allows a "
            "lookback of up to ~31 days — pick a more recent since_date."
        )

    created, updated, deleted = [], [], []
    for t in _cdc_iter(r):
        status = str(t.get("status", "")).lower()
        meta = t.get("MetaData", {})
        rec = {
            "entity": t.get("_entity", "?"),
            "id": t.get("Id", "?"),
            "name": (
                t.get("EntityRef") or t.get("VendorRef") or t.get("CustomerRef") or {}
            ).get("name", ""),
            "amount": _cdc_txn_amount(t),
            "created": (meta.get("CreateTime", "") or "")[:10],
            "updated": (meta.get("LastUpdatedTime", "") or "")[:10],
        }
        if status == "deleted":
            deleted.append(rec)
        elif rec["created"] and rec["created"] >= since:
            created.append(rec)
        else:
            updated.append(rec)

    def _amt(a):
        try:
            return fmt(float(a))
        except (ValueError, TypeError):
            return "—"

    lines = [
        f"## Change Audit Trail — since {since}\n",
        f"*Created {len(created)} · Updated {len(updated)} · "
        f"**Deleted {len(deleted)}** (QuickBooks Change Data Capture).*",
    ]
    if not (created or updated or deleted):
        lines.append("\nNo transaction changes recorded in this window.")
        return "\n".join(lines)
    for title, group in (
        ("🗑️ Deleted", deleted),
        ("🆕 Created", created),
        ("✏️ Updated", updated),
    ):
        if not group:
            continue
        lines.append(f"\n### {title} ({len(group)})")
        lines.append("| Entity | # | Party | Amount | Changed |")
        lines.append("|---|---|---|---|---|")
        for c in group[:50]:
            lines.append(
                f"| {c['entity']} | {c['id']} | {c['name'] or '—'} | "
                f"{_amt(c['amount'])} | {c['updated'] or c['created']} |"
            )
        if len(group) > 50:
            lines.append(f"\n*(showing 50 of {len(group)})*")
    lines.append(
        "\n*Deleted transactions are the ones to review first when the "
        "books changed after a close. QuickBooks CDC reflects the last "
        "~31 days.*"
    )
    return "\n".join(lines)


# ===================================================================
# RECURRING TRANSACTIONS
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_recurring_transactions(max_results: int = 50) -> str:
    """List all recurring transactions (templates) in QuickBooks.
    Shows recurring bills, invoices, and expenses with their schedules."""
    # QB API uses RecurringTransaction endpoint
    try:
        # Fetch the QBO page max (1000), not the display cap — a silent
        # MAXRESULTS cut hides templates. (STARTPOSITION paging is not reliable
        # on RecurringTransaction across QBO plans, so stay single-page.)
        result = await qb_query("SELECT * FROM RecurringTransaction MAXRESULTS 1000")
        recurrings = result.get("QueryResponse", {}).get("RecurringTransaction", [])
    except Exception:
        # Recurring transactions may not be queryable via SQL in all QBO versions
        return "Recurring transactions query not available in this QuickBooks plan."

    if not recurrings:
        return "No recurring transactions found."

    shown = recurrings[:max_results] if max_results else recurrings
    cap = f" — showing the first {len(shown)}" if len(shown) < len(recurrings) else ""
    if len(recurrings) >= 1000:
        cap += " (1,000+ templates; list may be truncated)"
    lines = [f"## Recurring Transactions ({len(recurrings)} found{cap})\n"]
    for r in shown:
        rtype = r.get("RecurringInfo", {}).get("RecurType", "?")
        name = r.get("RecurringInfo", {}).get("Name", "?")
        schedule = r.get("RecurringInfo", {}).get("ScheduleInfo", {})
        interval = schedule.get("IntervalType", "?")
        next_date = schedule.get("NextDate", "?")
        lines.append(f"- **{name}** ({rtype})")
        lines.append(f"  Schedule: Every {interval} | Next: {next_date}")
        lines.append("")
    return "\n".join(lines)


# ===================================================================
# SECURITY & AUDIT LOGGING
# ===================================================================

import logging
import re

# Configure audit logger — writes to file for compliance trail
_audit_logger = logging.getLogger("qb_audit")
_audit_logger.setLevel(logging.INFO)
_audit_handler = logging.StreamHandler()
_audit_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
)
_audit_logger.addHandler(_audit_handler)

# Try to add file handler for persistent audit trail
try:
    _file_handler = logging.FileHandler(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit.log"),
        encoding="utf-8",
    )
    _file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
    )
    _audit_logger.addHandler(_file_handler)
except Exception:
    pass  # File logging optional — stderr still captures audit events


def _sanitize_input(value: str, field_name: str = "input") -> str:
    """Sanitize string inputs to prevent SQL injection in QB queries.
    QuickBooks uses its own query language, but we still validate inputs."""
    if not isinstance(value, str):
        return str(value)
    # Block common injection patterns
    dangerous_patterns = [
        r";\s*(DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|EXEC)",
        r"--\s*$",
        r"/\*.*\*/",
        r"'\s*(OR|AND)\s+'",
    ]
    for pattern in dangerous_patterns:
        if re.search(pattern, value, re.IGNORECASE):
            raise ValueError(
                f"Invalid characters in {field_name}: potential injection detected"
            )
    # Strip control characters
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    return value


def _q_escape(value) -> str:
    """Escape a user-provided value for interpolation inside single quotes in a
    QBO query. Bare apostrophes raise QueryParserError 4000 (user-reported via
    vendor "O'Hara's Marine"); stripping them (the old ad-hoc approach)
    silently broke exact-name matches instead. Sanitize, then backslash-escape
    quotes — QuickBooks' documented quoting rule."""
    return _sanitize_input(str(value or ""), "query value").replace("'", "\\'")


def _validate_date(date_str: str, field_name: str = "date") -> str:
    """Validate date format is YYYY-MM-DD."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise ValueError(f"Invalid {field_name} format: '{date_str}'. Use YYYY-MM-DD.")
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"Invalid {field_name}: '{date_str}' is not a real date.")
    return date_str


def _validate_amount(amount: float, field_name: str = "amount") -> float:
    """Validate monetary amounts are reasonable."""
    if amount < 0:
        raise ValueError(f"{field_name} cannot be negative: {amount}")
    if amount > 10_000_000:
        raise ValueError(f"{field_name} exceeds safety limit ($10M): {amount}")
    return round(amount, 2)


def _audit_log(action: str, details: str):
    """Log an auditable action for compliance."""
    _audit_logger.info(f"ACTION={action} | {details}")


# ===================================================================
# NEW TOOL 1: Reclassify Transaction
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_reclassify_transaction(
    entity_type: str,
    entity_id: str,
    new_account_name: str,
    memo: str = "",
    line_number: int = 0,
) -> str:
    """Reclassify a transaction to a different expense/income account. Simpler than manual update.
    entity_type: Purchase, Deposit, Bill, etc. entity_id: the transaction ID.
    new_account_name: name of the account to reclassify to.
    line_number (1-based, in the order lines appear on the transaction): recode
    ONE line instead of every line — e.g. fix a single miscoded line on a
    22-line contractor bill without touching the rest (mirrors
    qb_set_transaction_class). Default 0 = all account-based lines."""
    entity_type = _sanitize_input(entity_type, "entity_type")
    entity_id = _sanitize_input(entity_id, "entity_id")
    new_account_name = _sanitize_input(new_account_name, "new_account_name")

    _audit_log(
        "RECLASSIFY_START",
        f"type={entity_type} id={entity_id} new_acct={new_account_name}",
    )

    # Find the new account
    acct_result = await qb_query(
        f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(new_account_name)}%' MAXRESULTS 5"
    )
    accounts = acct_result.get("QueryResponse", {}).get("Account", [])
    if not accounts:
        return f"Account '{new_account_name}' not found. Use qb_list_accounts to see available accounts."
    if len(accounts) > 1:
        names = ", ".join(a["Name"] for a in accounts)
        return f"Multiple accounts match '{new_account_name}': {names}. Please be more specific."
    target_acct = accounts[0]

    return await _reclassify_core(
        entity_type, entity_id, target_acct, memo, line_number
    )


async def _reclassify_core(
    entity_type: str,
    entity_id: str,
    target_acct: dict,
    memo: str = "",
    line_number: int = 0,
) -> str:
    """Recode one transaction's account-based line(s) to an ALREADY-RESOLVED
    account. Shared by qb_reclassify_transaction (resolves per call) and
    qb_bulk_reclassify (resolves once for the whole batch)."""
    # Read the existing transaction
    txn = await qb_read(entity_type.lower(), entity_id)
    entity_data = txn.get(entity_type, {})
    if not entity_data:
        return f"{entity_type} #{entity_id} not found."

    all_lines = entity_data.get("Line", [])
    if line_number:
        if line_number < 1 or line_number > len(all_lines):
            return (
                f"{entity_type} #{entity_id} has {len(all_lines)} lines; "
                f"line_number {line_number} is out of range (use 1–{len(all_lines)})."
            )
        targets = [all_lines[line_number - 1]]
    else:
        targets = all_lines

    old_lines_info = []
    # Recode the targeted account-bearing line(s) — one, or all. Two line
    # shapes carry an account: AccountBasedExpenseLineDetail (Bill/Purchase/etc.)
    # and JournalEntryLineDetail (JournalEntry). For a JE line we swap ONLY the
    # AccountRef and leave PostingType/Amount/ClassRef/TaxCodeRef untouched, so
    # debits stay debits and the tax codes still reconcile.
    for line in targets:
        if line.get("DetailType") == "AccountBasedExpenseLineDetail":
            old_acct = (
                line.get("AccountBasedExpenseLineDetail", {})
                .get("AccountRef", {})
                .get("name", "?")
            )
            old_lines_info.append(f"{old_acct}: {fmt(line.get('Amount'))}")
            line["AccountBasedExpenseLineDetail"]["AccountRef"] = {
                "value": target_acct["Id"],
                "name": target_acct["Name"],
            }
        elif line.get("DetailType") == "JournalEntryLineDetail":
            jed = line["JournalEntryLineDetail"]
            old_acct = jed.get("AccountRef", {}).get("name", "?")
            posting = jed.get("PostingType", "")
            tag = f" {posting.lower()}" if posting else ""
            old_lines_info.append(f"{old_acct}{tag}: {fmt(line.get('Amount'))}")
            jed["AccountRef"] = {
                "value": target_acct["Id"],
                "name": target_acct["Name"],
            }

    if not old_lines_info:
        if line_number:
            return (
                f"{entity_type} #{entity_id} line {line_number} isn't an "
                "account-based line — nothing was changed. Use "
                "qb_transaction_detail to see the line types."
            )
        return (
            f"{entity_type} #{entity_id} has no account-based lines to "
            "reclassify — nothing was changed."
        )

    if memo:
        entity_data["PrivateNote"] = memo

    # Sparse update — include SyncToken. Strip JE server-managed tax fields so a
    # JournalEntry recode doesn't trip QBO's tax recalc on CA/global books.
    result = await qb_request(
        "POST",
        entity_type.lower(),
        json_body=_prepare_journalentry_write(entity_type, entity_data),
    )
    updated = result.get(entity_type, {})

    _audit_log(
        "RECLASSIFY_DONE",
        f"type={entity_type} id={entity_id} new_acct={target_acct['Name']} (ID:{target_acct['Id']})",
    )

    scope = f"line {line_number}" if line_number else f"{len(old_lines_info)} line(s)"
    return (
        f"✅ Reclassified {entity_type} #{entity_id} ({scope})\n"
        f"  From: {'; '.join(old_lines_info)}\n"
        f"  To: {target_acct['Name']}\n"
        f"  SyncToken: {updated.get('SyncToken', '?')}"
    )


@mcp.tool(annotations={"destructiveHint": True})
async def qb_bulk_reclassify(
    transaction_ids: str,
    new_account_name: str,
    entity_type: str = "Purchase",
    memo: str = "",
) -> str:
    """Reclassify MANY transactions to one account in a single call — built for
    bulk cleanups (a 130-transaction recode becomes one approval instead of 130).
    transaction_ids: comma-separated IDs (e.g. '101,205,318').
    new_account_name: the account every listed transaction moves to.
    entity_type: Purchase, Bill, Deposit, etc. (all IDs must share it).
    Each transaction is updated independently: failures are reported per ID and
    never stop the rest. Use qb_reclassify_transaction for per-line recodes."""
    ids = [
        i.strip()
        for i in _sanitize_input(transaction_ids, "transaction_ids").split(",")
        if i.strip()
    ]
    if not ids:
        return "Error: No transaction IDs provided."
    if len(ids) > 200:
        return (
            f"Error: {len(ids)} IDs is past the per-call limit of 200 — "
            "split the batch (keeps each run reviewable and retryable)."
        )
    entity_type = _sanitize_input(entity_type, "entity_type")
    new_account_name = _sanitize_input(new_account_name, "new_account_name")

    # Resolve the target account ONCE for the whole batch.
    acct_result = await qb_query(
        f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(new_account_name)}%' MAXRESULTS 5"
    )
    accounts = acct_result.get("QueryResponse", {}).get("Account", [])
    if not accounts:
        return f"Account '{new_account_name}' not found. Use qb_list_accounts to see available accounts."
    if len(accounts) > 1:
        names = ", ".join(a["Name"] for a in accounts)
        return f"Multiple accounts match '{new_account_name}': {names}. Please be more specific."
    target_acct = accounts[0]

    _audit_log(
        "BULK_RECLASSIFY_START",
        f"type={entity_type} count={len(ids)} new_acct={target_acct['Name']}",
    )

    ok, failed = [], []
    lines = [
        f"## Bulk Reclassify → {target_acct['Name']} ({len(ids)} {entity_type}s)\n"
    ]
    for tid in ids:
        try:
            result = await _reclassify_core(entity_type, tid, target_acct, memo)
            if result.startswith("\u2705"):
                ok.append(tid)
            else:
                failed.append(tid)
                lines.append(f"\u274c #{tid}: {result.splitlines()[0]}")
        except Exception as e:
            failed.append(tid)
            lines.append(f"\u274c #{tid}: {str(e)[:120]}")

    _audit_log(
        "BULK_RECLASSIFY_DONE",
        f"type={entity_type} ok={len(ok)} failed={len(failed)} new_acct={target_acct['Name']}",
    )
    lines.append(
        f"\n**\u2705 {len(ok)} reclassified to {target_acct['Name']}"
        + (
            f" | \u274c {len(failed)} failed (listed above — fix and re-run just those IDs)**"
            if failed
            else "**"
        )
    )
    if ok:
        lines.append(
            f"Done: {', '.join(ok[:50])}"
            + (f" \u2026+{len(ok)-50} more" if len(ok) > 50 else "")
        )
    return "\n".join(lines)


async def _resolve_class(class_name: str = "", class_id: str = ""):
    """Resolve a QBO class to a ClassRef ``{"value", "name"}`` by ID or NAME.

    Returns ``(class_ref, error)``. Both inputs empty → ``(None, None)`` meaning
    'no class' — leave the line unclassed (Not Specified). Name resolution prefers
    an exact Name/FullyQualifiedName match and errors on ambiguity, so a caller
    never has to pass an internal ID (Constitution: per-company IDs are resolved
    at call time, never hardcoded). Requires class tracking ON in QuickBooks."""
    class_id = str(class_id or "").strip()
    class_name = str(class_name or "").strip()

    if class_id:
        safe_id = _sanitize_input(class_id, "class_id").replace("'", "")
        res = await qb_query(f"SELECT * FROM Class WHERE Id = '{safe_id}'")
        hits = res.get("QueryResponse", {}).get("Class", [])
        if not hits:
            return None, (
                f"class_id '{class_id}' not found. Run qb_list_classes to see the "
                "available classes (and confirm class tracking is on)."
            )
        c = hits[0]
        return {
            "value": c["Id"],
            "name": c.get("FullyQualifiedName") or c["Name"],
        }, None

    if not class_name:
        return None, None

    safe_name = _sanitize_input(class_name, "class_name")
    res = await qb_query(
        f"SELECT * FROM Class WHERE Name LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 10"
    )
    classes = res.get("QueryResponse", {}).get("Class", [])
    # Prefer an exact match on Name or FullyQualifiedName so 'Outreach' doesn't
    # ambiguously match 'Outreach East' when it's exact.
    exact = [
        c
        for c in classes
        if c.get("Name") == class_name or c.get("FullyQualifiedName") == class_name
    ]
    if exact:
        classes = exact
    if not classes:
        return None, (
            f"Class '{class_name}' not found. Run qb_list_classes to see the "
            "available classes (and confirm class tracking is on in QuickBooks)."
        )
    if len(classes) > 1:
        names = ", ".join(c.get("FullyQualifiedName") or c["Name"] for c in classes)
        return None, (
            f"Multiple classes match '{class_name}': {names}. "
            "Re-run with the exact (fully-qualified) class name."
        )
    c = classes[0]
    return {"value": c["Id"], "name": c.get("FullyQualifiedName") or c["Name"]}, None


@mcp.tool(annotations={"destructiveHint": True})
async def qb_set_transaction_class(
    entity_type: str, entity_id: str, class_name: str, line_number: int = 0
) -> str:
    """Tag an existing transaction with a QuickBooks class by NAME (class
    tracking) — resolves the class name to its internal ID for you, so you never
    need the ID. By default sets the class on EVERY class-capable line; pass
    line_number (1-based, in the order lines appear on the transaction) to tag a
    SINGLE line instead — so you can give different lines different classes, or
    class one line and leave another as Not Specified (e.g. class-only
    reclassification journal entries). entity_type: Deposit, JournalEntry,
    Invoice, Purchase, Bill, SalesReceipt, etc. entity_id: the transaction ID.
    class_name: the class as shown by qb_list_classes (use the full name for a
    sub-class, e.g. 'Programs:Outreach'). Requires class tracking to be ON in
    QuickBooks (Account and Settings → Advanced → Categories)."""
    entity_type = _sanitize_input(entity_type, "entity_type")
    entity_id = _sanitize_input(entity_id, "entity_id")

    # Resolve the class BY NAME → internal ID (Constitution: per-company IDs are
    # resolved at call time, never required from the caller or hardcoded).
    class_ref, err = await _resolve_class(class_name=class_name)
    if err:
        return err

    # Read the current transaction (its Id + SyncToken + lines are needed to
    # write it back without clobbering anything).
    txn = await qb_read(entity_type.lower(), entity_id)
    entity_data = txn.get(entity_type, {})
    if not entity_data:
        return f"{entity_type} #{entity_id} not found."

    # The QBO line-detail objects that carry a ClassRef.
    class_line_details = (
        "DepositLineDetail",
        "JournalEntryLineDetail",
        "SalesItemLineDetail",
        "AccountBasedExpenseLineDetail",
        "ItemBasedExpenseLineDetail",
    )
    all_lines = entity_data.get("Line", [])

    # line_number targets ONE line (1-based); 0 = all class-capable lines.
    if line_number:
        if line_number < 1 or line_number > len(all_lines):
            return (
                f"{entity_type} #{entity_id} has {len(all_lines)} lines; "
                f"line_number {line_number} is out of range (use 1–{len(all_lines)})."
            )
        targets = [(line_number, all_lines[line_number - 1])]
    else:
        targets = list(enumerate(all_lines, 1))

    tagged = []
    for ln, line in targets:
        dt = line.get("DetailType")
        if dt in class_line_details and isinstance(line.get(dt), dict):
            line[dt]["ClassRef"] = class_ref
            tagged.append(ln)

    if not tagged:
        if line_number:
            return (
                f"{entity_type} #{entity_id} line {line_number} isn't class-capable "
                "(its line type doesn't carry a class). Pass a different line_number, "
                "or omit it to tag all class-capable lines."
            )
        return (
            f"{entity_type} #{entity_id} has no class-capable lines to tag "
            "(its line types don't carry a class). Tell me the transaction type "
            "and what you're trying to classify and I'll confirm the right path."
        )

    result = await qb_request("POST", entity_type.lower(), json_body=entity_data)
    updated = result.get(entity_type, {})

    scope = f"line {tagged[0]}" if line_number else f"{len(tagged)} lines"
    _audit_log(
        "SET_CLASS",
        f"type={entity_type} id={entity_id} class={class_ref['name']} "
        f"(ID:{class_ref['value']}) lines={tagged}",
    )
    return (
        f"✅ Set class on {entity_type} #{entity_id} ({scope})\n"
        f"  Class: {class_ref['name']}\n"
        f"  Lines tagged: {', '.join(str(n) for n in tagged)}\n"
        f"  SyncToken: {updated.get('SyncToken', '?')}"
    )


# The QBO entity types whose lines can carry a ClassRef, and are queryable by
# date — the scope qb_bulk_set_class sweeps. (Payments/Transfers can't carry
# class in QuickBooks.)
_BULK_CLASS_TYPES = (
    "Purchase",
    "Bill",
    "VendorCredit",
    "Invoice",
    "CreditMemo",
    "SalesReceipt",
    "RefundReceipt",
    "JournalEntry",
    "Deposit",
)

_CLASS_LINE_DETAILS = (
    "DepositLineDetail",
    "JournalEntryLineDetail",
    "SalesItemLineDetail",
    "AccountBasedExpenseLineDetail",
    "ItemBasedExpenseLineDetail",
)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_bulk_set_class(
    from_class: str,
    to_class: str,
    start_date: str = "",
    end_date: str = "",
    account_name: str = "",
    confirm: bool = False,
    max_transactions: int = 25,
) -> str:
    """Bulk class reclassification: move every line currently in from_class to
    to_class across a date range — the repetitive step of class cleanup, done in
    one sweep. from_class: a class name, or 'Not Specified' / 'unclassed' to
    target lines with NO class (the usual cleanup). to_class: the destination
    class (by name). Optional account_name limits the sweep to lines hitting
    that account. Dates YYYY-MM-DD (default: current year-to-date).

    SAFE BY DEFAULT: with confirm=False (the default) this only PREVIEWS — it
    lists exactly which transactions/lines would change and writes nothing.
    Re-run with confirm=True to apply. Applies to at most max_transactions
    (default 25) per call and reports per-transaction success/failure plus how
    many remain, so a partial run is never silent. Only lines whose class
    matches from_class are touched; other lines keep their class."""
    start_date, end_date = _ytd_range(start_date, end_date)
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    want_unclassed = from_class.strip().lower() in ("not specified", "unclassed", "")
    from_ref = None
    if not want_unclassed:
        from_ref, err = await _resolve_class(class_name=from_class)
        if err:
            return f"from_class: {err}"
    to_ref, err = await _resolve_class(class_name=to_class)
    if err:
        return f"to_class: {err}"
    if from_ref and from_ref["value"] == to_ref["value"]:
        return "from_class and to_class are the same class — nothing to do."

    acct_id = ""
    if account_name:
        acct, err = await _resolve_account(account_name)
        if err:
            return err
        acct_id = acct["Id"]

    def _line_matches(line: dict) -> bool:
        dt = line.get("DetailType")
        if dt not in _CLASS_LINE_DETAILS or not isinstance(line.get(dt), dict):
            return False
        detail = line[dt]
        if acct_id and (detail.get("AccountRef") or {}).get("value") != acct_id:
            return False
        current = (detail.get("ClassRef") or {}).get("value", "")
        return (not current) if want_unclassed else (current == from_ref["value"])

    # Sweep: find every transaction with at least one matching line.
    matches = []  # (entity_type, txn, [line indices 1-based])
    for etype in _BULK_CLASS_TYPES:
        query = (
            f"SELECT * FROM {etype} "
            f"WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
        )
        try:
            rows = (await qb_query_all(query)).get("QueryResponse", {}).get(etype, [])
        except Exception:
            continue
        for txn in rows:
            hit = [
                i
                for i, line in enumerate(txn.get("Line", []) or [], 1)
                if _line_matches(line)
            ]
            if hit:
                matches.append((etype, txn, hit))

    from_label = "Not Specified (no class)" if want_unclassed else from_ref["name"]
    scope_note = f" · account: {account_name}" if account_name else ""
    header = (
        f"## Bulk class move: {from_label} → {to_ref['name']}\n"
        f"**Period:** {start_date} to {end_date}{scope_note}\n"
    )

    if not matches:
        return header + "\nNo matching lines found — nothing to change."

    if not confirm:
        lines = [
            header,
            f"**PREVIEW — nothing changed.** {len(matches)} transaction(s) would be updated:\n",
        ]
        lines.append("| Date | Type | ID | # | Name | Lines to retag | Amount |")
        lines.append("|------|------|----|---|------|----------------|--------|")
        for etype, txn, hit in matches[:100]:
            lines.append(
                f"| {txn.get('TxnDate','?')} | {etype} | {txn.get('Id','?')} | "
                f"{txn.get('DocNumber','') or '—'} | {_txn_vendor_name(txn) or '—'} | "
                f"{', '.join(map(str, hit))} | {fmt(float(txn.get('TotalAmt', 0) or 0))} |"
            )
        if len(matches) > 100:
            lines.append(f"\n…and {len(matches) - 100} more.")
        lines.append(
            f"\nRe-run with confirm=True to apply (up to {max_transactions} "
            "transactions per call)."
        )
        return "\n".join(lines)

    # Apply — capped per call, per-item results, never a silent partial state.
    max_transactions = max(1, min(int(max_transactions or 25), 100))
    to_apply = matches[:max_transactions]
    remaining = len(matches) - len(to_apply)
    results, errors = [], []
    for etype, txn, hit in to_apply:
        try:
            for i in hit:
                line = txn["Line"][i - 1]
                line[line["DetailType"]]["ClassRef"] = {
                    "value": to_ref["value"],
                    "name": to_ref["name"],
                }
            await qb_request("POST", etype.lower(), json_body=txn)
            results.append(
                f"  ✅ {etype} #{txn.get('Id')} ({txn.get('TxnDate')}) — "
                f"lines {', '.join(map(str, hit))}"
            )
        except Exception as e:
            errors.append(f"  ❌ {etype} #{txn.get('Id')}: {e}")

    _audit_log(
        "BULK_SET_CLASS",
        f"from={from_label} to={to_ref['name']} (ID:{to_ref['value']}) "
        f"period={start_date}..{end_date} applied={len(results)} "
        f"failed={len(errors)} remaining={remaining}",
    )

    out = [
        header,
        f"**Applied: {len(results)} | Failed: {len(errors)} | Remaining: {remaining}**\n",
    ]
    out.extend(results)
    if errors:
        out.append("\n**Failures (books unchanged for these):**")
        out.extend(errors)
    if remaining:
        out.append(
            f"\n{remaining} matching transaction(s) not yet updated (per-call cap "
            f"{max_transactions}) — run the same call again to continue."
        )
    return "\n".join(out)


# ===================================================================
# NEW TOOL 2: Batch Create Journal Entries
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_batch_create_journal_entries(entries_json: str) -> str:
    """Create multiple journal entries in one call. entries_json is a JSON array:
    [{"date": "YYYY-MM-DD", "memo": "...", "lines": [{"account_name": "...", "amount": 100.00, "type": "Debit"}, ...]}].
    Each entry must have balanced debits and credits. Each line may optionally
    carry "class_name" (resolved by name) or "class_id"; omit both to leave the
    line unclassed (Not Specified) — so different lines can take different classes
    (e.g. class-only reclassification entries). Returns summary of created JEs."""
    entries = (
        json.loads(entries_json) if isinstance(entries_json, str) else entries_json
    )

    if not isinstance(entries, list) or len(entries) == 0:
        return "Error: entries_json must be a non-empty JSON array of journal entries."
    if len(entries) > 25:
        return "Error: Maximum 25 journal entries per batch. Split into multiple calls."

    _audit_log("BATCH_JE_START", f"count={len(entries)}")

    results = []
    errors = []

    for i, entry in enumerate(entries):
        try:
            date = _validate_date(entry.get("date", ""), f"entry[{i}].date")
            memo = entry.get("memo", "")
            lines = entry.get("lines", [])

            if not lines or len(lines) < 2:
                errors.append(
                    f"Entry {i+1}: Must have at least 2 lines (debit + credit)"
                )
                continue

            je_lines = []
            total_debit = 0.0
            total_credit = 0.0

            for line in lines:
                acct_name = _sanitize_input(
                    line.get("account_name", ""), "account_name"
                )
                amount = _validate_amount(float(line.get("amount", 0)), "amount")
                posting_type = line.get("type", "Debit")

                if posting_type not in ("Debit", "Credit"):
                    errors.append(
                        f"Entry {i+1}: Invalid posting type '{posting_type}'. Use 'Debit' or 'Credit'."
                    )
                    break

                acct_result = await qb_query(
                    f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(acct_name)}%' MAXRESULTS 1"
                )
                acct_list = acct_result.get("QueryResponse", {}).get("Account", [])
                if not acct_list:
                    errors.append(f"Entry {i+1}: Account '{acct_name}' not found.")
                    break
                acct = acct_list[0]

                if posting_type == "Debit":
                    total_debit += amount
                else:
                    total_credit += amount

                line_detail = {
                    "PostingType": posting_type,
                    "AccountRef": {"value": acct["Id"], "name": acct["Name"]},
                }
                # Optional per-line class; omitting leaves the line unclassed.
                class_ref, cerr = await _resolve_class(
                    line.get("class_name", ""), line.get("class_id", "")
                )
                if cerr:
                    errors.append(f"Entry {i+1}: {cerr}")
                    break
                if class_ref:
                    line_detail["ClassRef"] = class_ref

                je_lines.append(
                    {
                        "DetailType": "JournalEntryLineDetail",
                        "Amount": amount,
                        "Description": line.get("description", ""),
                        "JournalEntryLineDetail": line_detail,
                    }
                )

            if len(je_lines) != len(lines):
                continue  # An error was recorded above

            if abs(total_debit - total_credit) > 0.01:
                errors.append(
                    f"Entry {i+1}: Does not balance. Debits={fmt(total_debit)}, Credits={fmt(total_credit)}"
                )
                continue

            je_body = {"TxnDate": date, "Line": je_lines}
            if memo:
                je_body["PrivateNote"] = memo

            result = await qb_request("POST", "journalentry", json_body=je_body)
            je = result.get("JournalEntry", {})
            results.append(
                f"  ✅ JE #{je.get('Id')} | {date} | {fmt(je.get('TotalAmt'))} | {memo[:50]}"
            )

            _audit_log(
                "BATCH_JE_CREATED",
                f"id={je.get('Id')} date={date} amount={fmt(je.get('TotalAmt'))}",
            )

        except Exception as e:
            errors.append(f"Entry {i+1}: {str(e)}")

    output = ["## Batch Journal Entry Results\n"]
    if results:
        output.append(f"**Created: {len(results)} journal entries**")
        output.extend(results)
    if errors:
        output.append(f"\n**Errors: {len(errors)}**")
        output.extend(f"  ❌ {e}" for e in errors)

    _audit_log("BATCH_JE_DONE", f"created={len(results)} errors={len(errors)}")
    return "\n".join(output)


# ===================================================================
# NEW TOOL 3: Home Office Calculator (Form 8829)
# ===================================================================


@mcp.tool(annotations={"destructiveHint": False})
@require_region("US", "CRA business-use-of-home rules differ; see qb_t2125_summary.")
async def qb_home_office_calculator(
    home_sqft: float,
    office_sqft: float,
    home_value: float,
    land_value: float = 0,
    annual_mortgage_interest: float = 0,
    annual_property_tax: float = 0,
    annual_insurance: float = 0,
    annual_utilities: float = 0,
    annual_repairs: float = 0,
    depreciation_years: float = 39,
    tax_year: str = "2025",
    save_to_profile: bool = False,
) -> str:
    """Calculate home office deduction using the regular method (Form 8829).
    Returns deduction breakdown by category with IRS line mappings.
    home_sqft: total home square footage. office_sqft: dedicated office square footage.
    home_value: fair market value or purchase price. land_value: land portion (not depreciable).
    All annual amounts are the full household totals — business % is calculated automatically.
    save_to_profile=True writes the business-use % into this company's allocation
    profile so qb_schedule_c applies it to Line 30 (Form 8829) automatically."""
    home_sqft = _validate_amount(home_sqft, "home_sqft")
    office_sqft = _validate_amount(office_sqft, "office_sqft")
    if office_sqft > home_sqft:
        return "Error: Office square footage cannot exceed home square footage."

    biz_pct = round(office_sqft / home_sqft, 4)
    biz_pct_display = f"{biz_pct * 100:.2f}%"

    building_value = home_value - land_value
    annual_depreciation = building_value / depreciation_years

    deductions = {
        "Mortgage interest": annual_mortgage_interest * biz_pct,
        "Property taxes": annual_property_tax * biz_pct,
        "Homeowner insurance": annual_insurance * biz_pct,
        "Utilities": annual_utilities * biz_pct,
        "Repairs & maintenance": annual_repairs * biz_pct,
        "Depreciation": annual_depreciation * biz_pct,
    }

    total = sum(deductions.values())

    lines = [
        f"## Home Office Deduction — {tax_year} (Form 8829)\n",
        f"**Business Use Percentage:** {office_sqft:.0f} sq ft / {home_sqft:.0f} sq ft = **{biz_pct_display}**\n",
        "### Deduction Breakdown",
    ]
    for category, amount in deductions.items():
        if amount > 0:
            lines.append(f"  {category}: **{fmt(amount)}**")

    simplified = round(
        _HOME_OFFICE_SIMPLIFIED["rate_per_sqft"]
        * min(office_sqft, _HOME_OFFICE_SIMPLIFIED["max_sqft"]),
        2,
    )
    lines.extend(
        [
            f"\n### **TOTAL HOME OFFICE DEDUCTION (actual / Form 8829): {fmt(total)}**",
            "\n### Calculation Details",
            f"  Building value: {fmt(building_value)} (home {fmt(home_value)} - land {fmt(land_value)})",
            f"  Annual depreciation: {fmt(annual_depreciation)} ({fmt(building_value)} / {depreciation_years:.0f} years)",
            f"  Business %: {biz_pct_display}",
            "\n### Schedule C Mapping",
            "  Line 18 (Office expense): $0 — using Form 8829 instead",
            f"  Line 30 (Business use of home): **{fmt(total)}** — attach Form 8829",
            "\n### Simplified vs. actual",
            f"  - **Simplified:** {min(office_sqft, _HOME_OFFICE_SIMPLIFIED['max_sqft']):.0f} sq ft × $5 "
            f"(max {_HOME_OFFICE_SIMPLIFIED['max_sqft']}) = **{fmt(simplified)}** — no depreciation, no "
            "recapture, and any excess over your net profit is LOST (Pub 587, no carryover)",
            f"  - **Actual (above):** **{fmt(total)}** — excess over net profit CARRIES FORWARD; in a "
            "loss year that makes the actual method worth more even when it's the smaller number",
            f"  - *{'Actual' if total > simplified else 'Simplified'} is larger on these full-year "
            f"inputs ({fmt(max(total, simplified))} vs {fmt(min(total, simplified))}), before the "
            "gross-income limit.*",
            "  - *Actual permits depreciation (more deduction now) but creates §1250 recapture — taxed "
            "up to 25% on depreciation taken whether or not claimed — when you sell. Simplified avoids "
            "it. A judgment call for the taxpayer/CPA; confirm which method the filed return used.*",
        ]
    )

    if save_to_profile:
        from datetime import datetime, timezone

        profile = await _get_allocation_profile(int(tax_year))
        profile = dict(profile or {})
        profile["home_office"] = {
            "method": "actual",
            "office_sqft": office_sqft,
            "home_sqft": home_sqft,
            "percentage": biz_pct,
            "basis_note": f"Form 8829: {office_sqft:.0f}/{home_sqft:.0f} sqft",
        }
        profile["provenance"] = {
            "set_by": getattr(get_ctx(), "user_id", "")
            or get_ctx().license_key
            or "self-hosted",
            "set_at": datetime.now(timezone.utc).isoformat(),
            "source": (profile.get("provenance") or {}).get(
                "source", "qb_home_office_calculator"
            ),
        }
        ok = await _save_allocation_profile(int(tax_year), profile)
        if ok:
            lines.append(
                f"\n✅ Saved the {biz_pct_display} home-office % to your allocation "
                "profile — qb_schedule_c will apply it on Line 30 automatically."
            )
        else:
            lines.append("\n⚠️ Could not save to the allocation profile.")

    _audit_log(
        "HOME_OFFICE_CALC",
        f"year={tax_year} biz_pct={biz_pct_display} total={fmt(total)}",
    )
    return "\n".join(lines) + tax_data_footer()


# ===================================================================
# NEW TOOL 4: Vehicle Depreciation Calculator
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Use qb_cca_schedule (Class 10/10.1).")
async def qb_vehicle_depreciation_calculator(
    purchase_price: float,
    purchase_date: str,
    business_use_pct: float,
    vehicle_weight_lbs: float = 6001,
    is_new: bool = True,
    tax_year: str = "2025",
) -> str:
    """Calculate vehicle depreciation deduction using Section 179, bonus depreciation, and MACRS.
    purchase_price: total vehicle cost. purchase_date: YYYY-MM-DD.
    business_use_pct: decimal (0.50 = 50%). vehicle_weight_lbs: GVWR for SUV classification.
    is_new: whether vehicle is new (affects bonus depreciation eligibility).
    Returns first-year and multi-year depreciation schedule."""
    purchase_price = _validate_amount(purchase_price, "purchase_price")
    _validate_date(purchase_date, "purchase_date")

    if business_use_pct <= 0 or business_use_pct > 1:
        return "Error: business_use_pct must be between 0.01 and 1.00 (e.g., 0.50 for 50%)."

    biz_basis = purchase_price * business_use_pct
    is_heavy_suv = vehicle_weight_lbs > 6000
    year = int(tax_year)

    lines = [
        f"## Vehicle Depreciation — {tax_year}\n",
        f"**Purchase Price:** {fmt(purchase_price)}",
        f"**Purchase Date:** {purchase_date}",
        f"**Business Use:** {business_use_pct*100:.0f}%",
        f"**Business Basis:** {fmt(biz_basis)}",
        f"**GVWR:** {vehicle_weight_lbs:,.0f} lbs ({'Heavy SUV > 6,000 lbs' if is_heavy_suv else 'Standard vehicle'})",
        f"**New/Used:** {'New' if is_new else 'Used'}",
    ]

    # §280F listed-property gate: vehicles used <= 50% for business get no
    # §179 and no bonus — straight-line ADS only.
    if business_use_pct <= 0.5:
        sl_yr1 = biz_basis / 5 / 2  # ADS 5-yr straight line, half-year convention
        lines.extend(
            [
                "\n### ⚠️ Business use is not more than 50%",
                "  Listed-property rules (§280F(b)) disallow Section 179 AND bonus",
                "  depreciation at ≤50% business use. Straight-line (ADS, 5-year,",
                "  half-year convention) applies:",
                f"  Year 1: **{fmt(sl_yr1)}**  |  Years 2–5: {fmt(biz_basis / 5)}/yr  |  Year 6: {fmt(sl_yr1)}",
                "\n*If business use later exceeds 50%, regular MACRS becomes available "
                "prospectively; if it drops to ≤50% after claiming §179/bonus, recapture applies.*",
                "\n*⚠️ CPA should verify. Mileage log required to support business use percentage.*",
            ]
        )
        _audit_log(
            "VEHICLE_DEPR_CALC",
            f"year={tax_year} price={fmt(purchase_price)} biz_pct={business_use_pct} sl_only",
        )
        return "\n".join(lines)

    # OBBBA (2025): 100% bonus is PERMANENT for property acquired AND placed
    # in service after Jan 19, 2025 (new or used, so long as new-to-you).
    # Property acquired on/before 1/19/2025 keeps the TCJA phase-down by
    # placed-in-service year (terminal 0% for 2027+ is statute, not fallback).
    vintage_notes = []
    if purchase_date > "2025-01-19":
        bonus_rate = 1.00
        bonus_note = "100% — permanent under OBBBA (acquired after Jan 19, 2025)"
    else:
        bonus_rate = tax_value("TCJA_PHASE_DOWN", year)
        bonus_note = (
            f"{bonus_rate*100:.0f}% — TCJA phase-down (acquired on/before "
            f"Jan 19, 2025; rate set by placed-in-service year)"
        )

    if is_heavy_suv:
        # Heavy SUV (GVWR 6,001–14,000 lbs): §179 up to the SUV cap, then
        # bonus, then MACRS.
        try:
            sec179_limit, _note = tax_value_or_latest("SUV_179_CAP", year)
        except TaxDataError as e:
            return str(e)
        if _note:
            vintage_notes.append(_note)
        sec179 = min(biz_basis, sec179_limit)
        remaining_after_179 = biz_basis - sec179

        bonus = remaining_after_179 * bonus_rate
        remaining_after_bonus = remaining_after_179 - bonus

        # MACRS 5-year, first year rate = 20%
        macrs_yr1 = remaining_after_bonus * 0.20
        total_yr1 = sec179 + bonus + macrs_yr1

        lines.extend(
            [
                "\n### First-Year Deduction Breakdown",
                f"  Section 179: **{fmt(sec179)}** (heavy SUV cap: {fmt(sec179_limit)})",
                f"  Bonus depreciation: **{fmt(bonus)}** ({bonus_note})",
                f"  MACRS Year 1 (20%): **{fmt(macrs_yr1)}**",
                f"  **TOTAL FIRST-YEAR DEDUCTION: {fmt(total_yr1)}**",
                "\n  §179 also requires an active trade or business with sufficient",
                "  taxable income (the deduction can't create a business loss;",
                "  bonus depreciation can).",
                "\n### Remaining MACRS Schedule (5-year property)",
            ]
        )

        macrs_rates = _MACRS_5YR
        remaining_macrs = remaining_after_bonus
        for yr, rate in enumerate(macrs_rates):
            yr_deduction = remaining_macrs * rate
            year_num = year + yr
            marker = " ← (included above)" if yr == 0 else ""
            lines.append(
                f"  Year {yr+1} ({year_num}): {fmt(yr_deduction)} ({rate*100:.1f}%){marker}"
            )

    else:
        # Standard vehicle: §280F luxury-auto caps apply (Rev. Proc. values;
        # first-year cap shown is the with-bonus number).
        try:
            limits, _note = tax_value_or_latest("280F_LIMITS", year)
        except TaxDataError as e:
            return str(e)
        if _note:
            vintage_notes.append(_note)
        yr1_cap = limits[1] if bonus_rate > 0 else limits["no_bonus_1"]
        yr1_deduction = min(biz_basis, yr1_cap)

        lines.extend(
            [
                "\n### Standard Vehicle (≤ 6,000 lbs GVWR) — §280F caps",
                f"  Bonus depreciation: {bonus_note}",
                f"  Year 1: **{fmt(yr1_deduction)}** (cap: {fmt(yr1_cap)}"
                f"{' with bonus' if bonus_rate > 0 else ' without bonus'})",
                f"  Year 2 cap: {fmt(limits[2])}",
                f"  Year 3 cap: {fmt(limits[3])}",
                f"  Year 4+: {fmt(limits[4])}/year until fully depreciated",
            ]
        )

    for note in vintage_notes:
        lines.append(f"\n⚠️ {note}")

    lines.extend(
        [
            "\n### Schedule C Mapping",
            "  Line 13 (Depreciation / Form 4562): report vehicle depreciation",
            "\n*To put this on the books, use qb_record_depreciation — it credits an "
            "Accumulated Depreciation contra account, never the asset itself.*",
            "\n*⚠️ CPA should verify: bonus eligibility (acquisition vs. placed-in-service "
            "dates), Section 179 limits, and business use substantiation.*",
            "*Mileage log required to support business use percentage.*",
        ]
    )

    _audit_log(
        "VEHICLE_DEPR_CALC",
        f"year={tax_year} price={fmt(purchase_price)} biz_pct={business_use_pct}",
    )
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region(
    "US",
    "CRA treats most startup costs as ordinary expenses once the business has commenced; see qb_t2125_summary.",
)
async def qb_startup_cost_analysis(
    total_startup_costs: float, commencement_date: str, tax_year: str = ""
) -> str:
    """Compute the §195 startup-cost deduction and amortization schedule.
    Up to $5,000 is deductible in the year the business commences, phased
    out dollar-for-dollar once total startup costs exceed $50,000; the
    remainder amortizes straight-line over 180 months starting the month
    the active trade or business begins. commencement_date: YYYY-MM-DD the
    business actually commenced (not when costs were paid)."""
    total_startup_costs = _validate_amount(total_startup_costs, "total_startup_costs")
    commencement_date = _validate_date(commencement_date, "commencement_date")

    c_year = int(commencement_date[:4])
    c_month = int(commencement_date[5:7])
    year = int(tax_year) if tax_year else c_year
    if year < c_year:
        return (
            f"tax_year {year} is before the commencement date "
            f"{commencement_date} — no §195 deduction until the business "
            f"actually commences."
        )

    immediate = max(
        0.0, min(5_000.0, 5_000.0 - max(0.0, total_startup_costs - 50_000.0))
    )
    immediate = min(immediate, total_startup_costs)
    amortizable = total_startup_costs - immediate
    monthly = amortizable / 180 if amortizable > 0 else 0.0

    # Months of amortization falling in the requested tax year
    if year == c_year:
        months_this_year = 13 - c_month
    else:
        months_used_before = (13 - c_month) + (year - c_year - 1) * 12
        months_this_year = max(0, min(12, 180 - months_used_before))
    amort_this_year = monthly * months_this_year

    lines = [
        f"## §195 Startup Cost Analysis — {year}\n",
        f"**Total startup costs:** {fmt(total_startup_costs)}",
        f"**Business commenced:** {commencement_date}",
        f"\n### Year-{1 + (year - c_year)} treatment",
    ]
    if year == c_year:
        lines.append(
            f"  Immediate deduction: **{fmt(immediate)}**"
            + (
                " (reduced — costs exceed $50,000)"
                if total_startup_costs > 50_000
                else ""
            )
        )
        if total_startup_costs >= 55_000:
            lines.append(
                "  ⚠️ Costs ≥ $55,000: the immediate deduction is fully "
                "phased out; everything amortizes over 180 months."
            )
    lines.append(
        f"  Amortization ({months_this_year} month(s) × {fmt(monthly)}): "
        f"**{fmt(amort_this_year)}**"
    )
    total_ded = amort_this_year + (immediate if year == c_year else 0)
    lines.append(f"  **Total {year} deduction: {fmt(total_ded)}**")
    lines.extend(
        [
            "\n### Ongoing",
            f"  Amortizable balance: {fmt(amortizable)} over 180 months "
            f"({fmt(monthly * 12)}/full year) beginning {c_year}-{c_month:02d}.",
            "\n*Schedule C: immediate portion on line 27a (other expenses); "
            "amortization via Form 4562 Part VI. Costs paid before commencement "
            "are capitalized until the business starts — the commencement date, "
            "not the payment date, starts the clock.*",
            "\n*⚠️ Organizational costs (entity formation) have a separate, "
            "parallel $5,000/§248 allowance. CPA should verify.*",
        ]
    )
    _audit_log("STARTUP_COST_ANALYSIS", f"total={fmt(total_startup_costs)} year={year}")
    return "\n".join(lines) + tax_data_footer(year)


# ===================================================================
# NEW TOOL 5: List Journal Entries by Memo
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_journal_entries_by_memo(
    search_text: str, max_results: int = 50
) -> str:
    """Search journal entries by memo/private note text. Useful for finding specific
    JEs by description (e.g., 'home office', 'depreciation', 'reclassify').
    search_text: text to search for in memo field (case-insensitive partial match)."""
    search_text = _sanitize_input(search_text, "search_text")

    # QB query doesn't support LIKE on PrivateNote, so we fetch all and filter
    result = await qb_query_all("SELECT * FROM JournalEntry MAXRESULTS 500")
    all_jes = result.get("QueryResponse", {}).get("JournalEntry", [])

    if not all_jes:
        return "No journal entries found."

    matches = []
    for je in all_jes:
        memo = je.get("PrivateNote", "")
        if search_text.lower() in memo.lower():
            matches.append(je)

    if not matches:
        return f"No journal entries found matching '{search_text}'."

    matches = matches[:max_results]

    lines = [f"## Journal Entries matching '{search_text}' ({len(matches)} found)\n"]
    for je in matches:
        je_id = je.get("Id", "?")
        date = je.get("TxnDate", "?")
        memo = je.get("PrivateNote", "")
        total = je.get("TotalAmt", 0)

        lines.append(f"**{date}** | ID: {je_id} | {fmt(float(total))}")
        if memo:
            lines.append(f"  Memo: {memo[:100]}{'...' if len(memo) > 100 else ''}")

        for line in je.get("Line", []):
            detail = line.get("JournalEntryLineDetail", {})
            acct = detail.get("AccountRef", {}).get("name", "?")
            posting = detail.get("PostingType", "?")
            amt = line.get("Amount", 0)
            lines.append(f"  - {posting} {acct}: {fmt(float(amt))}")
        lines.append("")

    return "\n".join(lines)


# ===================================================================
# NEW TOOL 6: Account Transactions
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_account_transactions(
    account_name: str, start_date: str = "", end_date: str = "", max_results: int = 100
) -> str:
    """Get all transactions for a specific account within a date range.
    Shows every debit and credit hitting the account with vendor names, class
    (per line), memos, transaction types, and IDs. Useful for account
    reconciliation and verifying balances/classes.
    account_name: exact or partial account name. Dates YYYY-MM-DD (default: current year-to-date).
    """
    start_date, end_date = _ytd_range(start_date, end_date)
    account_name = _sanitize_input(account_name, "account_name")
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    # Shared resolver: exact Name → exact FullyQualifiedName → unambiguous leaf.
    # Resolves 'Utilities' / 'Repairs & maintenance' cleanly where a bare LIKE
    # returned raw ambiguity, and gives a consistent, helpful error otherwise.
    acct, err = await _resolve_account(account_name)
    if err:
        return err
    acct_id = acct["Id"]
    acct_type = acct.get("AccountType", "")
    is_active = acct.get("Active", True)

    lines = [
        f"## Account Transactions: {acct['Name']} (ID: {acct_id})",
        f"**Period:** {start_date} to {end_date}",
        f"**Type:** {acct_type} / {acct.get('AccountSubType', '')}",
        f"**Active:** {'Yes' if is_active else '⚠️ DELETED/INACTIVE'}",
        f"**Current Balance:** {fmt(float(acct.get('CurrentBalance', 0)))}",
        "",
    ]

    # Query multiple transaction types that could hit this account. These are
    # fetched IN FULL (qb_query_all paginates) and filtered to the account in
    # Python — the account lives on line items, so a bare MAXRESULTS cap would
    # truncate BEFORE filtering and report a confidently wrong count. max_results
    # caps only the displayed rows below.
    txn_types = {
        "Purchase": f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
        "Deposit": f"SELECT * FROM Deposit WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
        "JournalEntry": f"SELECT * FROM JournalEntry WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
        "Transfer": f"SELECT * FROM Transfer WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
        "Bill": f"SELECT * FROM Bill WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
        "BillPayment": f"SELECT * FROM BillPayment WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'",
    }

    all_txns = []

    for txn_type, query in txn_types.items():
        try:
            result = (
                (await qb_query_all(query)).get("QueryResponse", {}).get(txn_type, [])
            )
        except Exception:
            continue

        for txn in result:
            # Collect EVERY line of this transaction that touches our account.
            # QBO tracks amount + class per line, and a single transaction can
            # hit one account on multiple lines (e.g. a JE with two debits to the
            # same account, or a Bill with the account split across two lines).
            # We must emit one row per matching line or the account total won't
            # tie to the P&L. `matched` = list of (amount, class) per line.
            matched = []
            header_match = False  # account appears as a header ref, not a line

            if txn_type == "Purchase":
                for line in txn.get("Line", []):
                    detail = line.get("AccountBasedExpenseLineDetail", {})
                    if detail.get("AccountRef", {}).get("value") == acct_id:
                        matched.append(
                            (float(line.get("Amount", 0)), _line_class_name(line) or "")
                        )
                # Account is the payment account (bank / credit card)
                if txn.get("AccountRef", {}).get("value") == acct_id:
                    header_match = True

            elif txn_type == "Deposit":
                for line in txn.get("Line", []):
                    detail = line.get("DepositLineDetail", {})
                    if detail.get("AccountRef", {}).get("value") == acct_id:
                        matched.append(
                            (float(line.get("Amount", 0)), _line_class_name(line) or "")
                        )
                if txn.get("DepositToAccountRef", {}).get("value") == acct_id:
                    header_match = True

            elif txn_type == "JournalEntry":
                for line in txn.get("Line", []):
                    detail = line.get("JournalEntryLineDetail", {})
                    if detail.get("AccountRef", {}).get("value") == acct_id:
                        matched.append(
                            (float(line.get("Amount", 0)), _line_class_name(line) or "")
                        )

            elif txn_type == "Transfer":
                if (
                    txn.get("FromAccountRef", {}).get("value") == acct_id
                    or txn.get("ToAccountRef", {}).get("value") == acct_id
                ):
                    header_match = True

            elif txn_type in ("Bill", "BillPayment"):
                for line in txn.get("Line", []):
                    detail = line.get("AccountBasedExpenseLineDetail", {})
                    if detail.get("AccountRef", {}).get("value") == acct_id:
                        matched.append(
                            (float(line.get("Amount", 0)), _line_class_name(line) or "")
                        )
                if txn.get("APAccountRef", {}).get("value") == acct_id:
                    header_match = True

            # A header-only hit (payment/AP/transfer account with no matching
            # line) emits a single row at the transaction total — unchanged
            # behavior for those balance-sheet accounts.
            if header_match and not matched:
                matched.append((float(txn.get("TotalAmt", 0)), ""))

            if not matched:
                continue

            vendor = _txn_vendor_name(txn)
            if not vendor and txn_type == "Transfer":
                from_name = txn.get("FromAccountRef", {}).get("name", "?")
                to_name = txn.get("ToAccountRef", {}).get("name", "?")
                vendor = f"{from_name} → {to_name}"
            memo = (txn.get("PrivateNote", "") or txn.get("Memo", "") or "")[:80]

            for amt, line_class in matched:
                all_txns.append(
                    {
                        "type": txn_type,
                        "id": txn.get("Id", "?"),
                        "date": txn.get("TxnDate", "?"),
                        "amount": amt,
                        "vendor": vendor or "(no vendor)",
                        "class": line_class,
                        "memo": memo,
                        "payment_acct": txn.get("AccountRef", {}).get("name", ""),
                    }
                )

    # Sort by date
    all_txns.sort(key=lambda t: t["date"])

    if not all_txns:
        # Fallback to General Ledger report for accounts that don't match direct queries
        params = {"start_date": start_date, "end_date": end_date, "account": acct_id}
        result = await qb_request("GET", "reports/GeneralLedger", params=params)
        rows = result.get("Rows", {}).get("Row", [])
        _parse_report_rows(rows, lines)
        if len(lines) <= 6:
            lines.append("No transactions found for this account in the date range.")
        return "\n".join(lines)

    # Build detailed output. The count + total reflect ALL matching transactions
    # (fully paginated); max_results caps only how many rows we print.
    total_amount = sum(t["amount"] for t in all_txns)
    shown = (
        all_txns[:max_results]
        if max_results and len(all_txns) > max_results
        else all_txns
    )
    cap_note = (
        f" — showing the first {len(shown)}" if len(shown) < len(all_txns) else ""
    )
    lines.append(
        f"**Transactions Found:** {len(all_txns)} | **Total:** {fmt(total_amount)}{cap_note}\n"
    )
    lines.append("| Date | Type | ID | Vendor | Class | Amount | Memo |")
    lines.append("|------|------|----|--------|-------|--------|------|")

    for t in shown:
        memo_short = t["memo"][:40] + "..." if len(t["memo"]) > 40 else t["memo"]
        lines.append(
            f"| {t['date']} | {t['type']} | {t['id']} | {t['vendor']} | "
            f"{t.get('class') or '—'} | {fmt(t['amount'])} | {memo_short} |"
        )

    # Summary by vendor
    from collections import Counter

    vendor_totals = Counter()
    vendor_counts = Counter()
    for t in all_txns:
        vendor_totals[t["vendor"]] += t["amount"]
        vendor_counts[t["vendor"]] += 1

    if len(vendor_totals) > 1:
        lines.append("\n### By Vendor")
        for vendor, total in vendor_totals.most_common(15):
            lines.append(f"  {vendor}: {fmt(total)} ({vendor_counts[vendor]} txns)")

    return "\n".join(lines)


# ===================================================================
# NEW TOOL 7: Schedule C Detailed
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "For Canadian books use qb_t2125_summary.")
async def qb_schedule_c_detailed(tax_year: str = "2025") -> str:
    """Generate a detailed Schedule C (Profit or Loss from Business) mapping with
    QuickBooks account-level detail for each line. More granular than qb_schedule_c —
    shows which QB accounts feed each Schedule C line. tax_year in YYYY format."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"

    # P&L period activity (NOT balance-sheet CurrentBalances). The previous
    # version summed every account's CurrentBalance — including credit-card
    # LIABILITIES ("Delta Platinum Business Card" -> Line 9 via 'car' in 'Card')
    # — which was both the wrong number and the wrong accounts. Now identical
    # to qb_schedule_c so the two tools always agree and reconcile to the P&L.
    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start, "end_date": end, "summarize_column_by": "Total"},
    )

    expense_dict = _extract_pl_expense_accounts(result)
    name_sub, name_fqn = await _chart_maps()
    profile = await _get_allocation_profile(int(tax_year))
    res = _map_expenses_to_schedule_c(expense_dict, name_sub, profile, name_fqn)
    pl_total = _pl_expense_total(result)

    # Income split correctly (see qb_schedule_c) — Sales → Line 1, refunds →
    # Line 2, interest/other → Line 6; never let 'Other Income' overwrite Sales.
    gross_receipts, returns_allow, cogs, other_income = _pl_income_breakdown(
        result, name_sub
    )
    net_receipts = round(gross_receipts - returns_allow, 2)
    gross_profit = round(net_receipts - cogs, 2)
    gross_income = round(gross_profit + other_income, 2)

    # Company name from the connected QuickBooks company (never hardcoded)
    company_name = ""
    try:
        _ci = await qb_query("SELECT * FROM CompanyInfo")
        company_name = (
            _ci.get("QueryResponse", {})
            .get("CompanyInfo", [{}])[0]
            .get("CompanyName", "")
        )
    except Exception:
        pass

    lines = [
        f"## Schedule C Detail — {tax_year}\n",
        *([f"**{company_name}**"] if company_name else []),
        "**EIN:** Check QB Company Info",
        f"**Period:** {start} to {end}\n",
        f"**Line 1 — Gross receipts or sales: {fmt(gross_receipts)}**",
        *(
            [
                f"**Line 2 — Returns and allowances: {fmt(returns_allow)}**",
                f"**Line 3 — Net receipts: {fmt(net_receipts)}**",
            ]
            if returns_allow
            else []
        ),
        *(
            [
                f"**Line 4 — Cost of goods sold: {fmt(cogs)}**",
                f"**Line 5 — Gross profit: {fmt(gross_profit)}**",
            ]
            if cogs
            else []
        ),
        *(
            [f"**Line 6 — Other income (interest, etc.): {fmt(other_income)}**"]
            if other_income
            else []
        ),
        f"**Line 7 — Gross income: {fmt(gross_income)}**\n",
    ]
    # Shared with qb_schedule_c so the two tools can never disagree.
    net = _render_schedule_c_expenses(
        res, profile, tax_year, gross_income, pl_total, lines
    )
    lines.append(
        "\n*Line 30 (business use of home) uses your allocation profile + Form 8829 "
        "gross-income limit; verify account-to-line mappings before filing.*"
    )
    _audit_log(
        "SCHEDULE_C_DETAIL",
        f"year={tax_year} income={fmt(gross_income)} net={fmt(net)}",
    )
    return "\n".join(lines) + tax_data_footer(int(tax_year))


# ===================================================================
# NEW TOOL 8: Create Sub-Account
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_sub_account(
    name: str,
    parent_account_name: str,
    account_type: str = "",
    account_sub_type: str = "",
    description: str = "",
    account_number: str = "",
) -> str:
    """Create a sub-account under an existing parent account. Simpler than qb_create_account
    for building account hierarchies. name: new sub-account name.
    parent_account_name: name of existing parent account.
    account_type/account_sub_type: inherited from parent if not specified.
    account_number: the chart-of-accounts number (AcctNum) — set it at creation
    so it never has to be typed into QuickBooks by hand; qb_update_account can
    add or change it later."""
    name = _sanitize_input(name, "name")
    parent_account_name = _sanitize_input(parent_account_name, "parent_account_name")

    # Find parent account
    parent_result = await qb_query(
        f"SELECT * FROM Account WHERE Name = '{_q_escape(parent_account_name)}' MAXRESULTS 5"
    )
    parents = parent_result.get("QueryResponse", {}).get("Account", [])
    if not parents:
        # Try partial match
        parent_result = await qb_query(
            f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(parent_account_name)}%' MAXRESULTS 5"
        )
        parents = parent_result.get("QueryResponse", {}).get("Account", [])
    if not parents:
        return f"Parent account '{parent_account_name}' not found."
    if len(parents) > 1:
        names = ", ".join(f"{a['Name']} (ID:{a['Id']})" for a in parents)
        return f"Multiple accounts match: {names}. Please be more specific."
    parent = parents[0]

    body = {
        "Name": name,
        "SubAccount": True,
        "ParentRef": {"value": parent["Id"], "name": parent["Name"]},
        "AccountType": account_type or parent.get("AccountType", "Expense"),
        "AccountSubType": account_sub_type or parent.get("AccountSubType", ""),
    }
    if description:
        body["Description"] = description
    if account_number:
        body["AcctNum"] = _sanitize_input(account_number, "account_number")[:20]

    result = await qb_request("POST", "account", json_body=body)
    new_acct = result.get("Account", {})

    _audit_log(
        "CREATE_SUB_ACCOUNT",
        f"name={name} parent={parent['Name']} id={new_acct.get('Id')}",
    )

    return (
        f"✅ Created sub-account '{new_acct.get('FullyQualifiedName', name)}' (ID: {new_acct.get('Id')})\n"
        f"  Parent: {parent['Name']} (ID: {parent['Id']})\n"
        f"  Type: {new_acct.get('AccountType', '?')} / {new_acct.get('AccountSubType', '')}"
    )


@mcp.tool(annotations={"destructiveHint": True})
async def qb_update_account(
    account_name: str,
    new_name: str = "",
    account_number: str = "",
    description: str = "",
) -> str:
    """Update an existing account's name, number (AcctNum), or description —
    e.g. add the chart-of-accounts number to an account created without one.
    account_name: the current account (exact or unambiguous partial name, or
    a fully qualified 'Parent:Child'). Only the fields you pass change; sparse
    update, so everything else on the account is untouched."""
    if not (new_name or account_number or description):
        return (
            "Nothing to change — pass new_name, account_number, and/or " "description."
        )
    acct, err = await _resolve_account(account_name)
    if err:
        return err
    body = {
        "Id": acct["Id"],
        "SyncToken": acct.get("SyncToken", "0"),
        "sparse": True,
        # Name is REQUIRED on Account updates even when unchanged.
        "Name": _sanitize_input(new_name, "new_name") if new_name else acct["Name"],
    }
    if account_number:
        body["AcctNum"] = _sanitize_input(account_number, "account_number")[:20]
    if description:
        body["Description"] = description
    result = await qb_request("POST", "account", json_body=body)
    updated = result.get("Account", {})
    if not updated.get("Id"):
        return f"Account update did not return an Id — raw response: {result}"
    _audit_log(
        "UPDATE_ACCOUNT",
        f"id={acct['Id']} name={updated.get('Name')} "
        f"acctnum={updated.get('AcctNum', '')}",
    )
    num = f"\n  Number: {updated.get('AcctNum')}" if updated.get("AcctNum") else ""
    desc = f"\n  Description: {updated.get('Description')}" if description else ""
    return (
        f"✅ Account updated: {updated.get('FullyQualifiedName', updated.get('Name'))} "
        f"(ID: {updated.get('Id')}){num}{desc}"
    )


# ===================================================================
# NEW TOOL 9: Transaction Detail
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_transaction_detail(entity_type: str, entity_id: str) -> str:
    """Get complete details for a single transaction. entity_type: Purchase, Deposit,
    Transfer, JournalEntry, Bill, Invoice, Payment, SalesReceipt, BillPayment, etc.
    entity_id: the transaction ID. Returns all fields including line items (with
    account AND class per line), memo, metadata.
    """
    entity_type = _sanitize_input(entity_type, "entity_type")
    entity_id = _sanitize_input(entity_id, "entity_id")

    valid_types = [
        "Purchase",
        "Deposit",
        "Transfer",
        "JournalEntry",
        "Bill",
        "Invoice",
        "Payment",
        "SalesReceipt",
        "BillPayment",
        "Estimate",
        "CreditMemo",
        "RefundReceipt",
        "VendorCredit",
    ]
    if entity_type not in valid_types:
        return f"Invalid entity_type '{entity_type}'. Valid types: {', '.join(valid_types)}"

    txn = await qb_read(entity_type.lower(), entity_id)
    entity_data = txn.get(entity_type, {})
    if not entity_data:
        return f"{entity_type} #{entity_id} not found."

    lines = [f"## {entity_type} #{entity_id} — Full Detail\n"]

    # Multicurrency books: show the transaction currency + exchange rate
    cur_tag = _txn_currency_tag(entity_data) if await _multicurrency_enabled() else ""

    # Common fields
    for field, label in [
        ("TxnDate", "Date"),
        ("TotalAmt", "Total"),
        ("PrivateNote", "Memo"),
        ("DocNumber", "Doc Number"),
        ("TxnStatus", "Status"),
    ]:
        val = entity_data.get(field)
        if val is not None:
            if field == "TotalAmt":
                lines.append(f"**{label}:** {fmt(float(val))}{cur_tag}")
            else:
                lines.append(f"**{label}:** {val}")

    # The Credit flag is the ONLY field that distinguishes a card charge from a
    # card payment/refund on a Purchase — both are positive and structurally
    # identical, so surface it explicitly (it answers "is this a payment?").
    if entity_data.get("Credit") is not None:
        is_credit = bool(entity_data.get("Credit"))
        lines.append(
            f"**Credit flag:** {is_credit} — "
            + (
                "money IN: a refund or card payment that REDUCES the account balance"
                if is_credit
                else "money OUT: a normal charge/expense that increases it"
            )
        )
    if entity_data.get("PaymentType"):
        lines.append(f"**Payment type:** {entity_data['PaymentType']}")

    # Entity references
    for ref_field, label in [
        ("EntityRef", "Vendor/Customer"),
        ("AccountRef", "Account"),
        ("DepositToAccountRef", "Deposit To"),
        ("FromAccountRef", "From Account"),
        ("ToAccountRef", "To Account"),
    ]:
        ref = entity_data.get(ref_field, {})
        if ref:
            lines.append(
                f"**{label}:** {ref.get('name', '?')} (ID: {ref.get('value', '?')})"
            )

    # Line items
    txn_lines = entity_data.get("Line", [])
    if txn_lines:
        lines.append(f"\n### Line Items ({len(txn_lines)})")
        for i, line in enumerate(txn_lines, 1):
            detail_type = line.get("DetailType", "?")
            amount = line.get("Amount", 0)
            desc = line.get("Description", "")

            lines.append(f"\n**Line {i}:** {fmt(float(amount))} ({detail_type})")
            if desc:
                lines.append(f"  Description: {desc}")

            # Parse detail based on type
            if detail_type == "AccountBasedExpenseLineDetail":
                detail = line.get("AccountBasedExpenseLineDetail", {})
                lines.append(
                    f"  Account: {detail.get('AccountRef', {}).get('name', '?')}"
                )
            elif detail_type == "JournalEntryLineDetail":
                detail = line.get("JournalEntryLineDetail", {})
                lines.append(
                    f"  Account: {detail.get('AccountRef', {}).get('name', '?')}"
                )
                lines.append(f"  Posting: {detail.get('PostingType', '?')}")
            elif detail_type == "ItemBasedExpenseLineDetail":
                detail = line.get("ItemBasedExpenseLineDetail", {})
                lines.append(f"  Item: {detail.get('ItemRef', {}).get('name', '?')}")

            # Class tracking: surface the class on each line (QBO carries it per
            # line, so this is the only place to read/verify it).
            cls = _line_class_name(line)
            if cls:
                lines.append(f"  Class: {cls}")

    # Metadata
    meta = entity_data.get("MetaData", {})
    if meta:
        lines.append("\n### Metadata")
        lines.append(f"  Created: {meta.get('CreateTime', '?')}")
        lines.append(f"  Updated: {meta.get('LastUpdatedTime', '?')}")
    lines.append(f"  SyncToken: {entity_data.get('SyncToken', '?')}")

    return "\n".join(lines)


# ===================================================================
# NEW TOOL 10: Delete Journal Entry
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_delete_journal_entry(journal_entry_id: str, confirm: bool = False) -> str:
    """Delete a journal entry. Use for removing draft, duplicate, or test JEs.
    journal_entry_id: the JE ID to delete. confirm: must be True to execute deletion.
    ⚠️ This is PERMANENT. Use qb_void_transaction to void instead of delete when possible.
    """
    journal_entry_id = _sanitize_input(journal_entry_id, "journal_entry_id")

    if not confirm:
        # Read the JE first to show what would be deleted
        txn = await qb_read("JournalEntry", journal_entry_id)
        je = txn.get("JournalEntry", {})
        if not je:
            return f"Journal entry #{journal_entry_id} not found."

        memo = je.get("PrivateNote", "(no memo)")
        date = je.get("TxnDate", "?")
        total = je.get("TotalAmt", 0)

        return (
            f"⚠️ **Confirm Deletion**\n"
            f"  JE #{journal_entry_id} | {date} | {fmt(float(total))}\n"
            f"  Memo: {memo[:100]}\n\n"
            f"To delete, call again with confirm=True.\n"
            f"Consider using qb_void_transaction instead (keeps audit trail)."
        )

    _audit_log("DELETE_JE_START", f"id={journal_entry_id}")

    # Read to get SyncToken
    txn = await qb_read("JournalEntry", journal_entry_id)
    je = txn.get("JournalEntry", {})
    if not je:
        return f"Journal entry #{journal_entry_id} not found."

    # QB delete: POST with ?operation=delete
    delete_body = {"Id": journal_entry_id, "SyncToken": je["SyncToken"]}
    await qb_request("POST", "journalentry?operation=delete", json_body=delete_body)

    _audit_log(
        "DELETE_JE_DONE", f"id={journal_entry_id} memo={je.get('PrivateNote', '')[:50]}"
    )

    return f"✅ Journal entry #{journal_entry_id} permanently deleted."


# ===================================================================
# NEW: 1099 Contractor Reporting
# ===================================================================


async def _tally_1099_payments(start: str, end: str) -> "dict | None":
    """Cash-basis, card-excluded, account-attributed payment tally shared by the
    1099-NEC and 1099-MISC reports. Returns {vendor_id: {name, company, tin,
    vendor1099, email, address, total_paid, payment_count, by_account}} or None
    when the company has no vendors.

    Basis rules (both forms, §6041/§6050N + 1099-K coordination):
    - CASH basis: what was PAID in the window — Purchase txns + BillPayment txns,
      never accrual Bill obligations (those mis-time and include unpaid bills).
    - Card/third-party-network payments are EXCLUDED (the processor reports them
      on 1099-K; counting them here would double-report).
    - Every dollar is attributed to an expense account: Purchases by their lines,
      BillPayments by tracing LinkedTxn to the paid Bill and splitting across its
      account lines (proportionally for partial payments). Untraceable dollars go
      to an explicit "(unresolved bill)" bucket — never silently dropped."""
    vendor_result = await qb_query_all("SELECT * FROM Vendor MAXRESULTS 500")
    vendors = vendor_result.get("QueryResponse", {}).get("Vendor", [])
    if not vendors:
        return None

    purchase_result = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
    )
    purchases = purchase_result.get("QueryResponse", {}).get("Purchase", [])

    billpay_result = await qb_query_all(
        f"SELECT * FROM BillPayment WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
    )
    bill_payments = billpay_result.get("QueryResponse", {}).get("BillPayment", [])

    vendor_map = {}
    for v in vendors:
        vid = v.get("Id", "")
        vendor_map[vid] = {
            "name": v.get("DisplayName", "?"),
            "company": v.get("CompanyName", ""),
            "tin": v.get("TaxIdentifier", ""),
            "vendor1099": v.get("Vendor1099", False),
            "email": v.get("PrimaryEmailAddr", {}).get("Address", ""),
            "address": "",
            "total_paid": 0.0,
            "payment_count": 0,
            "by_account": {},  # {expense account name -> amount paid} (1099-box review)
        }
        addr = v.get("BillAddr", {})
        if addr:
            parts = [
                addr.get("Line1", ""),
                addr.get("City", ""),
                addr.get("CountrySubDivisionCode", ""),
                addr.get("PostalCode", ""),
            ]
            vendor_map[vid]["address"] = ", ".join(p for p in parts if p)

    # 1099-NEC EXCLUDES payments made by credit/debit card or third-party network
    # (PayPal, etc.) — the card processor reports those on 1099-K, so counting them
    # here would double-report. QuickBooks' own 1099 wizard drops them the same way.
    def _is_card(txn):
        return (txn.get("PaymentType") or txn.get("PayType") or "") == "CreditCard"

    def _account_splits(txn):
        """[(account_name, amount)] for a Purchase/Bill's expense distribution.
        Uses the account-based expense lines; falls back to the txn's top-level
        AccountRef for the whole TotalAmt when there are no such lines (e.g. a
        single-account check)."""
        splits = []
        for line in txn.get("Line", []) or []:
            d = line.get("AccountBasedExpenseLineDetail")
            if d:
                acct = (
                    d.get("AccountRef", {}).get("name", "") or "(unspecified account)"
                )
                splits.append((acct, float(line.get("Amount", 0) or 0)))
        if not splits:
            acct = txn.get("AccountRef", {}).get("name", "") or "(unspecified account)"
            splits.append((acct, float(txn.get("TotalAmt", 0) or 0)))
        return splits

    # A bill payment carries no expense accounts of its own — its lines are LinkedTxn
    # pointers to the Bill(s) it pays. To attribute a payment to the right accounts we
    # fetch those bills and split each applied amount across the bill's account lines
    # (proportionally, so a partial payment maps correctly).
    linked_bill_ids = set()
    for bp in bill_payments:
        if _is_card(bp):
            continue
        for ln in bp.get("Line", []) or []:
            for lt in ln.get("LinkedTxn", []) or []:
                if lt.get("TxnType") == "Bill" and lt.get("TxnId"):
                    linked_bill_ids.add(str(lt["TxnId"]))

    bills_by_id = {}
    ids = sorted(linked_bill_ids)
    for i in range(0, len(ids), 40):  # batch IN() queries; bills may predate the year
        quoted = ",".join(f"'{x}'" for x in ids[i : i + 40])
        resp = await qb_query_all(f"SELECT * FROM Bill WHERE Id IN ({quoted})")
        for b in resp.get("QueryResponse", {}).get("Bill", []):
            bills_by_id[str(b.get("Id"))] = b

    def _bill_payment_splits(bill_id, applied):
        """Distribute an applied bill-payment amount across the bill's expense
        accounts. Unknown/zero-total bills fall to an explicit review bucket so no
        dollar is silently dropped."""
        bill = bills_by_id.get(str(bill_id))
        if not bill:
            return [("(unresolved bill)", applied)]
        splits = _account_splits(bill)
        total = sum(a for _, a in splits)
        if total <= 0:
            return [("(unresolved bill)", applied)]
        return [(acct, applied * (amt / total)) for acct, amt in splits]

    def _add(vid, acct, amt):
        vm = vendor_map[vid]
        vm["total_paid"] += amt
        vm["by_account"][acct] = vm["by_account"].get(acct, 0.0) + amt

    # Direct payments (Purchase = check/cash/expense), by expense account.
    for p in purchases:
        if _is_card(p):
            continue
        vid = p.get("EntityRef", {}).get("value", "")
        if vid not in vendor_map:
            continue
        for acct, amt in _account_splits(p):
            _add(vid, acct, amt)
        vendor_map[vid]["payment_count"] += 1

    # Bill payments, traced to the accounts on the bills they paid.
    for bp in bill_payments:
        if _is_card(bp):
            continue
        vid = bp.get("VendorRef", {}).get("value", "")
        if vid not in vendor_map:
            continue
        applied_any = False
        for ln in bp.get("Line", []) or []:
            amt = float(ln.get("Amount", 0) or 0)
            bill_id = next(
                (
                    lt.get("TxnId")
                    for lt in ln.get("LinkedTxn", []) or []
                    if lt.get("TxnType") == "Bill"
                ),
                None,
            )
            if bill_id:
                applied_any = True
                for acct, a in _bill_payment_splits(bill_id, amt):
                    _add(vid, acct, a)
        if not applied_any:  # a payment we couldn't trace to a bill — don't drop it
            _add(vid, "(unresolved bill)", float(bp.get("TotalAmt", 0) or 0))
        vendor_map[vid]["payment_count"] += 1

    return vendor_map


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Use qb_t4a_contractor_report.")
async def qb_1099_contractor_report(
    tax_year: str = "2025", threshold: float = 0.0
) -> str:
    """Generate 1099-NEC contractor reporting data for a tax year.
    Lists all vendors paid at or above the IRS reporting threshold via
    non-employee compensation ($600 through 2025; $2,000 from 2026 under
    OBBBA, auto-selected by tax_year). Shows vendor name, total paid, TIN
    status, and address. tax_year: YYYY. threshold: optional override."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"
    if not threshold:
        try:
            threshold, _t_note = tax_value_or_latest(
                "NEC_1099_THRESHOLD", int(tax_year)
            )
        except TaxDataError as e:
            return str(e)
    threshold = _validate_amount(threshold, "threshold")

    vendor_map = await _tally_1099_payments(start, end)
    if vendor_map is None:
        return "No vendors found."

    # 1099 box mapping: if the company designated which accounts are box-1 comp (via
    # qb_allocation_profile's nec_1099_accounts_json), the reportable amount is the comp
    # portion only — reimbursements/goods ("exclude") and still-unmapped accounts are
    # shown but NOT counted (we never guess that an account is compensation). Without a
    # mapping, the whole non-card total is provisional and the breakdown is shown so the
    # filer can designate accounts.
    nec_map = (await _get_allocation_profile(tax_year)).get("nec_1099_accounts") or {}
    for info in vendor_map.values():
        box1 = excluded = unmapped = 0.0
        for acct, amt in info["by_account"].items():
            box = nec_map.get(acct)
            if box == "box1":
                box1 += amt
            elif box:  # "exclude" or a misc_* box — mapped, just not NEC comp
                excluded += amt
            else:
                unmapped += amt
        info["box1"], info["excluded"], info["unmapped"] = box1, excluded, unmapped
        info["reportable_amount"] = box1 if nec_map else info["total_paid"]

    # 1099-NEC applies ONLY to vendors the business marked "Track payments for
    # 1099" in QuickBooks (the Vendor1099 flag). Filtering by dollar amount
    # alone wrongly swept in banks and credit-card/loan payments, SaaS
    # corporations, product purchases, and owner draws — none of which are
    # 1099-NEC reportable. Respect the flag: reportable = flagged vendors only.
    any_flagged = any(info["vendor1099"] for info in vendor_map.values())
    reportable, review = [], []
    for info in vendor_map.values():
        if info["reportable_amount"] < threshold:
            continue
        (reportable if info["vendor1099"] else review).append(info)
    reportable.sort(key=lambda x: x["reportable_amount"], reverse=True)
    review.sort(key=lambda x: x["reportable_amount"], reverse=True)

    lines = [
        f"## 1099-NEC Contractor Report — {tax_year}",
        f"**Threshold:** {fmt(threshold)} · reportable = vendors marked "
        "“Track payments for 1099” in QuickBooks",
        f"**Basis:** cash — amounts **paid** in {tax_year} (checks/cash + bill "
        "payments). Card payments are excluded (those are reported on 1099-K by the "
        "processor).",
        (
            "**Account mapping ACTIVE:** the reportable total counts only accounts you "
            "designated **box 1** (nonemployee comp). Excluded and still-unmapped "
            "accounts are shown per contractor but **not counted** — map any that are "
            "comp with qb_allocation_profile."
            if nec_map
            else "**Workpaper, not a filing:** each contractor’s payments are broken "
            "out by expense account below (comp vs reimbursements/goods). No 1099 "
            "account mapping is set, so this counts ALL non-card payments — designate "
            "box-1 accounts with qb_allocation_profile (nec_1099_accounts_json), or "
            "verify against QuickBooks’ 1099 wizard, before filing."
        ),
        f"**Reportable vendors:** {len(reportable)}\n",
    ]

    grand_total = 0.0
    missing_tin = 0
    missing_addr = 0

    if reportable:
        for i, v in enumerate(reportable, 1):
            grand_total += v["reportable_amount"]
            if not v["tin"]:
                missing_tin += 1
            if not v["address"]:
                missing_addr += 1
            tin_status = "✅ On file" if v["tin"] else "⚠️ MISSING"
            lines.append(f"### {i}. {v['name']}")
            if nec_map:
                lines.append(
                    f"  **1099-NEC box 1: {fmt(v['reportable_amount'])}** "
                    f"(of {fmt(v['total_paid'])} paid, {v['payment_count']} payments)"
                )
            else:
                lines.append(
                    f"  **Total Paid:** {fmt(v['total_paid'])} ({v['payment_count']} payments)"
                )
            # Per-account breakdown so a filer can see comp vs reimbursements/goods and
            # decide what's box-1 reportable (QBO doesn't expose the box→account map).
            for acct, amt in sorted(
                v["by_account"].items(), key=lambda kv: kv[1], reverse=True
            ):
                tag = ""
                if nec_map:
                    box = nec_map.get(acct)
                    if box == "box1":
                        tag = "  ✓ box 1"
                    elif box == "exclude":
                        tag = "  (excluded)"
                    elif box:  # a misc_* designation — reported on the other form
                        tag = "  (→ 1099-MISC)"
                    else:
                        tag = "  ⚠️ unmapped"
                lines.append(f"    - {acct}: {fmt(amt)}{tag}")
            if nec_map and v["unmapped"] > 0.005:
                lines.append(
                    f"  ⚠️ {fmt(v['unmapped'])} in unmapped accounts is NOT counted — "
                    "map any that are compensation with qb_allocation_profile."
                )
            lines.append(f"  **TIN Status:** {tin_status}")
            if v["company"]:
                lines.append(f"  **Company:** {v['company']}")
            lines.append(
                "  **Address:** "
                + (v["address"] or "⚠️ MISSING — needed for 1099-NEC filing")
            )
            if v["email"]:
                lines.append(f"  **Email:** {v['email']}")
            lines.append("")
    elif not any_flagged:
        lines.append(
            "No vendors are marked for 1099 tracking in QuickBooks, so there is "
            "nothing to report yet. In QuickBooks, open each **contractor** vendor "
            "→ **Edit** → check **“Track payments for 1099”** (and collect "
            "a W-9), then re-run. 1099-NEC covers non-employee **compensation** — "
            "not corporations, credit-card/loan payments, product purchases, or "
            "owner draws.\n"
        )
    else:
        lines.append("No 1099-flagged vendors reached the threshold this year.\n")

    # Advisory review list: paid over threshold but NOT flagged. These are NOT
    # automatically reportable — most (banks, corporations, goods, owner draws)
    # are excluded from 1099-NEC. Surfaced only so a real contractor that wasn't
    # flagged can be caught and corrected in QuickBooks.
    if review:
        lines.append("---")
        lines.append(f"### Not marked for 1099 — review ({len(review)})")
        lines.append(
            "*Paid over the threshold but not flagged in QuickBooks, so **not "
            "counted above**. Corporations, product purchases, credit-card/loan "
            "payments, and owner draws are not 1099-NEC reportable. If any below "
            "is an individual/LLC you paid for services, mark them in QuickBooks "
            "and re-run.*\n"
        )
        for v in review[:20]:
            lines.append(
                f"  - {v['name']}: {fmt(v['total_paid'])} "
                f"({v['payment_count']} payments)"
            )
        lines.append("")

    lines.extend(
        [
            "---",
            "### Summary",
            f"  Reportable (1099-flagged) payments: {fmt(grand_total)}",
            f"  Vendors requiring 1099-NEC: {len(reportable)}",
            f"  Missing TIN: {missing_tin}",
            f"  Missing address: {missing_addr}",
            "",
        ]
    )

    if reportable and (missing_tin > 0 or missing_addr > 0):
        lines.append("### ⚠️ Action Items")
        if missing_tin > 0:
            lines.append(
                f"  - Collect W-9 from {missing_tin} flagged vendor(s) to get TIN"
            )
        if missing_addr > 0:
            lines.append(
                f"  - Collect mailing address from {missing_addr} flagged vendor(s)"
            )
        lines.append(f"  - 1099-NEC filing deadline: January 31, {int(tax_year)+1}")
        lines.append("  - Use IRS FIRE system or approved e-file provider")

    _audit_log(
        "1099_REPORT",
        f"year={tax_year} reportable={len(reportable)} total={fmt(grand_total)}",
    )
    return "\n".join(lines) + tax_data_footer(int(tax_year))


# 1099-MISC boxes we support, keyed by the account-mapping value set in
# qb_allocation_profile (nec_1099_accounts_json). "royalty" boxes use the $10
# §6050N threshold; "general" boxes use the §6041 threshold ($600/$2,000-OBBBA).
_MISC_1099_BOXES = {
    "misc_rents": ("Box 1 — Rents", "general"),
    "misc_royalties": ("Box 2 — Royalties", "royalty"),
    "misc_other": ("Box 3 — Other income", "general"),
    "misc_medical": ("Box 6 — Medical and health care payments", "general"),
    "misc_attorney": ("Box 10 — Gross proceeds paid to an attorney", "general"),
}


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Use qb_t4a_contractor_report.")
async def qb_1099_misc_report(tax_year: str = "2025") -> str:
    """Generate 1099-MISC reporting data for a tax year — rents (box 1),
    royalties (box 2, $10 threshold), other income (box 3), medical payments
    (box 6), and gross proceeds to attorneys (box 10). Cash basis, card payments
    excluded (1099-K), amounts attributed per expense account. Requires the
    account→box mapping set via qb_allocation_profile (nec_1099_accounts_json
    with values misc_rents / misc_royalties / misc_other / misc_medical /
    misc_attorney) — QuickBooks doesn't expose its box map and we never guess
    which accounts are rents or royalties. tax_year: YYYY."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"
    try:
        general_thr, _n1 = tax_value_or_latest("NEC_1099_THRESHOLD", int(tax_year))
        royalty_thr, _n2 = tax_value_or_latest("ROYALTY_1099_THRESHOLD", int(tax_year))
    except TaxDataError as e:
        return str(e)

    box_map = (await _get_allocation_profile(tax_year)).get("nec_1099_accounts") or {}
    misc_accounts = {a: b for a, b in box_map.items() if b in _MISC_1099_BOXES}
    if not misc_accounts:
        return (
            f"## 1099-MISC Report — {tax_year}\n\n"
            "No accounts are mapped to 1099-MISC boxes yet, and QuickBooks does not "
            "expose its own box mapping through the API — so there is nothing this "
            "report can count without guessing (which it never does).\n\n"
            "Map the relevant expense accounts with qb_allocation_profile, e.g.:\n"
            '  nec_1099_accounts_json = {"Rent - Equipment": "misc_rents", '
            '"Royalty Payments": "misc_royalties"}\n\n'
            "Supported designations: misc_rents (box 1), misc_royalties (box 2, $10 "
            "threshold), misc_other (box 3), misc_medical (box 6), misc_attorney "
            "(box 10). Then re-run this report."
        ) + tax_data_footer(int(tax_year))

    vendor_map = await _tally_1099_payments(start, end)
    if vendor_map is None:
        return "No vendors found."

    def _thr(box_key):
        return royalty_thr if _MISC_1099_BOXES[box_key][1] == "royalty" else general_thr

    for info in vendor_map.values():
        boxes: dict = {}
        for acct, amt in info["by_account"].items():
            b = misc_accounts.get(acct)
            if b:
                boxes[b] = boxes.get(b, 0.0) + amt
        info["misc_boxes"] = boxes
        info["misc_total"] = sum(boxes.values())
        info["misc_reportable"] = any(amt >= _thr(b) for b, amt in boxes.items())

    reportable = [
        v for v in vendor_map.values() if v["vendor1099"] and v["misc_reportable"]
    ]
    review = [
        v for v in vendor_map.values() if not v["vendor1099"] and v["misc_reportable"]
    ]
    reportable.sort(key=lambda x: x["misc_total"], reverse=True)
    review.sort(key=lambda x: x["misc_total"], reverse=True)

    lines = [
        f"## 1099-MISC Report — {tax_year}",
        f"**Thresholds:** {fmt(general_thr)} per box (§6041) · royalties "
        f"{fmt(royalty_thr)} (§6050N)",
        f"**Basis:** cash — amounts **paid** in {tax_year} (checks/cash + bill "
        "payments). Card payments are excluded (those are reported on 1099-K by the "
        "processor).",
        "**Counted accounts:** only those you mapped to MISC boxes via "
        "qb_allocation_profile — "
        + ", ".join(
            f"{a} → {_MISC_1099_BOXES[b][0].split('—')[0].strip()}"
            for a, b in sorted(misc_accounts.items())
        )
        + ". Unmapped accounts are never guessed.",
        f"**Reportable vendors:** {len(reportable)}\n",
    ]

    grand_total = 0.0
    box_totals: dict = {}
    missing_tin = missing_addr = 0
    for i, v in enumerate(reportable, 1):
        grand_total += v["misc_total"]
        if not v["tin"]:
            missing_tin += 1
        if not v["address"]:
            missing_addr += 1
        lines.append(f"### {i}. {v['name']}")
        for b, amt in sorted(
            v["misc_boxes"].items(), key=lambda kv: kv[1], reverse=True
        ):
            met = "" if amt >= _thr(b) else "  (under threshold — not required)"
            lines.append(f"  **{_MISC_1099_BOXES[b][0]}:** {fmt(amt)}{met}")
            box_totals[b] = box_totals.get(b, 0.0) + amt
        lines.append(
            "  **TIN Status:** " + ("✅ On file" if v["tin"] else "⚠️ MISSING")
        )
        if v["company"]:
            lines.append(f"  **Company:** {v['company']}")
        lines.append(
            "  **Address:** "
            + (v["address"] or "⚠️ MISSING — needed for 1099-MISC filing")
        )
        lines.append("")
    if not reportable:
        lines.append(
            "No 1099-flagged vendor reached a MISC box threshold this year. "
            "(Vendors must be marked “Track payments for 1099” in QuickBooks to be "
            "counted — including corporations for boxes 6 and 10, which are "
            "reportable even to corporations.)\n"
        )

    if review:
        lines.append("---")
        lines.append(f"### Not marked for 1099 — review ({len(review)})")
        lines.append(
            "*These vendors were paid over a MISC threshold in MISC-mapped accounts "
            "but aren’t flagged “Track payments for 1099” in QuickBooks, so they are "
            "**not counted above**. Note: medical (box 6) and attorney gross proceeds "
            "(box 10) are reportable **even to corporations** — if any of these "
            "should receive a 1099-MISC, flag them in QuickBooks and re-run.*\n"
        )
        for v in review[:20]:
            det = ", ".join(
                f"{_MISC_1099_BOXES[b][0].split('—')[0].strip()} {fmt(amt)}"
                for b, amt in sorted(v["misc_boxes"].items())
            )
            lines.append(f"  - {v['name']}: {det}")
        lines.append("")

    lines.extend(["---", "### Summary"])
    for b, amt in sorted(box_totals.items()):
        lines.append(f"  {_MISC_1099_BOXES[b][0]}: {fmt(amt)}")
    lines.extend(
        [
            f"  Total reportable (flagged vendors): {fmt(grand_total)}",
            f"  Vendors requiring 1099-MISC: {len(reportable)}",
            f"  Missing TIN: {missing_tin} · Missing address: {missing_addr}",
            "",
            "**Deadlines:** recipient copies Jan 31 (Feb 15 for box 10); IRS filing "
            f"Feb 28 {int(tax_year) + 1} on paper / Mar 31 {int(tax_year) + 1} e-file.",
            "**Workpaper, not a filing** — verify the box mapping and amounts against "
            "QuickBooks’ 1099 wizard and the Form 1099-MISC instructions before filing.",
        ]
    )

    _audit_log(
        "1099_MISC_REPORT",
        f"year={tax_year} reportable={len(reportable)} total={fmt(grand_total)}",
    )
    return "\n".join(lines) + tax_data_footer(int(tax_year))


def _extract_pl_section_accounts(pl_result: dict, header_match: str) -> dict:
    """{account_name: amount} for ONE P&L section (header contains header_match,
    case-insensitive) — the same parent-residual walk as
    _extract_pl_expense_accounts, kept separate so the Schedule C path is
    untouched. Used by the 1120-S workpaper for Income / Other Income / COGS."""
    out: dict = {}

    def walk(rows, parent_path=""):
        total = 0.0
        for section in rows or []:
            nested = section.get("Rows", {}).get("Row", [])
            col = section.get("ColData", [])
            if nested:
                hdr = section.get("Header", {}).get("ColData", [{}]) or [{}]
                name = hdr[0].get("value", "")
                this_path = f"{parent_path}:{name}" if parent_path and name else name
                children_sum = walk(nested, this_path)
                summ = section.get("Summary", {}).get("ColData", [])
                try:
                    grp_total = (
                        float(summ[-1].get("value", "0") or 0)
                        if len(summ) >= 2
                        else children_sum
                    )
                except (ValueError, TypeError):
                    grp_total = children_sum
                residual = round(grp_total - children_sum, 2)
                if name and abs(residual) > 0.005:
                    out[this_path] = out.get(this_path, 0.0) + residual
                total += grp_total
            elif len(col) >= 2:
                name = col[0].get("value", "")
                key = f"{parent_path}:{name}" if parent_path and name else name
                try:
                    val = float(col[-1].get("value", "0") or 0)
                except (ValueError, TypeError):
                    val = 0.0
                if name and val != 0:
                    out[key] = out.get(key, 0.0) + val
                total += val
        return round(total, 2)

    want = header_match.lower()
    for section in pl_result.get("Rows", {}).get("Row", []):
        header = (section.get("Header", {}).get("ColData") or [{}])[0].get("value", "")
        if header.lower() == want:
            walk(section.get("Rows", {}).get("Row", []))
    return out


async def _gl_net_activity(acct: dict, start: str, end: str):
    """Net GeneralLedger activity for one account over a window, or None when the
    amount column can't be identified (never risk a wrong figure — the caller
    reports 'could not compute' instead)."""
    report = await qb_request(
        "GET",
        "reports/GeneralLedger",
        params={"start_date": start, "end_date": end, "account": acct.get("Id")},
    )
    if (report or {}).get("Columns", {}).get("Column"):
        amount_idx = _gl_col_index(report, _GL_AMOUNT_KEYS, avoid=_GL_BALANCE_KEYS)
        if amount_idx is None:
            return None
    else:
        amount_idx = -1
    total = 0.0

    def collect(sections):
        nonlocal total
        for s in sections or []:
            hdr = (s.get("Header", {}).get("ColData") or [{}])[0].get("value", "")
            nested = s.get("Rows", {}).get("Row", [])
            if hdr == acct.get("Name") and nested:
                for leaf in nested:
                    cd = leaf.get("ColData", [])
                    if len(cd) > abs(amount_idx):
                        try:
                            total += float(cd[amount_idx].get("value", "") or 0)
                        except (ValueError, TypeError):
                            pass
            elif nested:
                collect(nested)

    collect(report.get("Rows", {}).get("Row", []))
    return round(total, 2)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Canadian corporations file a T2 — use qb_t2_summary.")
async def qb_form_1120s_summary(tax_year: str = "2025") -> str:
    """Form 1120-S (S corporation) book-to-tax WORKPAPER for a tax year: page-1
    ordinary income arranged from the books, separately-stated Schedule K items
    pulled out (interest, dividends, charitable, tax-exempt), a Schedule M-1
    book→tax reconciliation with a proven tie-out, a per-shareholder K-1 summary
    from declared ownership, and a reasonable-compensation advisory. Requires the
    entity declaration (qb_allocation_profile: entity_type='s_corp', shareholders,
    officer-comp + distribution accounts) — nothing is guessed. tax_year: YYYY."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"
    profile = await _get_allocation_profile(tax_year)
    ent = profile.get("entity") or {}
    if ent.get("type") != "s_corp":
        return (
            f"## Form 1120-S — {tax_year}\n\n"
            "This company isn't declared as an S corporation, and entity type is "
            "never guessed. If it IS an S-corp, declare it first:\n\n"
            "  qb_allocation_profile(tax_year=" + str(tax_year) + ", "
            "entity_type='s_corp',\n"
            '    shareholders_json=\'[{"name":"…","ownership_pct":1.0}]\',\n'
            "    officer_comp_accounts_json='[\"Officer Wages\"]',\n"
            "    distribution_accounts_json='[\"Shareholder Distributions\"]')\n\n"
            "Then re-run. (Sole proprietors: use qb_schedule_c / "
            "qb_schedule_c_detailed instead.)"
        )

    pl = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start, "end_date": end, "summarize_column_by": "Total"},
    )
    subs, fqns = await _chart_maps()
    expense_accounts = _extract_pl_expense_accounts(pl)
    income_accounts = {
        **_extract_pl_section_accounts(pl, "Income"),
        **_extract_pl_section_accounts(pl, "Other Income"),
    }
    cogs_accounts = _extract_pl_section_accounts(pl, "Cost of Goods Sold")

    officer_names = set(ent.get("officer_comp_accounts") or [])

    def _is_declared(name, declared):
        leaf = name.rsplit(":", 1)[-1]
        return name in declared or leaf in declared or fqns.get(name, "") in declared

    # Classify every book account onto its 1120-S line (form="1120s"), splitting
    # separately-stated Schedule K items out of page-1 ordinary income.
    page1: dict = {}  # line -> {"total": float, "accounts": [(name, amt)]}
    schk: dict = {}
    nonded: list = []  # (name, amt, line-desc) → Sch K 16c

    def _post(bucket, line, name, amt):
        b = bucket.setdefault(line, {"total": 0.0, "accounts": []})
        b["total"] = round(b["total"] + amt, 2)
        b["accounts"].append((name, amt))

    for name, amt in sorted(income_accounts.items()):
        line, _desc, flags = classify_account(
            name, subs.get(name, ""), "US", form="1120s"
        )
        if "separately_stated" in flags:
            _post(schk, line, name, amt)
        elif line in ("1b",):
            _post(page1, "1b", name, abs(amt))
        else:
            _post(page1, "1a" if line == "1a" else "5", name, amt)
    for name, amt in sorted(cogs_accounts.items()):
        _post(page1, "2", name, amt)

    meals_total = 0.0
    for name, amt in sorted(expense_accounts.items()):
        amt = abs(amt)
        line, desc, flags = classify_account(
            name, subs.get(name, ""), "US", form="1120s"
        )
        if _is_declared(name, officer_names):
            _post(page1, "7", name, amt)  # declared officer comp overrides
            continue
        if "separately_stated" in flags:  # charitable → K12a
            _post(schk, line, name, amt)
            continue
        if "nondeductible" in flags:
            nonded.append((name, amt, desc))
            continue
        if line == "20_meals":
            meals_total += amt
            continue
        _post(page1, line, name, amt)

    # Meals: 50% deductible on line 20; the disallowed half is Sch K 16c.
    meals_factor, meals_cite = line_limitation("20_meals", "US")
    meals_ded = round(meals_total * meals_factor, 2)
    meals_disallowed = round(meals_total - meals_ded, 2)
    if meals_ded:
        _post(
            page1, "20", f"Meals ({meals_factor:.0%} of {fmt(meals_total)})", meals_ded
        )

    # Distributions (Sch K 16d) from the DECLARED equity accounts' GL activity.
    dist_names = set(ent.get("distribution_accounts") or [])
    distributions = 0.0
    dist_note = ""
    if dist_names:
        accts = (
            (await qb_query_all("SELECT * FROM Account MAXRESULTS 500"))
            .get("QueryResponse", {})
            .get("Account", [])
        )
        matched = [
            a
            for a in accts
            if a.get("Name") in dist_names
            or a.get("FullyQualifiedName", "") in dist_names
        ]
        if not matched:
            dist_note = (
                "⚠️ none of the declared distribution accounts were found in the "
                "chart — check the names in qb_allocation_profile."
            )
        for a in matched:
            net = await _gl_net_activity(a, start, end)
            if net is None:
                dist_note = (
                    f"⚠️ could not read the GL amount column for "
                    f"'{a.get('Name')}' — distributions incomplete."
                )
                continue
            # Equity debits (draws) are negative in the GL; distributions OUT are
            # presented positive.
            distributions = round(distributions + -net, 2)
    else:
        dist_note = (
            "no distribution accounts declared — Sch K 16d and the "
            "reasonable-comp check need them (qb_allocation_profile)."
        )

    catalog = _CATALOG_1120S()
    total_income = round(
        page1.get("1a", {}).get("total", 0.0)
        - page1.get("1b", {}).get("total", 0.0)
        - page1.get("2", {}).get("total", 0.0)
        + page1.get("5", {}).get("total", 0.0),
        2,
    )
    deduction_lines = [ln for ln in page1 if ln not in ("1a", "1b", "2", "5")]
    total_deductions = round(sum(page1[ln]["total"] for ln in deduction_lines), 2)
    ordinary = round(total_income - total_deductions, 2)

    # --- render -----------------------------------------------------------
    lines = [
        f"## Form 1120-S Workpaper — {tax_year}",
        f"**Period:** {start} to {end} · entity declared S corporation"
        + (
            f" (election effective {ent['s_election_effective']})"
            if ent.get("s_election_effective")
            else ""
        ),
        "**Workpaper, not a filing** — book values arranged onto verified 1120-S "
        "lines; depreciation is BOOK depreciation (reconcile tax depreciation via "
        "qb_depreciation_schedule / Form 4562 before filing).\n",
        "### Page 1 — Ordinary business income",
        f"  Line 1a — Gross receipts or sales: {fmt(page1.get('1a', {}).get('total', 0))}",
    ]
    if page1.get("1b", {}).get("total"):
        lines.append(f"  Line 1b — Returns and allowances: {fmt(page1['1b']['total'])}")
    if page1.get("2", {}).get("total"):
        lines.append(f"  Line 2 — Cost of goods sold: {fmt(page1['2']['total'])}")
    if page1.get("5", {}).get("total"):
        lines.append(f"  Line 5 — Other income (loss): {fmt(page1['5']['total'])}")
    lines.append(f"  **Line 6 — Total income: {fmt(total_income)}**")
    for ln in sorted(
        deduction_lines, key=lambda x: (len(x), x)
    ):  # numeric-ish order: 7,8,9,10…
        b = page1[ln]
        desc = catalog.get(ln, {}).get("desc", "Other deductions")
        lines.append(f"  Line {ln} — {desc}: {fmt(b['total'])}")
        for name, amt in b["accounts"]:
            lines.append(f"    - {name}: {fmt(amt)}")
    if not page1.get("7"):
        lines.append(
            "  ⚠️ Line 7 (Compensation of officers) is $0.00 — no officer-comp "
            "accounts are declared or they had no activity. Declare them with "
            "qb_allocation_profile (officer_comp_accounts_json)."
        )
    lines.append(f"  **Line 21 — Total deductions: {fmt(total_deductions)}**")
    lines.append(f"  **Line 22 — Ordinary business income (loss): {fmt(ordinary)}**\n")

    lines.append("### Schedule K — separately stated items")
    k_income = 0.0
    for ln in sorted(schk):
        desc = catalog.get(ln, {}).get("desc", ln)
        lines.append(f"  {desc}: {fmt(schk[ln]['total'])}")
        for name, amt in schk[ln]["accounts"]:
            lines.append(f"    - {name}: {fmt(amt)}")
    k4 = schk.get("K4", {}).get("total", 0.0)
    k5a = schk.get("K5a", {}).get("total", 0.0)
    k12a = schk.get("K12a", {}).get("total", 0.0)
    k16a = schk.get("K16a", {}).get("total", 0.0)
    k_income = round(k4 + k5a, 2)
    k16c = round(meals_disallowed + sum(a for _n, a, _d in nonded), 2)
    if meals_disallowed:
        lines.append(
            f"  Item 16c — Nondeductible: meals disallowed "
            f"({fmt(meals_disallowed)}, {meals_cite})"
        )
    for name, amt, desc in nonded:
        lines.append(f"  Item 16c — Nondeductible: {name} ({fmt(amt)}) — {desc}")
    lines.append(
        f"  Item 16d — Distributions: {fmt(distributions)}"
        + (f"  ({dist_note})" if dist_note else "")
    )

    # Schedule M-1: book income ↔ return income, tie-out PROVEN or loudly not.
    book_income = round(
        sum(income_accounts.values())
        - sum(cogs_accounts.values())
        - sum(abs(v) for v in expense_accounts.values()),
        2,
    )
    m1_left = round(book_income + k16c - k16a, 2)
    m1_right = round(ordinary + k_income - k12a, 2)
    tie = abs(m1_left - m1_right) < 0.01
    lines += [
        "\n### Schedule M-1 — book→tax reconciliation",
        f"  Net income per books: {fmt(book_income)}",
        f"  + Nondeductible expenses (Sch K 16c): {fmt(k16c)}",
        f"  − Tax-exempt interest (Sch K 16a): {fmt(k16a)}",
        f"  = Income per return: {fmt(m1_left)}",
        f"  Return side (line 22 + K income − K charitable): {fmt(m1_right)}",
        (
            "  ✅ Ties out."
            if tie
            else f"  ⚠️ DOES NOT TIE — unreconciled {fmt(round(m1_left - m1_right, 2))}. "
            "Likely an unclassified account or a book/tax timing item; review before "
            "relying on any figure above."
        ),
    ]

    # Per-shareholder K-1 summary (pro-rata from DECLARED ownership).
    shareholders = ent.get("shareholders") or []
    if shareholders:
        lines.append("\n### K-1 summary (pro-rata, per declared ownership)")
        for s in shareholders:
            pct = float(s.get("ownership_pct", 0))
            lines.append(
                f"  **{s.get('name')} ({pct * 100:.2f}%)** — ordinary income "
                f"{fmt(round(ordinary * pct, 2))} · interest {fmt(round(k4 * pct, 2))} · "
                f"dividends {fmt(round(k5a * pct, 2))} · charitable "
                f"{fmt(round(k12a * pct, 2))} · nondeductible {fmt(round(k16c * pct, 2))} · "
                f"distributions {fmt(round(distributions * pct, 2))}"
            )
    else:
        lines.append(
            "\n### K-1 summary\n  ⚠️ No shareholders declared — declare them with "
            "qb_allocation_profile (shareholders_json) to get per-shareholder K-1 "
            "allocations."
        )

    # Reasonable-compensation advisory: ratios + the rule, never a dollar verdict.
    officer_comp = page1.get("7", {}).get("total", 0.0)
    lines.append("\n### Reasonable-compensation check (advisory)")
    lines.append(
        f"  Officer compensation (line 7): {fmt(officer_comp)} · "
        f"Distributions (K 16d): {fmt(distributions)}"
    )
    if distributions > 0.005 and officer_comp < 0.005:
        lines.append(
            "  🔴 HIGH RISK: shareholder distributions with NO officer compensation "
            "is the classic S-corp audit trigger (Rev. Rul. 74-44: distributions in "
            "lieu of reasonable salary are recharacterized as wages). Discuss a "
            "reasonable salary with your CPA."
        )
    elif distributions > 0.005 and officer_comp < 0.25 * (officer_comp + distributions):
        lines.append(
            "  🟡 REVIEW: officer compensation is under 25% of comp + distributions. "
            "The IRS requires REASONABLE compensation for services before "
            "distributions; document how the salary was set."
        )
    else:
        lines.append(
            "  ℹ️ No automatic flag. Reasonableness is facts-and-circumstances "
            "(role, hours, market comparables) — this check reports ratios only and "
            "never computes a 'correct' salary."
        )

    _audit_log(
        "1120S_SUMMARY",
        f"year={tax_year} ordinary={fmt(ordinary)} m1_tie={'yes' if tie else 'NO'}",
    )
    return "\n".join(lines) + tax_data_footer(int(tax_year))


def _CATALOG_1120S() -> dict:
    from accountingqb.tax_tables import _1120S_CATALOG

    return _1120S_CATALOG


def _CATALOG_1065() -> dict:
    from accountingqb.tax_tables import _1065_CATALOG

    return _1065_CATALOG


def _CATALOG_T2() -> dict:
    """GIFI line descriptions for the T2 workpaper: the T2125 income-statement
    catalog (shared GIFI codes) overlaid with the T2-specific lines (8670, the
    GIFI summary lines, and the Schedule 1 reconciliation lines)."""
    from accountingqb.tax_tables import _T2_CATALOG, _T2125_CATALOG

    return {**_T2125_CATALOG, **_T2_CATALOG}


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("US", "Canadian partnerships file a T5013 — not yet supported.")
async def qb_form_1065_summary(tax_year: str = "2025") -> str:
    """Form 1065 (partnership / multi-member LLC) book-to-tax WORKPAPER for a tax
    year: page-1 ordinary income arranged from the books (guaranteed payments to
    partners split to line 10), separately-stated Schedule K items pulled out
    (interest, dividends, charitable, tax-exempt), a Schedule M-1 book→tax
    reconciliation with a proven tie-out, and a per-partner K-1 summary from
    declared ownership. Requires the entity declaration (qb_allocation_profile:
    entity_type='partnership', shareholders_json for the partners,
    guaranteed_payment_accounts + distribution_accounts) — nothing is guessed.
    tax_year: YYYY."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"
    profile = await _get_allocation_profile(tax_year)
    ent = profile.get("entity") or {}
    if ent.get("type") != "partnership":
        return (
            f"## Form 1065 — {tax_year}\n\n"
            "This company isn't declared as a partnership, and entity type is "
            "never guessed. If it IS one (incl. a multi-member LLC), declare it:\n\n"
            "  qb_allocation_profile(tax_year=" + str(tax_year) + ", "
            "entity_type='partnership',\n"
            '    shareholders_json=\'[{"name":"…","ownership_pct":0.5}, …]\',\n'
            "    guaranteed_payment_accounts_json='[\"Guaranteed Payments\"]',\n"
            "    distribution_accounts_json='[\"Partner Distributions\"]')\n\n"
            "Then re-run. (S-corps: qb_form_1120s_summary; sole proprietors: "
            "qb_schedule_c_detailed.)"
        )

    pl = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start, "end_date": end, "summarize_column_by": "Total"},
    )
    subs, fqns = await _chart_maps()
    expense_accounts = _extract_pl_expense_accounts(pl)
    income_accounts = {
        **_extract_pl_section_accounts(pl, "Income"),
        **_extract_pl_section_accounts(pl, "Other Income"),
    }
    cogs_accounts = _extract_pl_section_accounts(pl, "Cost of Goods Sold")

    gp_names = set(ent.get("guaranteed_payment_accounts") or [])

    def _is_declared(name, declared):
        leaf = name.rsplit(":", 1)[-1]
        return name in declared or leaf in declared or fqns.get(name, "") in declared

    page1: dict = {}
    schk: dict = {}
    nonded: list = []

    def _post(bucket, line, name, amt):
        b = bucket.setdefault(line, {"total": 0.0, "accounts": []})
        b["total"] = round(b["total"] + amt, 2)
        b["accounts"].append((name, amt))

    for name, amt in sorted(income_accounts.items()):
        line, _desc, flags = classify_account(
            name, subs.get(name, ""), "US", form="1065"
        )
        if "separately_stated" in flags:
            _post(schk, line, name, amt)
        elif line == "1b":
            _post(page1, "1b", name, abs(amt))
        else:
            _post(page1, "1a" if line == "1a" else "7", name, amt)
    for name, amt in sorted(cogs_accounts.items()):
        _post(page1, "2", name, amt)

    meals_total = 0.0
    for name, amt in sorted(expense_accounts.items()):
        amt = abs(amt)
        line, desc, flags = classify_account(
            name, subs.get(name, ""), "US", form="1065"
        )
        if _is_declared(name, gp_names):
            _post(page1, "10", name, amt)  # guaranteed payments to partners
            continue
        if "separately_stated" in flags:  # charitable → K13a
            _post(schk, line, name, amt)
            continue
        if "nondeductible" in flags:
            nonded.append((name, amt, desc))
            continue
        if line == "21_meals":
            meals_total += amt
            continue
        _post(page1, line, name, amt)

    meals_factor, meals_cite = line_limitation("21_meals", "US")
    meals_ded = round(meals_total * meals_factor, 2)
    meals_disallowed = round(meals_total - meals_ded, 2)
    if meals_ded:
        _post(
            page1, "21", f"Meals ({meals_factor:.0%} of {fmt(meals_total)})", meals_ded
        )

    # Distributions (Sch K 19a) from the DECLARED equity accounts' GL activity.
    dist_names = set(ent.get("distribution_accounts") or [])
    distributions = 0.0
    dist_note = ""
    if dist_names:
        accts = (
            (await qb_query_all("SELECT * FROM Account MAXRESULTS 500"))
            .get("QueryResponse", {})
            .get("Account", [])
        )
        matched = [
            a
            for a in accts
            if a.get("Name") in dist_names
            or a.get("FullyQualifiedName", "") in dist_names
        ]
        if not matched:
            dist_note = (
                "⚠️ none of the declared distribution accounts were found in the "
                "chart — check the names in qb_allocation_profile."
            )
        for a in matched:
            net = await _gl_net_activity(a, start, end)
            if net is None:
                dist_note = (
                    f"⚠️ could not read the GL amount column for "
                    f"'{a.get('Name')}' — distributions incomplete."
                )
                continue
            distributions = round(distributions + -net, 2)
    else:
        dist_note = (
            "no distribution accounts declared — Sch K 19a needs them "
            "(qb_allocation_profile)."
        )

    catalog = _CATALOG_1065()
    total_income = round(
        page1.get("1a", {}).get("total", 0.0)
        - page1.get("1b", {}).get("total", 0.0)
        - page1.get("2", {}).get("total", 0.0)
        + page1.get("7", {}).get("total", 0.0),
        2,
    )
    deduction_lines = [ln for ln in page1 if ln not in ("1a", "1b", "2", "7")]
    total_deductions = round(sum(page1[ln]["total"] for ln in deduction_lines), 2)
    ordinary = round(total_income - total_deductions, 2)
    gp_total = page1.get("10", {}).get("total", 0.0)

    lines = [
        f"## Form 1065 Workpaper — {tax_year}",
        f"**Period:** {start} to {end} · entity declared partnership",
        "**Workpaper, not a filing** — book values arranged onto verified 1065 "
        "lines; depreciation is BOOK depreciation (reconcile tax depreciation via "
        "qb_depreciation_schedule / Form 4562 before filing).\n",
        "### Page 1 — Ordinary business income",
        f"  Line 1a — Gross receipts or sales: {fmt(page1.get('1a', {}).get('total', 0))}",
    ]
    if page1.get("1b", {}).get("total"):
        lines.append(f"  Line 1b — Returns and allowances: {fmt(page1['1b']['total'])}")
    if page1.get("2", {}).get("total"):
        lines.append(f"  Line 2 — Cost of goods sold: {fmt(page1['2']['total'])}")
    if page1.get("7", {}).get("total"):
        lines.append(f"  Line 7 — Other income (loss): {fmt(page1['7']['total'])}")
    lines.append(f"  **Line 8 — Total income: {fmt(total_income)}**")
    for ln in sorted(deduction_lines, key=lambda x: (len(x), x)):
        b = page1[ln]
        desc = catalog.get(ln, {}).get("desc", "Other deductions")
        lines.append(f"  Line {ln} — {desc}: {fmt(b['total'])}")
        for name, amt in b["accounts"]:
            lines.append(f"    - {name}: {fmt(amt)}")
    if gp_names and not page1.get("10"):
        lines.append(
            "  ℹ️ Line 10 (Guaranteed payments) is $0.00 — the declared accounts "
            "had no activity this year."
        )
    elif not gp_names:
        lines.append(
            "  ⚠️ No guaranteed-payment accounts declared — if partners receive "
            "guaranteed payments, declare the accounts with qb_allocation_profile "
            "(guaranteed_payment_accounts_json) so line 10 is right."
        )
    lines.append(f"  **Line 22 — Total deductions: {fmt(total_deductions)}**")
    lines.append(f"  **Line 23 — Ordinary business income (loss): {fmt(ordinary)}**\n")

    lines.append("### Schedule K — separately stated items")
    for ln in sorted(schk):
        desc = catalog.get(ln, {}).get("desc", ln)
        lines.append(f"  {desc}: {fmt(schk[ln]['total'])}")
        for name, amt in schk[ln]["accounts"]:
            lines.append(f"    - {name}: {fmt(amt)}")
    k5 = schk.get("K5", {}).get("total", 0.0)
    k6a = schk.get("K6a", {}).get("total", 0.0)
    k13a = schk.get("K13a", {}).get("total", 0.0)
    k18a = schk.get("K18a", {}).get("total", 0.0)
    k_income = round(k5 + k6a, 2)
    k18c = round(meals_disallowed + sum(a for _n, a, _d in nonded), 2)
    if meals_disallowed:
        lines.append(
            f"  Line 18c — Nondeductible: meals disallowed "
            f"({fmt(meals_disallowed)}, {meals_cite})"
        )
    for name, amt, desc in nonded:
        lines.append(f"  Line 18c — Nondeductible: {name} ({fmt(amt)}) — {desc}")
    lines.append(
        f"  Line 19a — Distributions: {fmt(distributions)}"
        + (f"  ({dist_note})" if dist_note else "")
    )

    book_income = round(
        sum(income_accounts.values())
        - sum(cogs_accounts.values())
        - sum(abs(v) for v in expense_accounts.values()),
        2,
    )
    m1_left = round(book_income + k18c - k18a, 2)
    m1_right = round(ordinary + k_income - k13a, 2)
    tie = abs(m1_left - m1_right) < 0.01
    lines += [
        "\n### Schedule M-1 — book→tax reconciliation",
        f"  Net income per books: {fmt(book_income)}",
        f"  + Nondeductible expenses (Sch K 18c): {fmt(k18c)}",
        f"  − Tax-exempt interest (Sch K 18a): {fmt(k18a)}",
        f"  = Income per return: {fmt(m1_left)}",
        f"  Return side (line 23 + K income − K charitable): {fmt(m1_right)}",
        (
            "  ✅ Ties out."
            if tie
            else f"  ⚠️ DOES NOT TIE — unreconciled {fmt(round(m1_left - m1_right, 2))}. "
            "Likely an unclassified account or a book/tax timing item; review before "
            "relying on any figure above."
        ),
    ]

    partners = ent.get("shareholders") or []
    if partners:
        lines.append("\n### K-1 summary (pro-rata, per declared ownership)")
        for s_ in partners:
            pct = float(s_.get("ownership_pct", 0))
            lines.append(
                f"  **{s_.get('name')} ({pct * 100:.2f}%)** — ordinary income "
                f"{fmt(round(ordinary * pct, 2))} · interest {fmt(round(k5 * pct, 2))} · "
                f"dividends {fmt(round(k6a * pct, 2))} · charitable "
                f"{fmt(round(k13a * pct, 2))} · nondeductible {fmt(round(k18c * pct, 2))}"
            )
        if gp_total:
            lines.append(
                f"  ℹ️ Guaranteed payments ({fmt(gp_total)}) are NOT allocated "
                "pro-rata — they follow the partnership agreement (each payment is "
                "income to the specific partner who received it). Allocate per the "
                "agreement, not ownership %."
            )
        if distributions:
            lines.append(
                f"  ℹ️ Distributions ({fmt(distributions)}) shown in total — "
                "allocate per actual amounts received, not ownership %."
            )
    else:
        lines.append(
            "\n### K-1 summary\n  ⚠️ No partners declared — declare them with "
            "qb_allocation_profile (shareholders_json) to get per-partner K-1 "
            "allocations."
        )

    lines.append("\n### Advisory")
    lines.append(
        "  - Partners are NOT employees: partner compensation belongs in "
        "guaranteed payments (line 10), never on W-2 payroll in line 9 — a common "
        "bookkeeping error worth checking."
    )
    lines.append(
        "  - For GENERAL partners, ordinary income + guaranteed payments are "
        "generally self-employment income (Schedule SE) — flag for each partner's "
        "preparer."
    )

    _audit_log(
        "1065_SUMMARY",
        f"year={tax_year} ordinary={fmt(ordinary)} m1_tie={'yes' if tie else 'NO'}",
    )
    return "\n".join(lines) + tax_data_footer(int(tax_year))


@mcp.tool(annotations={"readOnlyHint": True})
@require_region(
    "US", "Canadian payroll differs — hand T4/T4A summaries to your accountant."
)
async def qb_payroll_checklist(tax_year: str = "") -> str:
    """Payroll boundary checklist. AccountingQB does NOT run payroll or compute
    payroll taxes — this inspects the books for payroll signals (wages, payroll-
    tax liability accounts, 1099 contractors) and produces the checklist to hand
    your CPA / payroll provider: W-2 vs 1099 classification, 941/940 reconciliation,
    and year-end forms. tax_year: YYYY (default: current year)."""
    from datetime import date as _d

    if not tax_year:
        tax_year = str(_d.today().year)
    start, end = f"{tax_year}-01-01", f"{tax_year}-12-31"

    pl = await qb_request(
        "GET", "reports/ProfitAndLoss", params={"start_date": start, "end_date": end}
    )
    exp = _extract_pl_expense_accounts(pl)
    wage_accts = {
        n: v
        for n, v in exp.items()
        if _re.search(r"\b(wage|salar|payroll)", n, _re.IGNORECASE)
    }
    total_wages = sum(abs(v) for v in wage_accts.values())

    payroll_liabs = {}
    try:
        liabs = await qb_query(
            "SELECT * FROM Account WHERE AccountType IN ('Other Current Liability',"
            "'Long Term Liability') MAXRESULTS 100"
        )
        for a in liabs.get("QueryResponse", {}).get("Account", []):
            nm = a.get("Name", "")
            if _re.search(
                r"payroll|941|940|futa|suta|fica|withhold|employ", nm, _re.IGNORECASE
            ):
                payroll_liabs[nm] = float(a.get("CurrentBalance", 0) or 0)
    except Exception as e:
        logger.debug(f"payroll liability query failed: {e}")

    try:
        vres = await qb_query(
            "SELECT * FROM Vendor WHERE Vendor1099 = true MAXRESULTS 100"
        )
        contractors_1099 = len(vres.get("QueryResponse", {}).get("Vendor", []))
    except Exception:
        contractors_1099 = 0

    lines = [
        f"## Payroll Boundary Checklist — {tax_year}\n",
        "AccountingQB does **not** run payroll, compute payroll taxes, or file "
        "employment returns. Here's what your books show and what to hand your CPA "
        "or payroll provider.\n",
        "### What the books show",
    ]
    if wage_accts:
        lines.append(
            f"- **Wages/salaries booked:** {fmt(total_wages)} across "
            f"{len(wage_accts)} account(s) — indicates **W-2 employees**."
        )
        for n, v in sorted(wage_accts.items(), key=lambda x: -abs(x[1])):
            lines.append(f"  - {n}: {fmt(abs(v))}")
    else:
        lines.append(
            "- No wages/salary expense detected — likely no W-2 employees "
            "(a Schedule C owner's draws are **not** wages)."
        )
    if payroll_liabs:
        lines.append(
            f"- **Payroll-tax liability accounts:** {len(payroll_liabs)} "
            "(year-end balances should tie to filed 941/940)."
        )
        for n, v in payroll_liabs.items():
            lines.append(f"  - {n}: {fmt(v)}")
    lines.append(
        f"- **Contractors flagged for 1099:** {contractors_1099} "
        "(run qb_1099_contractor_report)."
    )

    lines.append("\n### Hand to your CPA / payroll provider")
    lines.append(
        "- [ ] W-2 vs 1099 classification confirmed for every worker "
        "(misclassification is the #1 payroll audit issue)"
    )
    if wage_accts:
        lines.append(
            "- [ ] Form 941 (quarterly) reconciles to booked wages + withholding"
        )
        lines.append("- [ ] Form 940 (FUTA, annual) filed")
        lines.append("- [ ] W-2 / W-3 issued to employees (due Jan 31)")
        lines.append("- [ ] Payroll-tax liability accounts cleared after each deposit")
    lines.append("- [ ] 1099-NEC issued to reportable contractors (due Jan 31)")
    lines.append("- [ ] State unemployment (SUTA) + withholding returns filed")

    lines.append(
        "\n*Boundary checklist, not payroll-tax advice. Use a payroll "
        "provider (Gusto, QuickBooks Payroll, ADP) or your CPA to compute "
        "and file employment taxes.*"
    )
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_bank_reconciliation(
    account_name: str,
    csv_data: str,
    start_date: str = "",
    end_date: str = "",
    tolerance_days: int = 4,
) -> str:
    """Reconcile a bank / credit-card statement against the books. QuickBooks
    Online's API does not expose cleared/reconciled status, so paste your
    statement as CSV (columns like Date, Description, Amount) and this produces
    the tie-out: matched, in-statement-not-in-books (missing entries to add), and
    in-books-not-in-statement (uncleared / outstanding). account_name: the QB
    account (for context). tolerance_days: date window for a match (default 4).
    Dates default to the statement's own range."""
    import csv as _csv
    import io as _io

    reader = _csv.reader(_io.StringIO(csv_data.strip()))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        return "No CSV rows found. Provide columns like Date, Description, Amount."
    hdr = [h.strip().lower() for h in rows[0]]

    def _col(*names):
        for i, h in enumerate(hdr):
            if any(n in h for n in names):
                return i
        return -1

    di, ai, ni = (
        _col("date"),
        _col("amount", "debit", "credit"),
        _col("desc", "memo", "payee", "name"),
    )
    body = rows[1:] if (di >= 0 or ai >= 0) else rows
    if di < 0:
        di = 0
    if ai < 0:
        ai = len(hdr) - 1

    def _num(x):
        x = x.strip().replace("$", "").replace(",", "")
        neg = x.startswith("(") and x.endswith(")")
        x = x.strip("()")
        try:
            v = float(x)
            return -v if neg else v
        except ValueError:
            return None

    bank = []
    for r in body:
        if len(r) <= max(di, ai):
            continue
        amt = _num(r[ai])
        if amt is None:
            continue
        bank.append(
            {
                "date": r[di].strip()[:10],
                "desc": (r[ni].strip() if 0 <= ni < len(r) else ""),
                "amount": amt,
            }
        )
    if not bank:
        return (
            "Could not parse amounts from the CSV — expected a numeric Amount "
            "column (Date, Description, Amount)."
        )

    dates = [b["date"] for b in bank if b["date"]]
    start = start_date or (min(dates) if dates else "")
    end = end_date or (max(dates) if dates else "")

    book = []
    for entity in (
        "Purchase",
        "BillPayment",
        "Deposit",
        "Payment",
        "SalesReceipt",
        "JournalEntry",
        # Transfer was missing: transfers already in the books were reported
        # as "missing from books", prompting duplicate entries (user-reported).
        # Note Transfer carries "Amount", not "TotalAmt".
        "Transfer",
    ):
        try:
            r = await qb_query_all(
                f"SELECT * FROM {entity} WHERE TxnDate >= '{start}' "
                f"AND TxnDate <= '{end}' MAXRESULTS 1000"
            )
            for t in r.get("QueryResponse", {}).get(entity, []):
                amt = float(t.get("TotalAmt", t.get("Amount", 0)) or 0)
                if amt == 0:
                    continue
                party = (
                    t.get("EntityRef")
                    or t.get("VendorRef")
                    or t.get("CustomerRef")
                    or {}
                ).get("name", "")
                if not party and entity == "Transfer":
                    frm = (t.get("FromAccountRef") or {}).get("name", "?")
                    to = (t.get("ToAccountRef") or {}).get("name", "?")
                    party = f"{frm} → {to}"
                book.append(
                    {
                        "date": (t.get("TxnDate", "") or "")[:10],
                        "amount": amt,
                        "party": party,
                        "type": entity,
                        "id": t.get("Id"),
                        "matched": False,
                    }
                )
        except Exception as e:
            logger.debug(f"{entity} query failed in bank rec: {e}")

    def _pd(x):
        try:
            return datetime.strptime((x or "")[:10], "%Y-%m-%d")
        except ValueError:
            return None

    matched, unmatched_bank = [], []
    for b in bank:
        bd, target = _pd(b["date"]), abs(b["amount"])
        hit = None
        for k in book:
            if k["matched"] or abs(abs(k["amount"]) - target) >= 0.01:
                continue
            kd = _pd(k["date"])
            if (bd and kd and abs((kd - bd).days) <= tolerance_days) or not (bd and kd):
                hit = k
                break
        if hit:
            hit["matched"] = True
            matched.append(b)
        else:
            unmatched_bank.append(b)
    unmatched_book = [k for k in book if not k["matched"]]

    lines = [
        f"## Bank Reconciliation — {account_name or 'account'} ({start} to {end})",
        f"*Statement lines: {len(bank)} · book transactions: {len(book)}*\n",
        f"- ✅ **Matched:** {len(matched)}",
        f"- 🔴 **In statement, not in books:** {len(unmatched_bank)} (missing entries to add)",
        f"- 🟡 **In books, not in statement:** {len(unmatched_book)} (uncleared / outstanding)\n",
    ]
    if unmatched_bank:
        lines.append("### 🔴 On the statement but not in QuickBooks")
        lines.append("| Date | Description | Amount |")
        lines.append("|---|---|---|")
        for b in unmatched_bank[:50]:
            lines.append(f"| {b['date']} | {b['desc'][:40]} | {fmt(b['amount'])} |")
    if unmatched_book:
        lines.append("\n### 🟡 In QuickBooks but not on the statement (uncleared)")
        lines.append("| Date | Party | Amount | Transaction |")
        lines.append("|---|---|---|---|")
        for k in unmatched_book[:50]:
            lines.append(
                f"| {k['date']} | {k['party'] or '—'} | {fmt(k['amount'])} "
                f"| {k['type']} #{k['id']} |"
            )
    lines.append(
        "\n*Matched by amount within the date tolerance — verify before "
        "clearing. QuickBooks Online's API does not expose cleared/"
        "reconciled status, which is why this reconciles against your "
        "statement CSV.*"
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Anomaly Detection
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_anomaly_detection(
    start_date: str, end_date: str, sensitivity: str = "medium"
) -> str:
    """Analyze transactions for anomalies and unusual patterns.
    Detects: unusually large transactions, duplicate payments, weekend/holiday activity,
    round-number payments, vendor concentration risk, and statistical outliers.
    sensitivity: low (flag only extreme), medium (balanced), high (flag more).
    start_date/end_date in YYYY-MM-DD format."""
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")
    sensitivity = _sanitize_input(sensitivity, "sensitivity")

    if sensitivity not in ("low", "medium", "high"):
        sensitivity = "medium"

    # Set z-score thresholds based on sensitivity
    z_thresholds = {"low": 3.0, "medium": 2.0, "high": 1.5}
    z_limit = z_thresholds[sensitivity]

    # Fetch all purchases
    purchase_result = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 1000"
    )
    purchases = purchase_result.get("QueryResponse", {}).get("Purchase", [])

    # Fetch bills
    bill_result = await qb_query_all(
        f"SELECT * FROM Bill WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 1000"
    )
    bills = bill_result.get("QueryResponse", {}).get("Bill", [])

    # Equity/owner account keywords — these are personal transfers (CC payments,
    # owner draws, personal expenses), NOT vendor payments. We exclude them from
    # round-number, outlier, and weekend checks to reduce false positives.
    EQUITY_KEYWORDS = {
        "owner investment",
        "owner draw",
        "personal expense",
        "personal healthcare",
        "opening balance equity",
        "federal estimated tax",
        "state tax",
        "owner retirement",
        "health insurance premium",
        "hsa contribution",
    }

    def _is_equity_txn(txn):
        """Check if a transaction is an owner/equity transfer (not a real vendor payment)."""
        acct = txn.get("account_category", "").lower()
        memo = txn.get("memo", "").lower()
        for kw in EQUITY_KEYWORDS:
            if kw in acct or kw in memo:
                return True
        # Also catch common CC payment memos from bank imports
        if "mobile payment" in memo and "thank you" in memo:
            return True
        if "online transfer" in memo and ("payment" in memo or "debit" in memo):
            return True
        return False

    # Combine into unified transaction list
    all_txns = []
    for p in purchases:
        # Extract expense category from line items for equity detection
        line_categories = []
        for line in p.get("Line", []):
            detail = line.get("AccountBasedExpenseLineDetail", {})
            acct_name = detail.get("AccountRef", {}).get("name", "")
            if acct_name:
                line_categories.append(acct_name)
        all_txns.append(
            {
                "type": "Purchase",
                "id": p.get("Id", "?"),
                "date": p.get("TxnDate", "?"),
                "amount": float(p.get("TotalAmt", 0)),
                "vendor": p.get("EntityRef", {}).get("name", "Unknown"),
                "memo": p.get("PrivateNote", p.get("Memo", "")),
                "account": p.get("AccountRef", {}).get("name", "?"),
                "account_category": ", ".join(line_categories),
                "is_equity": False,  # set below
            }
        )
    for b in bills:
        line_categories = []
        for line in b.get("Line", []):
            detail = line.get("AccountBasedExpenseLineDetail", {})
            acct_name = detail.get("AccountRef", {}).get("name", "")
            if acct_name:
                line_categories.append(acct_name)
        all_txns.append(
            {
                "type": "Bill",
                "id": b.get("Id", "?"),
                "date": b.get("TxnDate", "?"),
                "amount": float(b.get("TotalAmt", 0)),
                "vendor": b.get("VendorRef", {}).get("name", "Unknown"),
                "memo": b.get("PrivateNote", ""),
                "account": "",
                "account_category": ", ".join(line_categories),
                "is_equity": False,
            }
        )

    # Tag equity transactions
    for t in all_txns:
        t["is_equity"] = _is_equity_txn(t)

    if not all_txns:
        return "No transactions found in the date range."

    # Use only non-equity, business transactions for statistical baseline
    biz_txns = [t for t in all_txns if not t["is_equity"]]
    amounts = [t["amount"] for t in biz_txns if t["amount"] > 0]
    equity_count = sum(1 for t in all_txns if t["is_equity"])
    if not amounts:
        return "No non-zero transactions found."

    # Recurring/subscription vendors: automated billing (SaaS, usage-based) runs
    # on any day of the week and often repeats at identical amounts on adjacent
    # days, so flagging those as "weekend" or "duplicate" is pure noise. Treat a
    # vendor as recurring if it appears >=3 times in the period, or its expense
    # account looks like software/subscription/SaaS.
    from collections import Counter

    _vendor_freq = Counter(t["vendor"] for t in biz_txns if t["vendor"] != "Unknown")
    _saas_re = _re.compile(
        r"\b(software|subscription|saas|hosting|cloud|web services|app|dues)\b",
        _re.IGNORECASE,
    )
    recurring_vendors = {v for v, c in _vendor_freq.items() if c >= 3} | {
        t["vendor"]
        for t in biz_txns
        if t["vendor"] != "Unknown" and _saas_re.search(t.get("account_category", ""))
    }

    # Statistical analysis
    import statistics

    mean_amt = statistics.mean(amounts)
    stdev_amt = statistics.stdev(amounts) if len(amounts) > 1 else 0
    median_amt = statistics.median(amounts)

    anomalies = []

    # 1. Statistical outliers (z-score) — skip equity/owner transfers
    for t in biz_txns:
        if stdev_amt > 0 and t["amount"] > 0:
            z = (t["amount"] - mean_amt) / stdev_amt
            if z > z_limit:
                anomalies.append(
                    {
                        "category": "Statistical Outlier",
                        "severity": "HIGH" if z > 3 else "MEDIUM",
                        "detail": f"{t['type']} #{t['id']} on {t['date']}: {fmt(t['amount'])} to {t['vendor']} (z-score: {z:.1f})",
                        "txn": t,
                    }
                )

    # 2. Duplicate detection (same vendor + similar amount within 3 days)
    # Skip equity transactions — CC payment on credit card + bank debit are two
    # legs of the same transfer, not duplicates.

    non_equity_txns = [t for t in all_txns if not t["is_equity"]]
    sorted_txns = sorted(non_equity_txns, key=lambda x: (x["vendor"], x["date"]))
    for i in range(len(sorted_txns) - 1):
        a = sorted_txns[i]
        b = sorted_txns[i + 1]
        if (
            a["vendor"] == b["vendor"]
            and a["vendor"] != "Unknown"
            and a["vendor"] not in recurring_vendors
        ):
            try:
                date_a = datetime.strptime(a["date"], "%Y-%m-%d")
                date_b = datetime.strptime(b["date"], "%Y-%m-%d")
                day_diff = abs((date_b - date_a).days)
                amt_diff = abs(a["amount"] - b["amount"])
                # Same vendor + same amount + SAME DAY is the real double-charge
                # signature. Adjacent-day identical charges are normal usage-based
                # billing (Cursor/Windsurf), not duplicates.
                if day_diff == 0 and amt_diff < 0.01 and a["amount"] > 0:
                    anomalies.append(
                        {
                            "category": "Potential Duplicate",
                            "severity": "HIGH",
                            "detail": f"{a['vendor']}: {fmt(a['amount'])} on {a['date']} & {b['date']} ({a['type']} #{a['id']} & #{b['id']})",
                            "txn": a,
                        }
                    )
            except ValueError:
                pass

    # 3. Round-number payments — skip equity (CC payments are naturally round)
    for t in biz_txns:
        if t["amount"] >= 1000 and t["amount"] == round(t["amount"], -2):
            anomalies.append(
                {
                    "category": "Round Number",
                    "severity": "LOW",
                    "detail": f"{t['type']} #{t['id']}: {fmt(t['amount'])} to {t['vendor']} on {t['date']}",
                    "txn": t,
                }
            )

    # 4. Weekend transactions — skip equity (CC bills) and recurring/subscription
    # vendors (automated billing runs on weekends; flagging it is noise). Also
    # skip dates carrying MANY same-day entries: that's a bulk data-entry /
    # reclassification batch (all stamped one date), not real weekend spending —
    # flagging each is pure noise and drowns the real findings.
    from collections import Counter as _Counter

    _day_counts = _Counter(t["date"] for t in biz_txns)
    _BULK_DAY = 4
    _weekend_suppressed = 0
    for t in biz_txns:
        if t["vendor"] in recurring_vendors:
            continue
        try:
            d = datetime.strptime(t["date"], "%Y-%m-%d")
            if d.weekday() >= 5 and _day_counts.get(t["date"], 0) >= _BULK_DAY:
                _weekend_suppressed += 1
                continue
            if d.weekday() >= 5:  # Saturday=5, Sunday=6
                day_name = "Saturday" if d.weekday() == 5 else "Sunday"
                anomalies.append(
                    {
                        "category": "Weekend Transaction",
                        "severity": "LOW",
                        "detail": f"{t['type']} #{t['id']}: {fmt(t['amount'])} to {t['vendor']} on {t['date']} ({day_name})",
                        "txn": t,
                    }
                )
        except ValueError:
            pass

    # 5. Vendor concentration risk — use business txns only for accurate %
    vendor_totals = {}
    total_spend = sum(amounts) if amounts else 0
    for t in biz_txns:
        v = t["vendor"]
        vendor_totals[v] = vendor_totals.get(v, 0) + t["amount"]
    for v, total in vendor_totals.items():
        pct = (total / total_spend * 100) if total_spend > 0 else 0
        if pct > 30 and v != "Unknown":
            anomalies.append(
                {
                    "category": "Vendor Concentration",
                    "severity": "MEDIUM",
                    "detail": f"{v}: {fmt(total)} = {pct:.1f}% of total spend",
                    "txn": None,
                }
            )

    # Deduplicate
    seen = set()
    unique_anomalies = []
    for a in anomalies:
        key = a["detail"]
        if key not in seen:
            seen.add(key)
            unique_anomalies.append(a)

    # Sort by severity
    sev_order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    unique_anomalies.sort(key=lambda x: sev_order.get(x["severity"], 3))

    lines = [
        "## Transaction Anomaly Report",
        f"**Period:** {start_date} to {end_date}",
        f"**Total Transactions:** {len(all_txns)} ({equity_count} owner/equity transfers excluded from checks)",
        f"**Business Transactions Analyzed:** {len(biz_txns)}"
        + (
            f" · {_weekend_suppressed} weekend flags suppressed (bulk same-day "
            "data-entry batches, not real weekend activity)"
            if _weekend_suppressed
            else ""
        ),
        f"**Sensitivity:** {sensitivity} (z-score threshold: {z_limit})",
        f"**Anomalies Found:** {len(unique_anomalies)}\n",
        "### Statistics (business transactions only)",
        f"  Mean transaction: {fmt(mean_amt)}",
        f"  Median transaction: {fmt(median_amt)}",
        f"  Std deviation: {fmt(stdev_amt)}",
        f"  Total business spend: {fmt(total_spend)}\n",
    ]

    if not unique_anomalies:
        lines.append("✅ No anomalies detected at this sensitivity level.")
    else:
        # Group by category
        from collections import defaultdict

        by_cat = defaultdict(list)
        for a in unique_anomalies:
            by_cat[a["category"]].append(a)

        for cat, items in by_cat.items():
            lines.append(f"### {cat} ({len(items)})")
            for a in items:
                icon = (
                    "🔴"
                    if a["severity"] == "HIGH"
                    else "🟡" if a["severity"] == "MEDIUM" else "🟢"
                )
                lines.append(f"  {icon} [{a['severity']}] {a['detail']}")
            lines.append("")

    _audit_log(
        "ANOMALY_DETECTION",
        f"period={start_date}/{end_date} txns={len(all_txns)} anomalies={len(unique_anomalies)}",
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Credit Memo Management
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_credit_memos(
    start_date: str,
    end_date: str,
    customer_name: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List credit memos (customer credits/refunds) within a date range.
    Credit memos reduce what a customer owes. Optionally filter by customer_name.
    start_date/end_date in YYYY-MM-DD format."""
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    query = f"SELECT * FROM CreditMemo WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
    if customer_name:
        customer_name = _sanitize_input(customer_name, "customer_name")
        # Look up customer first
        cust_result = await qb_query(
            f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(customer_name)}%' MAXRESULTS 5"
        )
        customers = cust_result.get("QueryResponse", {}).get("Customer", [])
        if customers:
            cust_id = customers[0]["Id"]
            query += f" AND CustomerRef = '{cust_id}'"

    result = await qb_query_all(query)
    memos = result.get("QueryResponse", {}).get("CreditMemo", [])

    if not memos:
        return "No credit memos found in the date range."

    total = sum(float(cm.get("TotalAmt", 0)) for cm in memos)
    shown, cap = _page_window(memos, max_results, offset)
    lines = [f"## Credit Memos ({start_date} to {end_date})\n"]
    for cm in shown:
        cm_id = cm.get("Id", "?")
        date = cm.get("TxnDate", "?")
        cust = cm.get("CustomerRef", {}).get("name", "?")
        amount = float(cm.get("TotalAmt", 0))
        balance = float(cm.get("RemainingCredit", 0))
        memo = cm.get("PrivateNote", "")
        doc_num = cm.get("DocNumber", "")

        lines.append(f"**#{doc_num or cm_id}** | {date} | {cust}")
        lines.append(f"  Amount: {fmt(amount)} | Remaining: {fmt(balance)}")
        if memo:
            lines.append(f"  Memo: {memo[:80]}")
        lines.append("")

    lines.append(f"---\n**Total Credit Memos:** {fmt(total)} ({len(memos)} memos{cap})")
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_credit_memo(
    customer_name: str,
    line_items: str,
    date: str = "",
    memo: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
) -> str:
    """Create a credit memo for a customer. Reduces what the customer owes.
    customer_name: customer to credit. line_items: JSON string array
    [{\"description\": \"Returned item\", \"amount\": 50.00}].
    date: YYYY-MM-DD (defaults to today). memo: internal note.
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; per-line override via 'tax_code' key in line_items JSON; tax_inclusive=True when amounts already include tax.
    """
    customer_name = _sanitize_input(customer_name, "customer_name")
    import json as _json

    # Find customer
    cust_result = await qb_query(
        f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(customer_name)}%' MAXRESULTS 5"
    )
    customers = cust_result.get("QueryResponse", {}).get("Customer", [])
    if not customers:
        return f"Customer '{customer_name}' not found."
    if len(customers) > 1:
        names = ", ".join(f"{c['DisplayName']} (ID:{c['Id']})" for c in customers)
        return f"Multiple customers match: {names}. Be more specific."
    customer = customers[0]

    try:
        items = _json.loads(line_items)
    except _json.JSONDecodeError:
        return 'Invalid line_items JSON. Use format: [{"description": "...", "amount": 100}]'

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    cm_lines = []
    for item in items:
        amt = _validate_amount(float(item.get("amount", 0)), "line amount")
        line = {
            "Amount": amt,
            "Description": item.get("description", ""),
            "DetailType": "SalesItemLineDetail",
            "SalesItemLineDetail": {
                "ItemRef": {"value": "1", "name": "Services"},
            },
        }
        try:
            line_tax = await _line_tax_code_ref(item, region, tax_cache)
        except ValueError as e:
            return str(e)
        if line_tax:
            line["SalesItemLineDetail"]["TaxCodeRef"] = line_tax
        cm_lines.append(line)

    if (
        region != "US"
        and not default_tax_id
        and not any("TaxCodeRef" in l["SalesItemLineDetail"] for l in cm_lines)
    ):
        return _TAX_CODE_REQUIRED_MSG

    body = {
        "CustomerRef": {"value": customer["Id"]},
        "Line": cm_lines,
    }
    if date:
        body["TxnDate"] = _validate_date(date, "date")
    if memo:
        body["PrivateNote"] = memo
    _apply_global_tax(
        body, "Line", "SalesItemLineDetail", default_tax_id, tax_inclusive, region
    )

    result = await qb_request("POST", "creditmemo", json_body=body)
    cm = result.get("CreditMemo", {})

    _audit_log(
        "CREATE_CREDIT_MEMO",
        f"customer={customer['DisplayName']} amount={fmt(float(cm.get('TotalAmt', 0)))}",
    )
    return (
        f"✅ Credit memo created\n"
        f"  ID: {cm.get('Id')}\n"
        f"  Customer: {customer['DisplayName']}\n"
        f"  Amount: {fmt(float(cm.get('TotalAmt', 0)))}\n"
        f"  Date: {cm.get('TxnDate', 'today')}"
    )


# ===================================================================
# NEW: Vendor Credit Management
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_vendor_credits(
    start_date: str,
    end_date: str,
    vendor_name: str = "",
    max_results: int = 100,
    offset: int = 0,
) -> str:
    """List vendor credits within a date range. Vendor credits reduce what you owe a vendor.
    Optionally filter by vendor_name. start_date/end_date in YYYY-MM-DD format."""
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    query = f"SELECT * FROM VendorCredit WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}'"
    if vendor_name:
        vendor_name = _sanitize_input(vendor_name, "vendor_name")
        vend_result = await qb_query(
            f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 5"
        )
        vendors = vend_result.get("QueryResponse", {}).get("Vendor", [])
        if vendors:
            vend_id = vendors[0]["Id"]
            query += f" AND VendorRef = '{vend_id}'"

    result = await qb_query_all(query)
    credits = result.get("QueryResponse", {}).get("VendorCredit", [])

    if not credits:
        return "No vendor credits found in the date range."

    total = sum(float(vc.get("TotalAmt", 0)) for vc in credits)
    shown, cap = _page_window(credits, max_results, offset)
    lines = [f"## Vendor Credits ({start_date} to {end_date})\n"]
    for vc in shown:
        vc_id = vc.get("Id", "?")
        date = vc.get("TxnDate", "?")
        vend = vc.get("VendorRef", {}).get("name", "?")
        amount = float(vc.get("TotalAmt", 0))
        memo = vc.get("PrivateNote", "")

        lines.append(f"**#{vc_id}** | {date} | {vend} | {fmt(amount)}")
        if memo:
            lines.append(f"  Memo: {memo[:80]}")

        for line in vc.get("Line", []):
            acct = (
                line.get("AccountBasedExpenseLineDetail", {})
                .get("AccountRef", {})
                .get("name", "")
            )
            if acct:
                lines.append(f"  - {acct}: {fmt(float(line.get('Amount', 0)))}")
        lines.append("")

    lines.append(
        f"---\n**Total Vendor Credits:** {fmt(total)} ({len(credits)} credits{cap})"
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_vendor_credit(
    vendor_name: str,
    amount: float,
    account_name: str,
    date: str = "",
    description: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
) -> str:
    """Create a vendor credit. Reduces what you owe a vendor (e.g., refund, return, pricing adjustment).
    vendor_name: vendor issuing the credit. amount: credit amount.
    account_name: expense account to reduce. date: YYYY-MM-DD (defaults to today).
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; tax_inclusive=True when amount already includes tax.
    """
    vendor_name = _sanitize_input(vendor_name, "vendor_name")
    account_name = _sanitize_input(account_name, "account_name")
    amount = _validate_amount(amount, "amount")

    # Find vendor
    vend_result = await qb_query(
        f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 5"
    )
    vendors = vend_result.get("QueryResponse", {}).get("Vendor", [])
    if not vendors:
        return f"Vendor '{vendor_name}' not found."
    if len(vendors) > 1:
        names = ", ".join(f"{v['DisplayName']} (ID:{v['Id']})" for v in vendors)
        return f"Multiple vendors match: {names}. Be more specific."
    vendor = vendors[0]

    # Find account
    acct_result = await qb_query(
        f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(account_name)}%' MAXRESULTS 5"
    )
    accounts = acct_result.get("QueryResponse", {}).get("Account", [])
    if not accounts:
        return f"Account '{account_name}' not found."
    account = accounts[0]

    body = {
        "VendorRef": {"value": vendor["Id"]},
        "Line": [
            {
                "Amount": amount,
                "Description": description,
                "DetailType": "AccountBasedExpenseLineDetail",
                "AccountBasedExpenseLineDetail": {
                    "AccountRef": {"value": account["Id"], "name": account["Name"]},
                },
            }
        ],
    }
    if date:
        body["TxnDate"] = _validate_date(date, "date")

    region = (await _get_region())["region"]
    if region != "US":
        if not tax_code:
            return _TAX_CODE_REQUIRED_MSG
        try:
            tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)
        _apply_global_tax(
            body, "Line", "AccountBasedExpenseLineDetail", tax_id, tax_inclusive, region
        )

    result = await qb_request("POST", "vendorcredit", json_body=body)
    vc = result.get("VendorCredit", {})

    _audit_log(
        "CREATE_VENDOR_CREDIT", f"vendor={vendor['DisplayName']} amount={fmt(amount)}"
    )
    return (
        f"✅ Vendor credit created\n"
        f"  ID: {vc.get('Id')}\n"
        f"  Vendor: {vendor['DisplayName']}\n"
        f"  Amount: {fmt(amount)}\n"
        f"  Account: {account['Name']}\n"
        f"  Date: {vc.get('TxnDate', 'today')}"
    )


# ===================================================================
# NEW: Sales Tax Summary
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_sales_tax_summary(start_date: str = "", end_date: str = "") -> str:
    """Generate a sales tax summary report for a date range.
    Shows taxable sales, tax collected, tax rates, and liability by jurisdiction.
    Useful for state/local sales tax filing. Dates YYYY-MM-DD (default: current year-to-date).
    """
    start_date, end_date = _ytd_range(start_date, end_date)
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    # Canadian companies get return-ready GST34 numbers from qb_gst_hst_return;
    # this tool stays useful as the generic by-jurisdiction TxnTaxDetail view.
    ca_note = []
    if (await _get_region())["region"] == "CA":
        ca_note = [
            "*Canadian company detected — run qb_gst_hst_return for return-ready "
            "GST34 line numbers (101/103/106/109) and ITC restrictions. The "
            "breakdown below is the by-jurisdiction detail.*\n"
        ]

    # Get invoices and sales receipts with tax
    inv_result = await qb_query_all(
        f"SELECT * FROM Invoice WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    invoices = inv_result.get("QueryResponse", {}).get("Invoice", [])

    sr_result = await qb_query_all(
        f"SELECT * FROM SalesReceipt WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    sales_receipts = sr_result.get("QueryResponse", {}).get("SalesReceipt", [])

    # Customer cash refunds net back out of taxable sales and tax collected.
    refunds = []
    try:
        ref_result = await qb_query_all(
            f"SELECT * FROM RefundReceipt WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
        )
        refunds = ref_result.get("QueryResponse", {}).get("RefundReceipt", [])
    except Exception as e:
        logger.debug(f"RefundReceipt query failed: {e}")

    # Try to get the TaxAgency / TaxCode info
    tax_code_result = await qb_query("SELECT * FROM TaxCode MAXRESULTS 50")
    tax_codes = tax_code_result.get("QueryResponse", {}).get("TaxCode", [])

    tax_rate_result = await qb_query("SELECT * FROM TaxRate MAXRESULTS 50")
    tax_rates = tax_rate_result.get("QueryResponse", {}).get("TaxRate", [])

    # Build tax rate lookup
    rate_map = {}
    for tr in tax_rates:
        rate_map[tr.get("Id", "")] = {
            "name": tr.get("Name", "?"),
            "rate": float(tr.get("RateValue", 0)),
            "agency": tr.get("AgencyRef", {}).get("name", "?"),
        }

    total_taxable = 0.0
    total_tax = 0.0
    total_exempt = 0.0
    total_gross = 0.0
    tax_by_rate = {}

    for txn_list, sign in [(invoices, 1), (sales_receipts, 1), (refunds, -1)]:
        for txn in txn_list:
            total_amt = float(txn.get("TotalAmt", 0))
            tax_amt = float(txn.get("TxnTaxDetail", {}).get("TotalTax", 0))
            total_gross += total_amt * sign
            total_tax += tax_amt * sign

            if tax_amt > 0:
                total_taxable += (total_amt - tax_amt) * sign
            else:
                total_exempt += total_amt * sign

            # Parse tax detail lines
            tax_lines = txn.get("TxnTaxDetail", {}).get("TaxLine", [])
            for tl in tax_lines:
                detail = tl.get("TaxLineDetail", {})
                rate_id = detail.get("TaxRateRef", {}).get("value", "")
                tax_on = float(detail.get("NetAmountTaxable", 0))
                tax_charged = float(tl.get("Amount", 0))
                rate_info = rate_map.get(
                    rate_id, {"name": f"Rate#{rate_id}", "rate": 0, "agency": "?"}
                )

                key = rate_info["name"]
                if key not in tax_by_rate:
                    tax_by_rate[key] = {
                        "rate": rate_info["rate"],
                        "agency": rate_info["agency"],
                        "taxable_amount": 0.0,
                        "tax_collected": 0.0,
                    }
                tax_by_rate[key]["taxable_amount"] += tax_on * sign
                tax_by_rate[key]["tax_collected"] += tax_charged * sign

    lines = ca_note + [
        "## Sales Tax Summary",
        f"**Period:** {start_date} to {end_date}",
        f"**Invoices:** {len(invoices)} | **Sales Receipts:** {len(sales_receipts)}"
        + (f" | **Refunds (netted):** {len(refunds)}" if refunds else "")
        + "\n",
        "### Totals",
        f"  Gross Sales: {fmt(total_gross)}",
        f"  Taxable Sales: {fmt(total_taxable)}",
        f"  Tax-Exempt Sales: {fmt(total_exempt)}",
        f"  **Total Tax Collected: {fmt(total_tax)}**\n",
    ]

    if tax_by_rate:
        lines.append("### Tax Breakdown by Rate")
        for name, info in sorted(tax_by_rate.items()):
            lines.append(f"  **{name}** ({info['rate']}%) — Agency: {info['agency']}")
            lines.append(
                f"    Taxable: {fmt(info['taxable_amount'])} | Tax: {fmt(info['tax_collected'])}"
            )
            lines.append("")

    if tax_codes:
        lines.append(f"### Active Tax Codes ({len(tax_codes)})")
        for tc in tax_codes:
            active = "Active" if tc.get("Active") else "Inactive"
            taxable = "Taxable" if tc.get("Taxable") else "Non-Taxable"
            lines.append(f"  - {tc.get('Name', '?')} ({active}, {taxable})")

    lines.extend(
        [
            "\n---",
            "*Note: Verify totals against QB Sales Tax Liability report before filing.*",
            "*File frequency depends on your state registration.*",
        ]
    )

    _audit_log(
        "SALES_TAX_SUMMARY",
        f"period={start_date}/{end_date} tax_collected={fmt(total_tax)}",
    )
    return "\n".join(lines) + tax_data_footer()


# ===================================================================
# SALES TAX CODES & RATES — discovery (Canada / global tax editions)
# ===================================================================


async def _tax_agency_names() -> dict:
    """Map TaxAgency Id -> DisplayName (best effort; names are cosmetic)."""
    names = {}
    try:
        result = await qb_query_all("SELECT * FROM TaxAgency MAXRESULTS 1000")
        for ta in result.get("QueryResponse", {}).get("TaxAgency", []):
            names[str(ta.get("Id", ""))] = ta.get("DisplayName", "?")
    except Exception as e:
        logger.debug(f"TaxAgency lookup failed: {e}")
    return names


@mcp.tool(annotations={"readOnlyHint": True})
@require_region(
    "US", "Economic nexus is US-specific; Canadian GST/HST registration differs."
)
async def qb_sales_tax_nexus(year: str = "", approaching_pct: int = 80) -> str:
    """Screen for state sales-tax ECONOMIC NEXUS exposure and show sales-tax
    liability by state. Rolls up your sales by DESTINATION state (ship-to) and
    compares to each state's sourced post-Wayfair threshold. This is a screening
    reference, NOT a determination — confirm with the state and a tax professional
    before registering. year: YYYY (default: current). approaching_pct: warn at
    this % of a threshold (default 80)."""
    from datetime import date as _d

    if not year:
        year = str(_d.today().year)
    start, end = f"{year}-01-01", f"{year}-12-31"

    nexus = _tt.TABLES["US_SALES_TAX_NEXUS"]
    thresholds = nexus["values"]

    # Customer -> state fallback (used when a sale has no ship/bill address)
    cust_state = {}
    try:
        cres = await qb_query_all("SELECT * FROM Customer MAXRESULTS 1000")
        for c in cres.get("QueryResponse", {}).get("Customer", []):
            st = (c.get("ShipAddr") or c.get("BillAddr") or {}).get(
                "CountrySubDivisionCode", ""
            )
            if st:
                cust_state[c.get("Id", "")] = st.upper()
    except Exception as e:
        logger.debug(f"customer state map failed: {e}")

    by_state = {}  # state -> {sales, txns, tax}
    # Invoices + sales receipts add sales; RefundReceipts (customer cash refunds)
    # net back out, so a refunded sale doesn't push a state over its threshold or
    # overstate liability. A refund isn't a new sale, so it doesn't add to txns.
    for entity, sign in (("Invoice", 1), ("SalesReceipt", 1), ("RefundReceipt", -1)):
        try:
            r = await qb_query_all(
                f"SELECT * FROM {entity} WHERE TxnDate >= '{start}' "
                f"AND TxnDate <= '{end}' MAXRESULTS 1000"
            )
        except Exception as e:
            logger.debug(f"nexus {entity} query failed: {e}")
            continue
        for t in r.get("QueryResponse", {}).get(entity, []):
            st = (
                (t.get("ShipAddr") or {}).get("CountrySubDivisionCode")
                or (t.get("BillAddr") or {}).get("CountrySubDivisionCode")
                or cust_state.get((t.get("CustomerRef") or {}).get("value", ""), "")
            )
            st = (st or "").upper()
            if not st:
                continue
            d = by_state.setdefault(st, {"sales": 0.0, "txns": 0, "tax": 0.0})
            d["sales"] += float(t.get("TotalAmt", 0) or 0) * sign
            if sign > 0:
                d["txns"] += 1
            d["tax"] += (
                float((t.get("TxnTaxDetail") or {}).get("TotalTax", 0) or 0) * sign
            )

    if not by_state:
        return (
            f"No ship-to state found on invoices/sales receipts for {year}. "
            "Economic-nexus screening needs destination (ship-to or bill-to) "
            "states on your sales — add them in QuickBooks and re-run."
        )

    exposure, approaching, below, untracked = [], [], [], []
    for st, d in by_state.items():
        if st in _tt._NO_SALES_TAX_STATES:
            continue
        rule = thresholds.get(st)
        if not rule:
            untracked.append(st)
            continue
        sales_ok = d["sales"] >= rule["sales"]
        txn_ok = rule["txns"] is not None and d["txns"] >= rule["txns"]
        met = (
            (sales_ok and (rule["txns"] is None or txn_ok))
            if rule["basis"] == "and"
            else (sales_ok or txn_ok)
        )
        pct = (d["sales"] / rule["sales"] * 100) if rule["sales"] else 0
        rec = (st, d, rule, pct)
        if met:
            exposure.append(rec)
        elif pct >= approaching_pct or (
            rule["txns"] and d["txns"] >= rule["txns"] * approaching_pct / 100
        ):
            approaching.append(rec)
        else:
            below.append(rec)

    def _thr(rule):
        s = fmt(rule["sales"])
        return (
            f"{s} {rule['basis']} {rule['txns']} txns"
            if rule["txns"]
            else f"{s} (sales only)"
        )

    lines = [
        f"## Sales-Tax Economic-Nexus Screen — {year}",
        f"*Sales rolled up by ship-to state vs each state's post-Wayfair threshold. "
        f"A screening reference, **not** a determination. Thresholds verified "
        f"{nexus['verified']} ([source]({nexus['source_url']})).*\n",
    ]
    if exposure:
        lines.append(f"### 🔴 Likely nexus — over the threshold ({len(exposure)})")
        lines.append("| State | Your sales | Txns | Threshold |")
        lines.append("|---|---|---|---|")
        for st, d, rule, _ in sorted(exposure, key=lambda x: -x[1]["sales"]):
            lines.append(f"| {st} | {fmt(d['sales'])} | {d['txns']} | {_thr(rule)} |")
    if approaching:
        lines.append(
            f"\n### 🟡 Approaching (≥{approaching_pct}% of threshold) ({len(approaching)})"
        )
        lines.append("| State | Your sales | Txns | Threshold | % |")
        lines.append("|---|---|---|---|---|")
        for st, d, rule, pct in sorted(approaching, key=lambda x: -x[3]):
            lines.append(
                f"| {st} | {fmt(d['sales'])} | {d['txns']} | {_thr(rule)} | {pct:.0f}% |"
            )
    if below:
        lines.append(
            f"\n### 🟢 Below threshold ({len(below)}): "
            + ", ".join(
                f"{st} ({fmt(d['sales'])})"
                for st, d, _, _ in sorted(below, key=lambda x: -x[1]["sales"])
            )
        )
    if untracked:
        lines.append(
            f"\n### ⚠️ Not yet assessed ({len(untracked)}): "
            + ", ".join(sorted(untracked))
            + " — no verified threshold on file; check the state DOR."
        )

    total_tax = sum(d["tax"] for d in by_state.values())
    lines.append(f"\n### Sales tax collected (liability) — {fmt(total_tax)} total")
    tax_states = [(st, d) for st, d in by_state.items() if d["tax"] > 0]
    if tax_states:
        lines.append("| State | Tax collected | Sales |")
        lines.append("|---|---|---|")
        for st, d in sorted(tax_states, key=lambda x: -x[1]["tax"]):
            lines.append(f"| {st} | {fmt(d['tax'])} | {fmt(d['sales'])} |")
    lines.append(
        "\n*Tax collected is money you owe the state — verify each "
        "jurisdiction's filing frequency and due dates in the state portal "
        "(QuickBooks' API doesn't expose remittance/filed status). Run "
        "qb_sales_tax_summary for the by-agency breakdown.*"
    )
    lines.append(
        "\n*Nexus edges: marketplace-facilitated sales (Amazon/Etsy) "
        "usually don't count toward your own threshold; exempt/resale "
        "sales don't count; the measurement window (prior vs current "
        "calendar year) varies by state. This screen counts all ship-to "
        "sales (net of customer refunds) — a flag to investigate, not a "
        "final answer.*"
    )
    return "\n".join(lines) + tax_data_footer()


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_tax_codes() -> str:
    """List this company's sales tax codes: name, Id, combined sales rate, and agency.
    In Canada/global editions, pass a code's name (e.g. 'HST ON') as tax_code= to
    create tools (qb_create_invoice, qb_create_expense, qb_create_bill, ...)."""
    region_info = await _get_region()

    tc_result = await qb_query_all("SELECT * FROM TaxCode MAXRESULTS 1000")
    tax_codes = [
        tc
        for tc in tc_result.get("QueryResponse", {}).get("TaxCode", [])
        if tc.get("Active", True)
    ]
    if not tax_codes:
        return "No tax codes found for this company."

    tr_result = await qb_query_all("SELECT * FROM TaxRate MAXRESULTS 1000")
    tax_rates = tr_result.get("QueryResponse", {}).get("TaxRate", [])
    agency_names = await _tax_agency_names()

    rate_map = {}
    for tr in tax_rates:
        agency_ref = tr.get("AgencyRef") or {}
        rate_map[str(tr.get("Id", ""))] = {
            "rate": float(tr.get("RateValue", 0) or 0),
            "agency": agency_ref.get("name")
            or agency_names.get(str(agency_ref.get("value", "")), ""),
        }

    taxable, zero = [], []
    for tc in tax_codes:
        details = (tc.get("SalesTaxRateList") or {}).get("TaxRateDetail") or []
        combined = 0.0
        agencies = []
        for d in details:
            rid = str((d.get("TaxRateRef") or {}).get("value", ""))
            info = rate_map.get(rid)
            if info:
                combined += info["rate"]
                if info["agency"] and info["agency"] not in agencies:
                    agencies.append(info["agency"])
        entry = f"- **{tc.get('Name', '?')}** (Id {tc.get('Id', '?')}) — {combined:g}%"
        if agencies:
            entry += f" — Agency: {', '.join(agencies)}"
        (taxable if combined > 0 else zero).append(entry)

    lines = ["## Sales Tax Codes\n"]
    if region_info["region"] == "US":
        lines.append(
            "*This company uses US Automated Sales Tax — QuickBooks applies "
            "sales tax automatically; you normally don't need to pass tax_code.*\n"
        )
    elif region_info["region"] == "CA":
        prov_desc = _ca_regime_describe(region_info.get("subdivision", ""))
        if prov_desc:
            lines.append(
                f"*Detected province: {prov_desc} — codes whose combined rate "
                f"differs may be for other provinces or out of date.*\n"
            )
    if taxable:
        lines.append("### Taxable")
        lines.extend(taxable)
    if zero:
        lines.append("\n### Zero-rated / Exempt (0%)")
        lines.extend(zero)
    lines.append(
        '\n*Hint: pass tax_code="<Name>" (e.g. tax_code="HST ON") to create '
        "tools like qb_create_invoice, qb_create_expense, or qb_create_bill to "
        "apply a code to every line; JSON line_items also accept a per-line "
        '"tax_code" key.*'
    )
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_tax_rates() -> str:
    """List this company's individual sales tax rates (rate % and tax agency).
    Tax codes (see qb_list_tax_codes) combine one or more of these rates."""
    tr_result = await qb_query_all("SELECT * FROM TaxRate MAXRESULTS 1000")
    tax_rates = tr_result.get("QueryResponse", {}).get("TaxRate", [])
    if not tax_rates:
        return "No tax rates found for this company."

    agency_names = await _tax_agency_names()

    lines = ["## Sales Tax Rates\n"]
    for tr in sorted(tax_rates, key=lambda r: r.get("Name", "")):
        agency_ref = tr.get("AgencyRef") or {}
        agency = agency_ref.get("name") or agency_names.get(
            str(agency_ref.get("value", "")), ""
        )
        entry = (
            f"- **{tr.get('Name', '?')}** (Id {tr.get('Id', '?')}): "
            f"{float(tr.get('RateValue', 0) or 0):g}%"
        )
        if agency:
            entry += f" — {agency}"
        lines.append(entry)
    return "\n".join(lines)


# ===================================================================
# NEW: Multi-Period Cash Flow Forecast
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_cash_flow_forecast(months_forward: int = 6, base_months: int = 6) -> str:
    """Forecast future cash flow based on historical patterns.
    Analyzes the last base_months of income/expenses and projects months_forward.
    Shows projected monthly cash balance, burn rate trends, and runway.
    months_forward: how many months to project (1-24).
    base_months: historical months to base projections on (3-12)."""
    months_forward = max(1, min(24, months_forward))
    base_months = max(3, min(12, base_months))

    from collections import defaultdict
    from datetime import timedelta

    today = datetime.now()
    start = (today - timedelta(days=base_months * 30)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")

    # Get P&L by month for base period
    params = {"start_date": start, "end_date": end, "summarize_by": "Month"}
    result = await qb_request("GET", "reports/ProfitAndLoss", params=params)

    # Parse the report
    rows = result.get("Rows", {}).get("Row", [])
    columns = result.get("Columns", {}).get("Column", [])
    month_labels = [
        c.get("ColTitle", "") for c in columns if c.get("ColTitle", "") != ""
    ]

    # Extract income and expense totals per month.
    # P&L by month may have separate "Income" and "Other Income" sections
    # (and "Expenses" / "Other Expenses"), so we accumulate into dicts
    # keyed by column index, then convert to lists at the end.
    # We ignore summary rows like "Net Income", "Gross Profit", etc.
    income_by_month = defaultdict(float)
    expense_by_month = defaultdict(float)
    num_month_cols = len(month_labels)

    for row in rows:
        if row.get("type") != "Section":
            continue
        header = row.get("Header", {})
        group = (
            header.get("ColData", [{}])[0].get("value", "")
            if header.get("ColData")
            else ""
        )
        group_lower = group.lower().strip()

        is_income = group_lower in ("income", "other income")
        is_expense = group_lower in ("expenses", "other expenses")
        if not is_income and not is_expense:
            continue

        summary = row.get("Summary", {}).get("ColData", [])
        if not summary:
            continue

        # Summary ColData has one entry per month column plus a "Total" column.
        # The first element is the label (e.g. "Total Income"), so skip it.
        numeric_cols = summary[1:] if len(summary) > num_month_cols else summary
        for idx, col in enumerate(numeric_cols):
            val_str = col.get("value", "0").replace(",", "")
            try:
                val = float(val_str)
            except ValueError:
                continue
            if is_income:
                income_by_month[idx] += val
            else:
                expense_by_month[idx] += abs(val)

    monthly_income = (
        [income_by_month[i] for i in sorted(income_by_month)] if income_by_month else []
    )
    monthly_expenses = (
        [expense_by_month[i] for i in sorted(expense_by_month)]
        if expense_by_month
        else []
    )

    # Fallback: use P&L total approach
    if not monthly_income and not monthly_expenses:
        pl_params = {"start_date": start, "end_date": end, "summarize_by": "Total"}
        pl_result = await qb_request("GET", "reports/ProfitAndLoss", params=pl_params)
        pl_rows = pl_result.get("Rows", {}).get("Row", [])
        total_income = 0.0
        total_expenses = 0.0
        for row in pl_rows:
            row_data = row.get("Summary", {}).get("ColData", [])
            if row_data:
                label = row.get("Header", {}).get("ColData", [{}])[0].get("value", "")
                val_str = (
                    row_data[-1].get("value", "0").replace(",", "") if row_data else "0"
                )
                try:
                    val = float(val_str)
                except ValueError:
                    val = 0
                label_lower = label.lower().strip()
                # Only match actual revenue/expense buckets, not "Net Income" etc.
                if label_lower in ("income", "other income"):
                    total_income += val
                elif label_lower in ("expenses", "other expenses"):
                    total_expenses += abs(val)
        avg_income = total_income / base_months
        avg_expenses = total_expenses / base_months
    else:
        import statistics

        avg_income = statistics.mean(monthly_income) if monthly_income else 0
        avg_expenses = statistics.mean(monthly_expenses) if monthly_expenses else 0

    # Get current cash position
    accts_result = await qb_query(
        "SELECT * FROM Account WHERE AccountType = 'Bank' MAXRESULTS 20"
    )
    bank_accounts = accts_result.get("QueryResponse", {}).get("Account", [])
    current_cash = sum(float(a.get("CurrentBalance", 0)) for a in bank_accounts)

    # Project forward
    lines = [
        "## Cash Flow Forecast",
        f"**Based on:** Last {base_months} months of data",
        f"**Projecting:** {months_forward} months forward\n",
        "### Current Position",
        f"  Cash on hand: {fmt(current_cash)}",
        f"  Avg monthly income: {fmt(avg_income)}",
        f"  Avg monthly expenses: {fmt(avg_expenses)}",
        f"  Net monthly: {fmt(avg_income - avg_expenses)}\n",
        "### Monthly Projections",
        f"{'Month':<15} {'Income':>12} {'Expenses':>12} {'Net':>12} {'Balance':>14}",
        f"{'-'*65}",
    ]

    balance = current_cash
    months_to_zero = None

    for m in range(1, months_forward + 1):
        future_date = today + timedelta(days=m * 30)
        month_label = future_date.strftime("%b %Y")
        net = avg_income - avg_expenses
        balance += net

        lines.append(
            f"{month_label:<15} {fmt(avg_income):>12} {fmt(avg_expenses):>12} {fmt(net):>12} {fmt(balance):>14}"
        )
        if balance <= 0 and months_to_zero is None:
            months_to_zero = m

    lines.extend(
        [
            "",
            "### Runway Analysis",
        ]
    )

    if avg_expenses > avg_income and avg_expenses > 0:
        burn = avg_expenses - avg_income
        lines.append(f"  ⚠️ **Burn rate:** {fmt(burn)}/month")
        if current_cash > 0:
            runway_months = current_cash / burn
            lines.append(f"  **Runway:** {runway_months:.1f} months")
            if runway_months < 6:
                lines.append("  🔴 **CRITICAL:** Less than 6 months of runway")
            elif runway_months < 12:
                lines.append("  🟡 **CAUTION:** Less than 12 months of runway")
        else:
            lines.append(
                f"  🔴 **No runway** — cash balance is {fmt(current_cash)} "
                f"(zero or negative) while burning {fmt(burn)}/month."
            )
    elif avg_income > avg_expenses:
        lines.append(
            f"  ✅ **Positive cash flow:** {fmt(avg_income - avg_expenses)}/month"
        )
        lines.append("  Cash position growing — no runway concerns")
    else:
        lines.append("  Break-even: income ≈ expenses")

    lines.append("\n*Forecast assumes constant rates. Actual results will vary.*")

    _audit_log(
        "CASH_FLOW_FORECAST",
        f"months={months_forward} cash={fmt(current_cash)} net={fmt(avg_income - avg_expenses)}",
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Profit Margin by Customer/Item
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_profit_margin_analysis(
    start_date: str, end_date: str, group_by: str = "customer"
) -> str:
    """Analyze profit margins by customer or item/product.
    Shows revenue, COGS (if tracked), and margin for each customer or item.
    group_by: 'customer' or 'item'. start_date/end_date in YYYY-MM-DD."""
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")
    group_by = _sanitize_input(group_by, "group_by").lower()

    if group_by not in ("customer", "item"):
        return "group_by must be 'customer' or 'item'."

    # Get invoices and sales receipts
    inv_result = await qb_query_all(
        f"SELECT * FROM Invoice WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    invoices = inv_result.get("QueryResponse", {}).get("Invoice", [])

    sr_result = await qb_query_all(
        f"SELECT * FROM SalesReceipt WHERE TxnDate >= '{start_date}' AND TxnDate <= '{end_date}' MAXRESULTS 500"
    )
    sales_receipts = sr_result.get("QueryResponse", {}).get("SalesReceipt", [])

    from collections import defaultdict

    groups = defaultdict(lambda: {"revenue": 0.0, "cogs": 0.0, "count": 0})

    for txn_list in [invoices, sales_receipts]:
        for txn in txn_list:
            if group_by == "customer":
                key = txn.get("CustomerRef", {}).get("name", "Unknown")
                groups[key]["revenue"] += float(txn.get("TotalAmt", 0))
                groups[key]["count"] += 1
            else:
                for line in txn.get("Line", []):
                    detail = line.get("SalesItemLineDetail", {})
                    item_name = detail.get("ItemRef", {}).get("name", "")
                    if item_name:
                        amt = float(line.get("Amount", 0))
                        groups[item_name]["revenue"] += amt
                        groups[item_name]["count"] += 1

    # Try to get COGS from P&L
    params = {"start_date": start_date, "end_date": end_date, "summarize_by": "Total"}
    pl_result = await qb_request("GET", "reports/ProfitAndLoss", params=params)
    pl_rows = pl_result.get("Rows", {}).get("Row", [])

    total_cogs = 0.0
    total_revenue = 0.0
    for row in pl_rows:
        header = row.get("Header", {}).get("ColData", [{}])[0].get("value", "")
        summary = row.get("Summary", {}).get("ColData", [])
        if summary:
            val_str = summary[-1].get("value", "0").replace(",", "")
            try:
                val = float(val_str)
            except ValueError:
                val = 0
            if "cost of goods" in header.lower():
                total_cogs = abs(val)
            elif "income" in header.lower() and "other" not in header.lower():
                total_revenue = val

    # Distribute COGS proportionally if we have it
    if total_cogs > 0 and total_revenue > 0:
        for key, data in groups.items():
            proportion = data["revenue"] / total_revenue if total_revenue > 0 else 0
            data["cogs"] = total_cogs * proportion

    # Sort by revenue
    sorted_groups = sorted(groups.items(), key=lambda x: x[1]["revenue"], reverse=True)

    lines = [
        f"## Profit Margin Analysis by {group_by.title()}",
        f"**Period:** {start_date} to {end_date}",
        f"**{group_by.title()}s:** {len(sorted_groups)}\n",
    ]

    if total_cogs > 0:
        lines.append(
            f"*COGS distributed proportionally to revenue (total COGS: {fmt(total_cogs)})*\n"
        )
    else:
        lines.append("*No COGS tracked — margins show gross revenue only*\n")

    lines.append(
        f"{'Name':<30} {'Revenue':>12} {'COGS':>12} {'Margin':>12} {'%':>8} {'Txns':>6}"
    )
    lines.append(f"{'-'*80}")

    grand_revenue = 0.0
    grand_cogs = 0.0
    for name, data in sorted_groups:
        rev = data["revenue"]
        cogs = data["cogs"]
        margin = rev - cogs
        pct = (margin / rev * 100) if rev > 0 else 0
        grand_revenue += rev
        grand_cogs += cogs

        display_name = name[:28] if len(name) > 28 else name
        lines.append(
            f"{display_name:<30} {fmt(rev):>12} {fmt(cogs):>12} {fmt(margin):>12} {pct:>7.1f}% {data['count']:>6}"
        )

    grand_margin = grand_revenue - grand_cogs
    grand_pct = (grand_margin / grand_revenue * 100) if grand_revenue > 0 else 0
    lines.extend(
        [
            f"{'-'*80}",
            f"{'TOTAL':<30} {fmt(grand_revenue):>12} {fmt(grand_cogs):>12} {fmt(grand_margin):>12} {grand_pct:>7.1f}%",
        ]
    )

    _audit_log(
        "PROFIT_MARGIN",
        f"group={group_by} period={start_date}/{end_date} revenue={fmt(grand_revenue)}",
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Budget vs Actual
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_budget_vs_actual(fiscal_year: str = "2025") -> str:
    """Compare budgeted amounts vs actual spending for a fiscal year.
    Requires budgets to be set up in QuickBooks. Shows variance by account
    and highlights over/under-budget items. fiscal_year in YYYY format."""
    start = f"{fiscal_year}-01-01"
    end = f"{fiscal_year}-12-31"

    # Try to get budgets
    budget_result = await qb_query("SELECT * FROM Budget MAXRESULTS 10")
    budgets = budget_result.get("QueryResponse", {}).get("Budget", [])

    if not budgets:
        return (
            f"No budgets found in QuickBooks.\n\n"
            f"To use this tool, create a budget in QuickBooks:\n"
            f"  1. Go to Settings > Budgeting\n"
            f"  2. Create a budget for fiscal year {fiscal_year}\n"
            f"  3. Enter budget amounts by account/month\n"
            f"  4. Run this tool again"
        )

    # Get Budget Summary report
    budget_params = {"start_date": start, "end_date": end, "summarize_by": "Total"}
    try:
        bva_result = await qb_request(
            "GET", "reports/BudgetVsActual", params=budget_params
        )
    except Exception:
        # Fall back to manual comparison
        bva_result = None

    if bva_result and bva_result.get("Rows"):
        # Parse the QB Budget vs Actual report
        rows = bva_result.get("Rows", {}).get("Row", [])
        lines = [
            f"## Budget vs Actual — {fiscal_year}",
            f"**Period:** {start} to {end}\n",
        ]
        _parse_report_rows(rows, lines)
        _audit_log("BUDGET_VS_ACTUAL", f"year={fiscal_year}")
        return "\n".join(lines)

    # Manual fallback: compare budget entity to P&L
    budget = budgets[0]
    budget_lines_data = budget.get("BudgetDetail", [])

    from collections import defaultdict

    budget_by_acct = defaultdict(float)
    for bd in budget_lines_data:
        acct_name = bd.get("AccountRef", {}).get("name", "?")
        amount = float(bd.get("Amount", 0))
        budget_by_acct[acct_name] += amount

    # Get actual account balances
    actual_by_acct = {}
    accts_result = await qb_query_all("SELECT * FROM Account MAXRESULTS 200")
    for a in accts_result.get("QueryResponse", {}).get("Account", []):
        actual_by_acct[a["Name"]] = float(a.get("CurrentBalance", 0))

    lines = [
        f"## Budget vs Actual — {fiscal_year}",
        f"**Budget:** {budget.get('Name', 'Default')}",
        f"**Period:** {start} to {end}\n",
        f"{'Account':<35} {'Budget':>12} {'Actual':>12} {'Variance':>12} {'%':>8}",
        f"{'-'*80}",
    ]

    total_budget = 0.0
    total_actual = 0.0
    over_budget = []

    for acct, budg_amt in sorted(budget_by_acct.items()):
        act_amt = abs(actual_by_acct.get(acct, 0))
        variance = budg_amt - act_amt
        pct = (act_amt / budg_amt * 100) if budg_amt > 0 else 0
        total_budget += budg_amt
        total_actual += act_amt

        flag = " ⚠️" if act_amt > budg_amt * 1.1 else ""
        if act_amt > budg_amt * 1.1:
            over_budget.append((acct, budg_amt, act_amt, variance))

        display_name = acct[:33] if len(acct) > 33 else acct
        lines.append(
            f"{display_name:<35} {fmt(budg_amt):>12} {fmt(act_amt):>12} {fmt(variance):>12} {pct:>7.1f}%{flag}"
        )

    total_variance = total_budget - total_actual
    lines.extend(
        [
            f"{'-'*80}",
            f"{'TOTAL':<35} {fmt(total_budget):>12} {fmt(total_actual):>12} {fmt(total_variance):>12}",
        ]
    )

    if over_budget:
        lines.append(f"\n### ⚠️ Over Budget ({len(over_budget)} accounts)")
        for acct, b, a, v in over_budget:
            lines.append(
                f"  - {acct}: {fmt(a)} actual vs {fmt(b)} budget ({fmt(abs(v))} over)"
            )

    _audit_log(
        "BUDGET_VS_ACTUAL",
        f"year={fiscal_year} budget={fmt(total_budget)} actual={fmt(total_actual)}",
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Estimate to Invoice Conversion
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_list_estimates(
    start_date: str = "",
    end_date: str = "",
    customer_name: str = "",
    status: str = "",
    max_results: int = 50,
    offset: int = 0,
) -> str:
    """List estimates/quotes. Optionally filter by date range, customer, or status.
    status: Pending, Accepted, Closed, Rejected (leave empty for all).
    start_date/end_date in YYYY-MM-DD format."""
    query = "SELECT * FROM Estimate"
    conditions = []

    if start_date:
        start_date = _validate_date(start_date, "start_date")
        conditions.append(f"TxnDate >= '{start_date}'")
    if end_date:
        end_date = _validate_date(end_date, "end_date")
        conditions.append(f"TxnDate <= '{end_date}'")

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    result = await qb_query_all(query)
    estimates = result.get("QueryResponse", {}).get("Estimate", [])

    if not estimates:
        return "No estimates found."

    # Filter by customer and status in-memory (QB query limitations)
    if customer_name:
        customer_name = _sanitize_input(customer_name, "customer_name").lower()
        estimates = [
            e
            for e in estimates
            if customer_name in e.get("CustomerRef", {}).get("name", "").lower()
        ]
    if status:
        status = _sanitize_input(status, "status")
        estimates = [
            e for e in estimates if e.get("TxnStatus", "").lower() == status.lower()
        ]

    total = sum(float(e.get("TotalAmt", 0)) for e in estimates)
    shown, cap = _page_window(estimates, max_results, offset)
    lines = [f"## Estimates ({len(estimates)} found{cap})\n"]
    for est in shown:
        est_id = est.get("Id", "?")
        date = est.get("TxnDate", "?")
        cust = est.get("CustomerRef", {}).get("name", "?")
        amount = float(est.get("TotalAmt", 0))
        est_status = est.get("TxnStatus", "?")
        doc_num = est.get("DocNumber", "")
        expiry = est.get("ExpirationDate", "")

        lines.append(
            f"**#{doc_num or est_id}** | {date} | {cust} | {fmt(amount)} | {est_status}"
        )
        if expiry:
            lines.append(f"  Expires: {expiry}")
        line_count = len(
            [
                l
                for l in est.get("Line", [])
                if l.get("DetailType") != "SubTotalLineDetail"
            ]
        )
        lines.append(f"  Line items: {line_count}")
        lines.append("")

    lines.append(f"---\n**Total:** {fmt(total)}")
    lines.append(
        "\nUse qb_convert_estimate_to_invoice to convert an accepted estimate."
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_convert_estimate_to_invoice(estimate_id: str) -> str:
    """Convert an estimate/quote into an invoice. Copies all line items, customer,
    and details from the estimate. estimate_id: the estimate's ID."""
    estimate_id = _sanitize_input(estimate_id, "estimate_id")

    # Read the estimate
    est_data = await qb_read("Estimate", estimate_id)
    estimate = est_data.get("Estimate", {})
    if not estimate:
        return f"Estimate #{estimate_id} not found."

    customer_ref = estimate.get("CustomerRef", {})
    if not customer_ref:
        return "Estimate has no customer reference."

    # Build invoice from estimate lines
    invoice_lines = []
    for line in estimate.get("Line", []):
        detail_type = line.get("DetailType", "")
        if detail_type == "SubTotalLineDetail":
            continue
        invoice_lines.append(
            {
                "Amount": line.get("Amount", 0),
                "Description": line.get("Description", ""),
                "DetailType": detail_type,
            }
        )
        # Copy the detail object
        if detail_type == "SalesItemLineDetail":
            invoice_lines[-1]["SalesItemLineDetail"] = line.get(
                "SalesItemLineDetail", {}
            )
        elif detail_type == "GroupLineDetail":
            invoice_lines[-1]["GroupLineDetail"] = line.get("GroupLineDetail", {})

    body = {
        "CustomerRef": customer_ref,
        "Line": invoice_lines,
        "PrivateNote": f"Converted from Estimate #{estimate.get('DocNumber', estimate_id)}",
    }

    # Copy optional fields
    if estimate.get("BillEmail"):
        body["BillEmail"] = estimate["BillEmail"]
    if estimate.get("ShipAddr"):
        body["ShipAddr"] = estimate["ShipAddr"]
    if estimate.get("BillAddr"):
        body["BillAddr"] = estimate["BillAddr"]

    result = await qb_request("POST", "invoice", json_body=body)
    invoice = result.get("Invoice", {})

    _audit_log(
        "ESTIMATE_TO_INVOICE", f"estimate={estimate_id} invoice={invoice.get('Id')}"
    )

    return (
        f"✅ Invoice created from Estimate #{estimate.get('DocNumber', estimate_id)}\n"
        f"  Invoice ID: {invoice.get('Id')}\n"
        f"  Invoice #: {invoice.get('DocNumber', 'auto')}\n"
        f"  Customer: {customer_ref.get('name', '?')}\n"
        f"  Amount: {fmt(float(invoice.get('TotalAmt', 0)))}\n"
        f"  Date: {invoice.get('TxnDate', 'today')}\n\n"
        f"*The original estimate remains unchanged. Update its status manually if needed.*"
    )


# ===================================================================
# BOOKS HEALTH AUDIT
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_books_health_audit(tax_year: str = "2025") -> str:
    """Run a comprehensive health audit on your QuickBooks books.
    Checks for: unknown vendors, uncategorized transactions, potential duplicates,
    undeposited funds, open invoices/bills, equity account cleanup, and more.
    Returns a scored report (0-100) with actionable items for your accountant.
    tax_year: YYYY format."""
    start = f"{tax_year}-01-01"
    end = f"{tax_year}-12-31"
    issues = []
    warnings = []
    passed = []
    score = 100  # start perfect, deduct for issues

    # --- 1. Unknown/missing vendor transactions (split active vs deleted accounts) ---
    purchases = (
        (
            await qb_query_all(
                f"SELECT * FROM Purchase WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
            )
        )
        .get("QueryResponse", {})
        .get("Purchase", [])
    )

    # Build active account lookup
    all_accounts_raw = (
        (await qb_query_all("SELECT Id, Name, Active FROM Account MAXRESULTS 500"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    active_account_ids = {a["Id"] for a in all_accounts_raw if a.get("Active", True)}

    active_unknown = []
    deleted_unknown = []
    for p in purchases:
        vendor = p.get("EntityRef", {}).get("name", "")
        if not vendor or vendor.lower() in ("unknown", ""):
            txn_info = {
                "id": p.get("Id"),
                "date": p.get("TxnDate"),
                "amount": float(p.get("TotalAmt", 0)),
                "memo": (p.get("PrivateNote", "") or p.get("Memo", "") or "")[:60],
                "account": p.get("AccountRef", {}).get("name", "?"),
            }
            acct_id = p.get("AccountRef", {}).get("value", "")
            if acct_id in active_account_ids:
                active_unknown.append(txn_info)
            else:
                deleted_unknown.append(txn_info)

    if active_unknown:
        deduction = min(25, len(active_unknown) // 10 + 5)
        score -= deduction
        issues.append(
            f"🔴 **{len(active_unknown)} transactions with unknown vendors (active accounts)**\n"
            f"   These need vendor names assigned for proper 1099 tracking and expense reporting.\n"
            f"   Largest: {fmt(max(t['amount'] for t in active_unknown))} | "
            f"Total: {fmt(sum(t['amount'] for t in active_unknown))}\n"
            f"   → Use `qb_unknown_vendor_report` then `qb_bulk_update_vendor` to fix."
        )
    else:
        passed.append("✅ All active-account transactions have vendor names assigned")

    if deleted_unknown:
        # Don't penalize score for deleted-account issues — they can't be fixed
        warnings.append(
            f"🟡 **{len(deleted_unknown)} unknown-vendor transactions on deleted/inactive accounts**\n"
            f"   These cannot be updated via API (QB limitation). Total: {fmt(sum(t['amount'] for t in deleted_unknown))}\n"
            f"   Your accountant can safely ignore these."
        )

    # --- 2. Uncategorized transactions ---
    all_accounts = (
        (await qb_query_all("SELECT * FROM Account MAXRESULTS 200"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    # Merge with raw account data if needed
    if not all_accounts:
        all_accounts = all_accounts_raw

    uncat_accounts = [
        a for a in all_accounts if "uncategorized" in a.get("Name", "").lower()
    ]
    uncat_with_balance = [
        a for a in uncat_accounts if abs(float(a.get("CurrentBalance", 0))) > 0.01
    ]

    if uncat_with_balance:
        total_uncat = sum(
            abs(float(a.get("CurrentBalance", 0))) for a in uncat_with_balance
        )
        score -= min(20, int(total_uncat / 500) + 5)
        issues.append(
            f"🔴 **{len(uncat_with_balance)} uncategorized accounts with balances** "
            f"(total: {fmt(total_uncat)})\n"
            + "\n".join(
                f"   • {a['Name']}: {fmt(abs(float(a.get('CurrentBalance', 0))))}"
                for a in uncat_with_balance
            )
            + "\n   → Use `qb_uncategorized_transactions` then `qb_reclassify_transaction` to fix."
        )
    else:
        passed.append("✅ No uncategorized account balances")

    # --- 3. Undeposited funds check ---
    undeposited = [
        a
        for a in all_accounts
        if "undeposited" in a.get("Name", "").lower()
        and abs(float(a.get("CurrentBalance", 0))) > 0.01
    ]
    if undeposited:
        total_ud = sum(abs(float(a.get("CurrentBalance", 0))) for a in undeposited)
        score -= 5
        warnings.append(
            f"🟡 **Undeposited Funds balance: {fmt(total_ud)}**\n"
            f"   Payments received but not yet deposited. Record bank deposits to clear."
        )
    else:
        passed.append("✅ Undeposited Funds account is clear")

    # --- 4. Open/overdue invoices ---
    invoices = (
        (
            await qb_query_all(
                f"SELECT * FROM Invoice WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 500"
            )
        )
        .get("QueryResponse", {})
        .get("Invoice", [])
    )

    unpaid = [i for i in invoices if float(i.get("Balance", 0)) > 0]
    if unpaid:
        total_ar = sum(float(i.get("Balance", 0)) for i in unpaid)
        warnings.append(
            f"🟡 **{len(unpaid)} unpaid invoices** totaling {fmt(total_ar)}\n"
            f"   Ensure these are collected or written off before closing the year."
        )
    else:
        passed.append("✅ No unpaid invoices")

    # --- 5. Open bills (AP) ---
    bills = (
        (
            await qb_query_all(
                f"SELECT * FROM Bill WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 500"
            )
        )
        .get("QueryResponse", {})
        .get("Bill", [])
    )

    unpaid_bills = [b for b in bills if float(b.get("Balance", 0)) > 0]
    if unpaid_bills:
        total_ap = sum(float(b.get("Balance", 0)) for b in unpaid_bills)
        warnings.append(
            f"🟡 **{len(unpaid_bills)} unpaid bills** totaling {fmt(total_ap)}\n"
            f"   Verify these are real obligations or void if duplicates."
        )
    else:
        passed.append("✅ No unpaid bills")

    # --- 6. Equity account review (owner transactions) ---
    equity_accounts = [
        a
        for a in all_accounts
        if a.get("AccountType", "").lower() == "equity"
        and abs(float(a.get("CurrentBalance", 0))) > 0.01
    ]
    if equity_accounts:
        equity_detail = "\n".join(
            f"   • {a['Name']}: {fmt(float(a.get('CurrentBalance', 0)))}"
            for a in equity_accounts
        )
        total_equity = sum(float(a.get("CurrentBalance", 0)) for a in equity_accounts)
        if any("opening balance" in a.get("Name", "").lower() for a in equity_accounts):
            score -= 5
            warnings.append(
                f"🟡 **Opening Balance Equity has a balance** — should be zero after setup.\n"
                f"   Reclassify to Owner's Equity or retained earnings.\n{equity_detail}"
            )
        else:
            passed.append(
                f"✅ Equity accounts look clean ({len(equity_accounts)} accounts, net {fmt(total_equity)})"
            )
    else:
        passed.append("✅ No equity accounts with balances")

    # --- 7. Potential duplicates (quick check) ---
    # Uses the SAME detector as qb_find_duplicates (same vendor+amount+day,
    # recurring suppression) so the two tools' counts always agree — otherwise
    # this reported a looser date+amount count that contradicted the detail tool.
    dup_clusters, _dup_recurring = _purchase_dup_clusters(purchases, 0)
    dupe_count = sum(len(c) - 1 for _, _, c in dup_clusters)
    if dupe_count > 5:
        score -= min(10, dupe_count)
        warnings.append(
            f"🟡 **{dupe_count} potential duplicate transactions** "
            f"({len(dup_clusters)} vendor+amount+day clusters)\n"
            f"   → Use `qb_find_duplicates` for detailed review."
        )
    else:
        passed.append("✅ No significant duplicate patterns detected")

    # --- 8. Missing tax info (1099 readiness) ---
    vendors = (
        (await qb_query_all("SELECT * FROM Vendor MAXRESULTS 200"))
        .get("QueryResponse", {})
        .get("Vendor", [])
    )

    vendors_no_tin = [
        v for v in vendors if not v.get("TaxIdentifier") and v.get("Vendor1099", False)
    ]
    if vendors_no_tin:
        score -= 3
        warnings.append(
            f"🟡 **{len(vendors_no_tin)} 1099 vendors missing TIN**\n"
            f"   → Collect W-9s from: "
            + ", ".join(v.get("DisplayName", "?") for v in vendors_no_tin[:5])
        )
    else:
        passed.append("✅ All 1099 vendors have TINs (or no vendors marked as 1099)")

    # --- Score and report ---
    score = max(0, score)
    if score >= 90:
        grade = "🟢 EXCELLENT"
    elif score >= 70:
        grade = "🟡 NEEDS ATTENTION"
    elif score >= 50:
        grade = "🟠 SIGNIFICANT ISSUES"
    else:
        grade = "🔴 CRITICAL — DO NOT SEND TO ACCOUNTANT"

    lines = [
        f"## Books Health Audit — {tax_year}",
        f"### Score: {score}/100 {grade}\n",
    ]

    if issues:
        lines.append("### Critical Issues")
        lines.extend(issues)
        lines.append("")

    if warnings:
        lines.append("### Warnings")
        lines.extend(warnings)
        lines.append("")

    if passed:
        lines.append("### Passed Checks")
        lines.extend(passed)
        lines.append("")

    lines.append(
        f"\n**Summary:** {len(issues)} critical issues, {len(warnings)} warnings, {len(passed)} passed checks."
    )
    lines.append("*Fix all critical issues before sending books to your accountant.*")

    _audit_log(
        "BOOKS_HEALTH_AUDIT",
        f"year={tax_year} score={score} issues={len(issues)} warnings={len(warnings)}",
    )
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_books_hygiene(
    start_date: str = "", end_date: str = "", statement_balances: str = ""
) -> str:
    """Structural books-quality audit that catches what a health score misses:
    transactions posted to deleted/inactive accounts, wrong-sign account balances,
    credit-card payments misfiled as expenses, and dormant accounts carrying large
    balances (opening-balance errors). Dates YYYY-MM-DD (default: current
    year-to-date). statement_balances: optional JSON like
    {"Checking": 4820.10, "Amex Business": -1560.00} to diff your real bank/card
    statement balances against QuickBooks — the highest-value check, since it
    catches everything else at once."""
    start_date, end_date = _ytd_range(start_date, end_date)

    active = (
        (await qb_query_all("SELECT * FROM Account"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    inactive = (
        (await qb_query_all("SELECT * FROM Account WHERE Active = false"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    by_id = {a["Id"]: a for a in active + inactive}
    inactive_ids = {a["Id"] for a in inactive}
    atype = {a["Id"]: a.get("AccountType", "") for a in active + inactive}

    async def _fetch(entity):
        return (
            (
                await qb_query_all(
                    f"SELECT * FROM {entity} WHERE TxnDate >= '{start_date}' "
                    f"AND TxnDate <= '{end_date}'"
                )
            )
            .get("QueryResponse", {})
            .get(entity, [])
        )

    purchases, deposits, jes = (
        await _fetch("Purchase"),
        await _fetch("Deposit"),
        await _fetch("JournalEntry"),
    )

    def _refs(t, kind):
        out = []
        if kind == "Purchase":
            if t.get("AccountRef", {}).get("value"):
                out.append(("pay", t["AccountRef"]["value"]))
            for l in t.get("Line", []):
                v = (
                    l.get("AccountBasedExpenseLineDetail", {})
                    .get("AccountRef", {})
                    .get("value")
                )
                if v:
                    out.append(("cat", v))
        elif kind == "Deposit":
            if t.get("DepositToAccountRef", {}).get("value"):
                out.append(("pay", t["DepositToAccountRef"]["value"]))
            for l in t.get("Line", []):
                v = l.get("DepositLineDetail", {}).get("AccountRef", {}).get("value")
                if v:
                    out.append(("cat", v))
        else:  # JournalEntry
            for l in t.get("Line", []):
                v = (
                    l.get("JournalEntryLineDetail", {})
                    .get("AccountRef", {})
                    .get("value")
                )
                if v:
                    out.append(("cat", v))
        return out

    from collections import Counter

    activity = Counter()
    dangling, misfiled = [], []
    for kind, txns in (
        ("Purchase", purchases),
        ("Deposit", deposits),
        ("JournalEntry", jes),
    ):
        for t in txns:
            refs = _refs(t, kind)
            for _, aid in refs:
                activity[aid] += 1
                if aid in inactive_ids:
                    dangling.append(
                        (
                            kind,
                            t.get("Id"),
                            by_id.get(aid, {}).get("Name", aid),
                            float(t.get("TotalAmt", 0)),
                        )
                    )
            # A credit-card Purchase with Credit == true is a card CREDIT/PAYMENT
            # (money-in — it REDUCES the card balance). That is exactly how a card
            # payment is legitimately stored as a Purchase, so it is NOT a misfiled
            # expense. Only a normal charge (Credit falsy) booked to a Bank/Equity
            # account is suspect. Checking Credit — not the sign (all are positive)
            # or the memo — is what distinguishes them.
            if kind == "Purchase" and not t.get("Credit"):
                pay = [aid for r, aid in refs if r == "pay"]
                if pay and atype.get(pay[0]) == "Credit Card":
                    for c in [aid for r, aid in refs if r == "cat"]:
                        if atype.get(c) in ("Bank", "Equity"):
                            misfiled.append(
                                (
                                    t.get("Id"),
                                    by_id.get(c, {}).get("Name", c),
                                    float(t.get("TotalAmt", 0)),
                                )
                            )

    score = 100
    lines = [f"## Books Hygiene Audit — {start_date} to {end_date}\n"]
    issues, passed = [], []

    # 1. Dangling references — posting to a deleted/inactive account
    if dangling:
        score -= 15
        by_acct = Counter(d[2] for d in dangling)
        total = sum(d[3] for d in dangling)
        issues.append(
            f"🔴 **{len(dangling)} transaction(s) posted to inactive/deleted "
            f"accounts** ({fmt(total)}): "
            + ", ".join(f"{n} ({c})" for n, c in by_acct.most_common(5))
            + ". Reclassify to a live account (qb_reclassify_transaction)."
        )
    else:
        passed.append("✅ No transactions posted to deleted/inactive accounts")

    # 2. Wrong-sign balances (high-confidence cases only)
    sign_flags = []
    for a in active:
        bal = float(a.get("CurrentBalance", 0) or 0)
        t = a.get("AccountType", "")
        if t == "Bank" and bal < -0.01:
            sign_flags.append(
                f"{a.get('Name')} ({t}): {fmt(bal)} — negative bank balance "
                "(overdraft or opening-balance error)"
            )
        elif t == "Accounts Receivable" and bal < -0.01:
            sign_flags.append(
                f"{a.get('Name')} ({t}): {fmt(bal)} — credit balance on AR"
            )
    if sign_flags:
        score -= min(20, 10 * len(sign_flags))
        issues.append("🔴 **Wrong-sign balances:**\n   " + "\n   ".join(sign_flags))
    else:
        passed.append("✅ Bank/AR balances point the right way")

    # 3. Credit-card payments misfiled as expenses
    if misfiled:
        score -= 15
        total = sum(m[2] for m in misfiled)
        id_list = ", ".join(str(m[0]) for m in misfiled[:10])
        id_note = (
            f" (showing first 10 of {len(misfiled)})" if len(misfiled) > 10 else ""
        )
        issues.append(
            f"🔴 **{len(misfiled)} credit-card charge(s) categorized to a "
            f"bank/equity account** ({fmt(total)}) — a charge (not a payment; "
            "card payments are excluded) booked to a Bank/Equity account "
            "instead of an expense; likely miscategorized. Review. "
            f"IDs{id_note}: " + id_list + "."
        )
    else:
        passed.append(
            "✅ No miscategorized credit-card charges "
            "(card payments correctly excluded)"
        )

    # 3b. Account name disagrees with its AccountSubType. The tax taxonomy keys
    # on the subtype, so a mistyped account (classic: "Cell phone" typed Travel)
    # silently lands on the wrong Schedule C line. Flag only HIGH-CONFIDENCE name
    # signals (a name that unambiguously means one category) whose subtype maps
    # elsewhere — avoids noise on soft cases like office-vs-supplies.
    _STRONG_NAME_SIGNAL = [
        (
            _re.compile(r"\b(phone|internet|cell|telephone|utilit|electric)\b", _re.I),
            "25",
        ),
        (_re.compile(r"\bmortgage\b", _re.I), "16a"),
        (_re.compile(r"\b(payroll|wages?|salar)", _re.I), "26"),
    ]
    subtype_mismatch = []
    for a in active:
        if a.get("AccountType", "") not in ("Expense", "Other Expense"):
            continue
        st = a.get("AccountSubType", "") or ""
        nm = a.get("Name", "") or ""
        if not st:
            continue
        for pat, expected in _STRONG_NAME_SIGNAL:
            if pat.search(nm):
                by_sub = classify_account("", st, "US")[0]
                if by_sub != expected and by_sub != "27a":
                    subtype_mismatch.append((nm, st))
                break
    if subtype_mismatch:
        score -= min(15, 5 * len(subtype_mismatch))
        rows = "; ".join(f"{nm} (typed {st})" for nm, st in subtype_mismatch[:8])
        extra = (
            f" (+{len(subtype_mismatch) - 8} more)" if len(subtype_mismatch) > 8 else ""
        )
        issues.append(
            f"🟡 **{len(subtype_mismatch)} account(s) whose name and QuickBooks "
            f"type disagree** — the tax mapping trusts the type, so these flow to "
            f"the wrong line: {rows}{extra}. Re-type or rename the account."
        )
    else:
        passed.append("✅ Account names agree with their QuickBooks types")

    # 4. Dormant accounts carrying a large balance
    dormant = []
    for a in active:
        bal = float(a.get("CurrentBalance", 0) or 0)
        if (
            abs(bal) >= 1000
            and activity.get(a["Id"], 0) <= 2
            and a.get("AccountType")
            in (
                "Bank",
                "Credit Card",
                "Other Current Asset",
                "Other Current Liability",
                "Equity",
            )
        ):
            dormant.append(
                f"{a.get('Name')}: {fmt(bal)} ({activity.get(a['Id'], 0)} txns in period)"
            )
    if dormant:
        score -= min(20, 10 * len(dormant))
        issues.append(
            "🟡 **Large balance, near-zero activity** (likely an opening-balance "
            "error):\n   " + "\n   ".join(dormant)
        )
    else:
        passed.append("✅ No dormant accounts carrying large balances")

    # 5. Statement-balance attestation (optional, highest-value)
    if statement_balances:
        try:
            claims = json.loads(statement_balances)
        except (json.JSONDecodeError, TypeError):
            claims = None
        if not isinstance(claims, dict):
            issues.append(
                "⚠️ statement_balances must be JSON like "
                '{"Checking": 4820.10}. Skipped attestation.'
            )
        else:
            mism = []
            for name, real in claims.items():
                acct, err = await _resolve_account(name)
                if err:
                    mism.append(f"{name}: {err}")
                    continue
                book = float(acct.get("CurrentBalance", 0) or 0)
                diff = round(book - float(real), 2)
                if abs(diff) > 0.01:
                    mism.append(
                        f"{acct.get('Name')}: QuickBooks {fmt(book)} vs statement "
                        f"{fmt(float(real))} — **off by {fmt(diff)}**"
                    )
            if mism:
                score -= min(30, 15 * len(mism))
                issues.append(
                    "🔴 **Statement attestation mismatches:**\n   " + "\n   ".join(mism)
                )
            else:
                passed.append("✅ All attested balances match the statements")
    else:
        passed.append(
            "ℹ️ No statement balances provided — pass statement_balances to "
            "diff your real bank/card statements (the strongest check)."
        )

    score = max(0, score)
    grade = "🟢" if score >= 90 else "🟡" if score >= 70 else "🔴"
    lines.append(f"### {grade} Hygiene score: {score}/100\n")
    if issues:
        lines.append("### Findings")
        lines.extend(issues)
        lines.append("")
    lines.append("### Passed")
    lines.extend(passed)
    lines.append(
        "\n*Structural checks; complements qb_books_health_audit. Not a "
        "substitute for a reconciliation against real statements.*"
    )
    _audit_log(
        "BOOKS_HYGIENE",
        f"score={score} dangling={len(dangling)} " f"misfiled={len(misfiled)}",
    )
    return "\n".join(lines)


# ===================================================================
# UNKNOWN VENDOR REPORT & BULK FIX
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_unknown_vendor_report(
    start_date: str = "", end_date: str = "", max_results: int = 200
) -> str:
    """Find all transactions with unknown or missing vendor names.
    Groups by memo/description pattern to help identify bulk fixes.
    Separates fixable (active account) from unfixable (deleted account) transactions.
    Returns transaction IDs for use with qb_bulk_update_vendor.
    start_date/end_date in YYYY-MM-DD (defaults to all time).
    ALL matching purchases are analyzed (paged, no silent cap); the display is
    grouped, so max_results is accepted for compatibility but no longer trims
    the analysis."""
    query = "SELECT * FROM Purchase"
    conditions = []
    if start_date:
        start_date = _validate_date(start_date, "start_date")
        conditions.append(f"TxnDate >= '{start_date}'")
    if end_date:
        end_date = _validate_date(end_date, "end_date")
        conditions.append(f"TxnDate <= '{end_date}'")
    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    purchases = (await qb_query_all(query)).get("QueryResponse", {}).get("Purchase", [])

    # Build active account lookup
    all_accounts = (
        (await qb_query_all("SELECT Id, Name, Active FROM Account MAXRESULTS 500"))
        .get("QueryResponse", {})
        .get("Account", [])
    )
    active_account_ids = {a["Id"] for a in all_accounts if a.get("Active", True)}

    # Filter to unknown vendors, tag with active/deleted account status
    active_unknown = []
    deleted_unknown = []
    for p in purchases:
        vendor = p.get("EntityRef", {}).get("name", "")
        if not vendor or vendor.lower() in ("unknown", ""):
            line_cats = []
            for line in p.get("Line", []):
                detail = line.get("AccountBasedExpenseLineDetail", {})
                acct = detail.get("AccountRef", {}).get("name", "")
                if acct:
                    line_cats.append(acct)

            acct_id = p.get("AccountRef", {}).get("value", "")
            acct_name = p.get("AccountRef", {}).get("name", "?")
            is_active = acct_id in active_account_ids

            txn_data = {
                "id": p.get("Id"),
                "date": p.get("TxnDate", "?"),
                "amount": float(p.get("TotalAmt", 0)),
                "memo": p.get("PrivateNote", "") or p.get("Memo", "") or "",
                "account": acct_name,
                "account_id": acct_id,
                "account_active": is_active,
                "categories": ", ".join(line_cats) if line_cats else "?",
                "payment_type": p.get("PaymentType", "?"),
            }

            if is_active:
                active_unknown.append(txn_data)
            else:
                deleted_unknown.append(txn_data)

    total_unknown = len(active_unknown) + len(deleted_unknown)
    if total_unknown == 0:
        return "✅ No transactions with unknown vendors found."

    from collections import defaultdict

    lines = [
        "## Unknown Vendor Report",
        f"**Total:** {total_unknown} transactions with unknown/missing vendors",
        f"**Fixable (active accounts):** {len(active_unknown)}",
        f"**Unfixable (deleted accounts):** {len(deleted_unknown)} ⚠️",
        f"**Total Amount:** {fmt(sum(t['amount'] for t in active_unknown + deleted_unknown))}\n",
    ]

    # === Active account transactions (fixable) ===
    if active_unknown:
        memo_groups = defaultdict(list)
        for t in active_unknown:
            memo = t["memo"].strip() or f"[No memo — {t['categories']}]"
            key = memo[:80] if len(memo) > 80 else memo
            memo_groups[key].append(t)

        sorted_groups = sorted(
            memo_groups.items(),
            key=lambda x: sum(t["amount"] for t in x[1]),
            reverse=True,
        )

        lines.append(
            f"### ✅ Fixable Transactions ({len(active_unknown)} on active accounts)\n"
        )

        for memo, txns in sorted_groups[:30]:
            total = sum(t["amount"] for t in txns)
            lines.append(f'**"{memo}"** — {len(txns)} txn(s), total {fmt(total)}')
            lines.append(
                f"  Account: {txns[0]['account']} | Categories: {txns[0]['categories']}"
            )
            ids = [t["id"] for t in txns]
            if len(ids) <= 5:
                lines.append(f"  IDs: {', '.join(ids)}")
            else:
                lines.append(f"  IDs: {', '.join(ids[:5])} ... +{len(ids)-5} more")
            lines.append(f"  Date range: {txns[0]['date']} to {txns[-1]['date']}")
            lines.append("")

        lines.append(
            "**To fix:** Use `qb_bulk_update_vendor` with the IDs and the correct vendor name.\n"
        )

    # === Deleted account transactions (unfixable via API) ===
    if deleted_unknown:
        # Group by account name
        acct_groups = defaultdict(list)
        for t in deleted_unknown:
            acct_groups[t["account"]].append(t)

        lines.append(
            f"### ⚠️ Unfixable Transactions ({len(deleted_unknown)} on deleted/inactive accounts)\n"
        )
        lines.append(
            "These transactions are on deleted accounts and **cannot be updated via API**."
        )
        lines.append("Your accountant can safely ignore these.\n")

        for acct_name, txns in sorted(
            acct_groups.items(), key=lambda x: len(x[1]), reverse=True
        ):
            total = sum(t["amount"] for t in txns)
            lines.append(f"  **{acct_name}**: {len(txns)} txns, total {fmt(total)}")

    _audit_log(
        "UNKNOWN_VENDOR_REPORT",
        f"found={total_unknown} active={len(active_unknown)} deleted={len(deleted_unknown)}",
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_bulk_update_vendor(transaction_ids: str, vendor_name: str) -> str:
    """Bulk-assign a vendor name to multiple transactions.
    transaction_ids: comma-separated Purchase IDs (e.g., '123,456,789').
    vendor_name: display name of the vendor to assign. Must exist in QB already
    (use qb_create_vendor first if needed)."""
    ids = [i.strip() for i in transaction_ids.split(",") if i.strip()]
    if not ids:
        return "Error: No transaction IDs provided."
    if not vendor_name.strip():
        return "Error: vendor_name is required."

    # Look up the vendor to get the ID
    vendors = (
        (
            await qb_query(
                f"SELECT * FROM Vendor WHERE DisplayName = '{_q_escape(vendor_name)}' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Vendor", [])
    )

    if not vendors:
        # Try partial match
        vendors = (
            (
                await qb_query(
                    f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(vendor_name)}%' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Vendor", [])
        )

    if not vendors:
        return (
            f"Error: Vendor '{vendor_name}' not found in QuickBooks. "
            f"Create it first with `qb_create_vendor`."
        )

    vendor = vendors[0]
    vendor_ref = {"value": vendor["Id"], "name": vendor.get("DisplayName", vendor_name)}

    success = 0
    errors = []

    for txn_id in ids:
        try:
            # Read current transaction
            current = await qb_read("purchase", txn_id)
            purchase = current.get("Purchase", current)
            if not purchase.get("Id"):
                errors.append(f"ID {txn_id}: not found")
                continue

            # Update vendor
            purchase["EntityRef"] = vendor_ref
            result = await qb_request("POST", "purchase", json_body=purchase)
            if result.get("Purchase", {}).get("Id"):
                success += 1
            else:
                errors.append(f"ID {txn_id}: update failed")
        except Exception as e:
            errors.append(f"ID {txn_id}: {str(e)[:60]}")

    lines = [
        "## Bulk Vendor Update Results",
        f"**Vendor:** {vendor_name}",
        f"**Attempted:** {len(ids)} transactions",
        f"**Succeeded:** {success}",
    ]
    if errors:
        lines.append(f"**Failed:** {len(errors)}")
        for e in errors[:10]:
            lines.append(f"  • {e}")

    _audit_log(
        "BULK_UPDATE_VENDOR", f"vendor={vendor_name} success={success}/{len(ids)}"
    )
    return "\n".join(lines)


@mcp.tool(annotations={"destructiveHint": True})
async def qb_bulk_update_vendors_multi(vendor_mapping: str) -> str:
    """Bulk-assign MULTIPLE vendors to transactions in one call.
    vendor_mapping: JSON string mapping vendor names to transaction ID lists.
    Example: '{"Supabase": ["123","456"], "Anthropic": ["789","012"]}'
    All vendors must exist in QB already (use qb_create_vendor first if needed)."""
    try:
        mapping = json.loads(vendor_mapping)
    except (json.JSONDecodeError, TypeError):
        return 'Error: vendor_mapping must be valid JSON. Example: {"Vendor": ["id1","id2"]}'

    if not isinstance(mapping, dict):
        return "Error: vendor_mapping must be a JSON object mapping vendor names to ID arrays."

    total_success = 0
    total_errors = []
    results_by_vendor = {}

    for vendor_name, txn_ids in mapping.items():
        if not isinstance(txn_ids, list):
            total_errors.append(f"{vendor_name}: IDs must be an array")
            continue

        # Look up vendor
        safe_name = vendor_name
        vendors = (
            (
                await qb_query(
                    f"SELECT * FROM Vendor WHERE DisplayName = '{_q_escape(safe_name)}' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Vendor", [])
        )

        if not vendors:
            vendors = (
                (
                    await qb_query(
                        f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
                    )
                )
                .get("QueryResponse", {})
                .get("Vendor", [])
            )

        if not vendors:
            total_errors.append(f"{vendor_name}: vendor not found in QB")
            results_by_vendor[vendor_name] = {
                "success": 0,
                "failed": len(txn_ids),
                "error": "vendor not found",
            }
            continue

        vendor = vendors[0]
        vendor_ref = {
            "value": vendor["Id"],
            "name": vendor.get("DisplayName", vendor_name),
        }
        v_success = 0
        v_errors = []

        for txn_id in txn_ids:
            txn_id = str(txn_id).strip()
            try:
                current = await qb_read("purchase", txn_id)
                purchase = current.get("Purchase", current)
                if not purchase.get("Id"):
                    v_errors.append(f"ID {txn_id}: not found")
                    continue
                purchase["EntityRef"] = vendor_ref
                result = await qb_request("POST", "purchase", json_body=purchase)
                if result.get("Purchase", {}).get("Id"):
                    v_success += 1
                else:
                    v_errors.append(f"ID {txn_id}: update failed")
            except Exception as e:
                v_errors.append(f"ID {txn_id}: {str(e)[:60]}")

        total_success += v_success
        total_errors.extend(v_errors)
        results_by_vendor[vendor_name] = {"success": v_success, "failed": len(v_errors)}

    lines = [
        "## Multi-Vendor Bulk Update Results",
        f"**Vendors processed:** {len(mapping)}",
        f"**Total succeeded:** {total_success}",
        f"**Total failed:** {len(total_errors)}\n",
    ]

    for vname, vresult in results_by_vendor.items():
        status = "✅" if vresult.get("failed", 0) == 0 else "⚠️"
        lines.append(
            f"  {status} **{vname}**: {vresult['success']} updated"
            + (f", {vresult['failed']} failed" if vresult.get("failed", 0) > 0 else "")
        )

    if total_errors:
        lines.append("\n### Errors")
        for e in total_errors[:20]:
            lines.append(f"  • {e}")

    _audit_log(
        "BULK_UPDATE_VENDORS_MULTI",
        f"vendors={len(mapping)} success={total_success} errors={len(total_errors)}",
    )
    return "\n".join(lines)


# ===================================================================
# MONTH-END CLOSE WORKFLOW
# ===================================================================


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_month_end_close(year: int = 2025, month: int = 12) -> str:
    """Run a month-end close checklist for a specific month.
    Checks: all transactions categorized, vendors assigned, accounts reconciled,
    no orphaned items, and provides a close readiness score.
    year: YYYY, month: 1-12."""
    from calendar import monthrange

    month = max(1, min(12, month))
    _, last_day = monthrange(year, month)
    start = f"{year}-{month:02d}-01"
    end = f"{year}-{month:02d}-{last_day:02d}"
    month_name = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ][month - 1]

    checklist = []
    blockers = 0
    warnings_count = 0

    # --- 1. Transaction volume ---
    purchases = (
        (
            await qb_query_all(
                f"SELECT * FROM Purchase WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
            )
        )
        .get("QueryResponse", {})
        .get("Purchase", [])
    )

    deposits = (
        (
            await qb_query_all(
                f"SELECT * FROM Deposit WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 500"
            )
        )
        .get("QueryResponse", {})
        .get("Deposit", [])
    )

    journals = (
        (
            await qb_query_all(
                f"SELECT * FROM JournalEntry WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 500"
            )
        )
        .get("QueryResponse", {})
        .get("JournalEntry", [])
    )

    total_txns = len(purchases) + len(deposits) + len(journals)
    checklist.append(
        f"📊 **Transaction Volume:** {total_txns} total "
        f"({len(purchases)} purchases, {len(deposits)} deposits, {len(journals)} journal entries)"
    )

    # --- 1b. Volume vs trailing baseline — did the expected transactions
    # ARRIVE? Every other check validates the transactions PRESENT; a month
    # whose card feed sat unposted in For Review passed every check and got a
    # false 🟢 READY (user-reported: 4 txns vs a ~20/month baseline, three
    # months running). Baseline = trailing-6-month median count/dollars,
    # skipping zero-activity months so a new company isn't penalized.
    baseline_counts: list[int] = []
    baseline_dollars: list[float] = []
    for back in range(1, 7):
        m = month - back
        y = year
        while m < 1:
            m += 12
            y -= 1
        b_start = f"{y:04d}-{m:02d}-01"
        b_end_day = monthrange(y, m)[1]
        b_end = f"{y:04d}-{m:02d}-{b_end_day:02d}"
        try:
            b_purch = (
                (
                    await qb_query_all(
                        f"SELECT * FROM Purchase WHERE TxnDate >= '{b_start}' "
                        f"AND TxnDate <= '{b_end}' MAXRESULTS 1000"
                    )
                )
                .get("QueryResponse", {})
                .get("Purchase", [])
            )
        except Exception:
            continue
        if b_purch:  # zero-activity months don't drag the baseline down
            baseline_counts.append(len(b_purch))
            baseline_dollars.append(
                sum(float(p.get("TotalAmt", 0) or 0) for p in b_purch)
            )

    if len(baseline_counts) >= 3:  # need a real history before judging
        baseline_counts.sort()
        med_count = baseline_counts[len(baseline_counts) // 2]
        volume_ratio = len(purchases) / med_count if med_count else 1.0
        if volume_ratio < 0.3:
            blockers += 1
            checklist.append(
                f"🔴 **Volume far below baseline:** {len(purchases)} purchases vs a "
                f"6-month median of {med_count} — {100 - round(volume_ratio * 100)}% "
                f"below. Check the bank feed's For Review queue and whether "
                f"statements were entered before closing."
            )
        elif volume_ratio < 0.6:
            warnings_count += 1
            checklist.append(
                f"🟡 **Volume below baseline:** {len(purchases)} purchases vs a "
                f"6-month median of {med_count}. Verify the bank feed is caught up."
            )
        else:
            checklist.append(
                f"✅ Transaction volume in line with the 6-month median ({med_count})"
            )

    # --- 2. Unknown vendors ---
    unknown_vendors = [p for p in purchases if not p.get("EntityRef", {}).get("name")]
    if unknown_vendors:
        blockers += 1
        checklist.append(
            f"🔴 **{len(unknown_vendors)} purchases missing vendor** — "
            f"total {fmt(sum(float(p.get('TotalAmt', 0)) for p in unknown_vendors))}\n"
            f"   → Run `qb_unknown_vendor_report` to identify and fix."
        )
    else:
        checklist.append("✅ All purchases have vendors assigned")

    # --- 3. Uncategorized amounts ---
    all_accounts = (
        (await qb_query_all("SELECT * FROM Account MAXRESULTS 200"))
        .get("QueryResponse", {})
        .get("Account", [])
    )

    uncat = [
        a
        for a in all_accounts
        if "uncategorized" in a.get("Name", "").lower()
        and abs(float(a.get("CurrentBalance", 0))) > 0.01
    ]
    if uncat:
        total_uncat = sum(abs(float(a.get("CurrentBalance", 0))) for a in uncat)
        blockers += 1
        checklist.append(
            f"🔴 **Uncategorized balances: {fmt(total_uncat)}**\n"
            f"   → Run `qb_uncategorized_transactions` to find and reclassify."
        )
    else:
        checklist.append("✅ No uncategorized balances")

    # --- 4. P&L for the month ---
    try:
        pl_params = {"start_date": start, "end_date": end, "summarize_by": "Total"}
        pl = await qb_request("GET", "reports/ProfitAndLoss", params=pl_params)
        pl_rows = pl.get("Rows", {}).get("Row", [])
        month_income = 0.0
        month_expenses = 0.0
        for row in pl_rows:
            if row.get("type") != "Section":
                continue
            header = row.get("Header", {})
            label = header.get("ColData", [{}])[0].get("value", "").lower().strip()
            summary = row.get("Summary", {}).get("ColData", [])
            if summary and len(summary) > 1:
                val_str = summary[-1].get("value", "0").replace(",", "")
                try:
                    val = float(val_str)
                except ValueError:
                    val = 0
                if label in ("income", "other income"):
                    month_income += val
                elif label in ("expenses", "other expenses"):
                    month_expenses += abs(val)

        net = month_income - month_expenses
        checklist.append(
            f"📊 **P&L Summary:** Income {fmt(month_income)} | "
            f"Expenses {fmt(month_expenses)} | Net {fmt(net)}"
        )
    except Exception:
        checklist.append("⚠️ Could not generate P&L for this month")

    # --- 5. Duplicate check ---
    from collections import defaultdict

    fingerprints = defaultdict(list)
    for p in purchases:
        key = (p.get("TxnDate", ""), str(round(float(p.get("TotalAmt", 0)), 2)))
        fingerprints[key].append(p.get("Id"))

    dupes = {k: v for k, v in fingerprints.items() if len(v) > 1}
    dupe_count = sum(len(v) - 1 for v in dupes.values())
    if dupe_count > 3:
        warnings_count += 1
        checklist.append(
            f"🟡 **{dupe_count} potential duplicates** — "
            f"review with `qb_find_duplicates`"
        )
    else:
        checklist.append("✅ No significant duplicates detected")

    # --- 6. Large/unusual transactions ---
    amounts = [
        float(p.get("TotalAmt", 0))
        for p in purchases
        if float(p.get("TotalAmt", 0)) > 0
    ]
    if amounts:
        import statistics

        mean_amt = statistics.mean(amounts)
        std_amt = statistics.stdev(amounts) if len(amounts) > 1 else mean_amt
        threshold = mean_amt + 2.5 * std_amt
        large = [p for p in purchases if float(p.get("TotalAmt", 0)) > threshold]
        if large:
            warnings_count += 1
            checklist.append(
                f"🟡 **{len(large)} unusually large transactions** (>{fmt(threshold)})\n"
                f"   Largest: {fmt(max(float(p.get('TotalAmt', 0)) for p in large))} — verify these are correct."
            )
        else:
            checklist.append("✅ No unusual transaction amounts")

    # --- 7. Bank account reconciliation hint ---
    bank_accounts = [a for a in all_accounts if a.get("AccountType") == "Bank"]
    if bank_accounts:
        bank_info = ", ".join(
            f"{a['Name']}: {fmt(float(a.get('CurrentBalance', 0)))}"
            for a in bank_accounts[:5]
        )
        checklist.append(
            f"📊 **Bank Balances:** {bank_info}\n"
            f"   → Verify these match your bank statements for {month_name} {year}."
        )

    # --- Close readiness ---
    if blockers == 0 and warnings_count == 0:
        status = "🟢 READY TO CLOSE"
    elif blockers == 0:
        status = "🟡 READY — verify completeness (see warnings)"
    else:
        status = f"🔴 NOT READY — {blockers} blocking issue(s)"

    lines = (
        [
            f"## Month-End Close: {month_name} {year}",
            f"### Status: {status}\n",
            "### Checklist\n",
        ]
        + checklist
        + [
            "",
            "---",
            f"**Blockers:** {blockers} | **Warnings:** {warnings_count}",
        ]
    )

    if blockers > 0:
        lines.append("\n*Resolve all 🔴 items before closing the month.*")
    else:
        lines.append(
            "\n*Month looks clean. Review 🟡 warnings and confirm bank reconciliation.*"
        )

    _audit_log(
        "MONTH_END_CLOSE",
        f"{month_name} {year} blockers={blockers} warnings={warnings_count}",
    )
    return "\n".join(lines)


# ===================================================================
# NEW: Delete Transaction (generalized)
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_delete_transaction(
    entity_type: str, entity_id: str, confirm: bool = False
) -> str:
    """Delete a transaction permanently. Supports: Purchase, Deposit, Transfer,
    JournalEntry, Bill, BillPayment, Invoice, Payment, SalesReceipt, CreditMemo, VendorCredit.
    entity_type: QB entity type. entity_id: the transaction ID.
    confirm: must be True to execute deletion.
    ⚠️ This is PERMANENT. Use qb_void_transaction to void instead when possible."""
    entity_type = _sanitize_input(entity_type, "entity_type")
    entity_id = _sanitize_input(entity_id, "entity_id")

    # Normalize entity type
    type_map = {
        "purchase": "Purchase",
        "deposit": "Deposit",
        "transfer": "Transfer",
        "journalentry": "JournalEntry",
        "bill": "Bill",
        "billpayment": "BillPayment",
        "invoice": "Invoice",
        "payment": "Payment",
        "salesreceipt": "SalesReceipt",
        "creditmemo": "CreditMemo",
        "vendorcredit": "VendorCredit",
    }
    normalized = type_map.get(entity_type.lower().replace(" ", ""), entity_type)

    if not confirm:
        try:
            txn = await qb_read(normalized.lower(), entity_id)
            entity = txn.get(normalized, txn)
            memo = (
                entity.get("PrivateNote", "") or entity.get("Memo", "") or "(no memo)"
            )
            date = entity.get("TxnDate", "?")
            total = entity.get("TotalAmt", 0)
            vendor = entity.get("EntityRef", {}).get("name", "")

            return (
                f"⚠️ **Confirm Deletion**\n"
                f"  {normalized} #{entity_id} | {date} | {fmt(float(total))}\n"
                f"  {'Vendor: ' + vendor + ' | ' if vendor else ''}Memo: {str(memo)[:100]}\n\n"
                f"To delete, call again with confirm=True.\n"
                f"Consider using qb_void_transaction instead (keeps audit trail)."
            )
        except Exception as e:
            return f"Error reading {normalized} #{entity_id}: {e}"

    _audit_log("DELETE_TXN_START", f"type={normalized} id={entity_id}")

    # Read to get SyncToken
    try:
        txn = await qb_read(normalized.lower(), entity_id)
        entity = txn.get(normalized, txn)
        if not entity.get("Id"):
            return f"{normalized} #{entity_id} not found."

        delete_body = {"Id": entity_id, "SyncToken": entity["SyncToken"]}
        endpoint = normalized.lower() + "?operation=delete"
        await qb_request("POST", endpoint, json_body=delete_body)

        _audit_log("DELETE_TXN_DONE", f"type={normalized} id={entity_id}")
        return f"✅ {normalized} #{entity_id} permanently deleted."
    except Exception as e:
        return f"Error deleting {normalized} #{entity_id}: {e}"


# ===================================================================
# NEW: Update Vendor / Update Customer
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_update_vendor(
    vendor_name: str,
    email: str = "",
    phone: str = "",
    company_name: str = "",
    display_name: str = "",
    vendor_1099: bool = False,
    tax_id: str = "",
) -> str:
    """Update an existing vendor's details.
    vendor_name: current display name to find the vendor.
    Provide any fields to update: email, phone, company_name, display_name, vendor_1099, tax_id.
    """
    safe_name = vendor_name
    vendors = (
        (
            await qb_query(
                f"SELECT * FROM Vendor WHERE DisplayName = '{_q_escape(safe_name)}' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Vendor", [])
    )

    if not vendors:
        vendors = (
            (
                await qb_query(
                    f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Vendor", [])
        )

    if not vendors:
        return f"Error: Vendor '{vendor_name}' not found."
    if len(vendors) > 1:
        names = ", ".join(f"{v['DisplayName']} (ID:{v['Id']})" for v in vendors)
        return f"Multiple vendors match: {names}. Please be more specific."

    vendor = vendors[0]
    updates = {}

    if email:
        updates["PrimaryEmailAddr"] = {"Address": email}
    if phone:
        updates["PrimaryPhone"] = {"FreeFormNumber": phone}
    if company_name:
        updates["CompanyName"] = company_name
    if display_name:
        updates["DisplayName"] = display_name
    if vendor_1099:
        updates["Vendor1099"] = True
    if tax_id:
        updates["TaxIdentifier"] = tax_id

    if not updates:
        return f"No updates provided for vendor '{vendor_name}'."

    vendor.update(updates)
    result = await qb_request("POST", "vendor", json_body=vendor)
    updated = result.get("Vendor", {})

    if updated.get("Id"):
        fields_changed = ", ".join(updates.keys())
        _audit_log(
            "UPDATE_VENDOR",
            f"id={updated['Id']} name={updated.get('DisplayName', '')} fields={fields_changed}",
        )
        return f"✅ Vendor '{updated.get('DisplayName', vendor_name)}' (ID: {updated['Id']}) updated. Changed: {fields_changed}"
    return "Error: Update failed. Check the vendor name and try again."


@mcp.tool(annotations={"destructiveHint": True})
async def qb_update_customer(
    customer_name: str,
    email: str = "",
    phone: str = "",
    company_name: str = "",
    display_name: str = "",
) -> str:
    """Update an existing customer's details.
    customer_name: current display name to find the customer.
    Provide any fields to update: email, phone, company_name, display_name."""
    safe_name = customer_name
    customers = (
        (
            await qb_query(
                f"SELECT * FROM Customer WHERE DisplayName = '{_q_escape(safe_name)}' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Customer", [])
    )

    if not customers:
        customers = (
            (
                await qb_query(
                    f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Customer", [])
        )

    if not customers:
        return f"Error: Customer '{customer_name}' not found."
    if len(customers) > 1:
        names = ", ".join(f"{c['DisplayName']} (ID:{c['Id']})" for c in customers)
        return f"Multiple customers match: {names}. Please be more specific."

    customer = customers[0]
    updates = {}

    if email:
        updates["PrimaryEmailAddr"] = {"Address": email}
    if phone:
        updates["PrimaryPhone"] = {"FreeFormNumber": phone}
    if company_name:
        updates["CompanyName"] = company_name
    if display_name:
        updates["DisplayName"] = display_name

    if not updates:
        return f"No updates provided for customer '{customer_name}'."

    customer.update(updates)
    result = await qb_request("POST", "customer", json_body=customer)
    updated = result.get("Customer", {})

    if updated.get("Id"):
        fields_changed = ", ".join(updates.keys())
        _audit_log(
            "UPDATE_CUSTOMER",
            f"id={updated['Id']} name={updated.get('DisplayName', '')} fields={fields_changed}",
        )
        return f"✅ Customer '{updated.get('DisplayName', customer_name)}' (ID: {updated['Id']}) updated. Changed: {fields_changed}"
    return "Error: Update failed. Check the customer name and try again."


# ===================================================================
# NEW: Record Bill Payment / Invoice Payment
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_record_bill_payment(
    vendor_name: str,
    amount: float,
    bill_id: str = "",
    payment_account: str = "",
    date: str = "",
    memo: str = "",
) -> str:
    """Record a payment against a vendor bill (accounts payable).
    vendor_name: vendor who issued the bill. amount: payment amount.
    bill_id: specific bill ID to pay (optional — will find unpaid bills if omitted).
    payment_account: bank/CC account paying from (defaults to first bank account).
    date: YYYY-MM-DD (defaults to today). memo: optional note."""
    amount = _validate_amount(amount, "amount")
    if date:
        date = _validate_date(date, "date")
    else:
        date = datetime.now().strftime("%Y-%m-%d")

    # Find vendor
    safe_name = vendor_name
    vendors = (
        (
            await qb_query(
                f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Vendor", [])
    )
    if not vendors:
        return f"Error: Vendor '{vendor_name}' not found."
    vendor = vendors[0]

    # Find payment account
    if payment_account:
        safe_acct = payment_account.replace("'", "")
        accts = (
            (
                await qb_query(
                    f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(safe_acct)}%' AND AccountType IN ('Bank', 'Credit Card') MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Account", [])
        )
    else:
        accts = (
            (
                await qb_query(
                    "SELECT * FROM Account WHERE AccountType = 'Bank' AND Active = true MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Account", [])
        )

    if not accts:
        return "Error: No payment account found. Specify payment_account parameter."
    pay_acct = accts[0]

    # Find bill to pay
    if bill_id:
        bill_data = await qb_read("bill", bill_id)
        bill = bill_data.get("Bill", {})
        if not bill.get("Id"):
            return f"Error: Bill #{bill_id} not found."
    else:
        # Find unpaid bills for this vendor
        bills = (
            (
                await qb_query(
                    f"SELECT * FROM Bill WHERE VendorRef = '{vendor['Id']}' AND Balance > '0' MAXRESULTS 10"
                )
            )
            .get("QueryResponse", {})
            .get("Bill", [])
        )
        if not bills:
            return f"No unpaid bills found for vendor '{vendor_name}'."
        bill = bills[0]  # Pay the oldest unpaid bill

    bill_payment = {
        "VendorRef": {"value": vendor["Id"], "name": vendor.get("DisplayName", "")},
        "TotalAmt": amount,
        "PayType": "Check",
        "CheckPayment": {
            "BankAccountRef": {
                "value": pay_acct["Id"],
                "name": pay_acct.get("Name", ""),
            }
        },
        "TxnDate": date,
        "Line": [
            {"Amount": amount, "LinkedTxn": [{"TxnId": bill["Id"], "TxnType": "Bill"}]}
        ],
    }
    if memo:
        bill_payment["PrivateNote"] = memo

    result = await qb_request("POST", "billpayment", json_body=bill_payment)
    bp = result.get("BillPayment", {})

    if bp.get("Id"):
        _audit_log(
            "RECORD_BILL_PAYMENT",
            f"id={bp['Id']} vendor={vendor_name} amount={amount} bill={bill['Id']}",
        )
        return (
            f"✅ Bill payment recorded\n"
            f"  **Payment ID:** {bp['Id']} | **Amount:** {fmt(amount)}\n"
            f"  **Vendor:** {vendor_name} | **Bill:** #{bill['Id']}\n"
            f"  **From:** {pay_acct.get('Name', '?')} | **Date:** {date}"
        )
    return "Error: Bill payment creation failed."


@mcp.tool(annotations={"destructiveHint": True})
async def qb_record_invoice_payment(
    customer_name: str,
    amount: float,
    invoice_id: str = "",
    deposit_account: str = "",
    date: str = "",
    payment_method: str = "",
    memo: str = "",
) -> str:
    """Record a customer payment against an invoice (accounts receivable).
    customer_name: customer making payment. amount: payment amount.
    invoice_id: specific invoice ID (optional — will find unpaid invoices if omitted).
    deposit_account: bank account to deposit to (defaults to Undeposited Funds).
    date: YYYY-MM-DD (defaults to today). payment_method: Cash, Check, CreditCard, etc.
    """
    amount = _validate_amount(amount, "amount")
    if date:
        date = _validate_date(date, "date")
    else:
        date = datetime.now().strftime("%Y-%m-%d")

    # Find customer
    safe_name = customer_name
    customers = (
        (
            await qb_query(
                f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Customer", [])
    )
    if not customers:
        return f"Error: Customer '{customer_name}' not found."
    customer = customers[0]

    # Find invoice to apply payment
    if invoice_id:
        inv_data = await qb_read("invoice", invoice_id)
        invoice = inv_data.get("Invoice", {})
        if not invoice.get("Id"):
            return f"Error: Invoice #{invoice_id} not found."
    else:
        invoices = (
            (
                await qb_query(
                    f"SELECT * FROM Invoice WHERE CustomerRef = '{customer['Id']}' AND Balance > '0' MAXRESULTS 10"
                )
            )
            .get("QueryResponse", {})
            .get("Invoice", [])
        )
        if not invoices:
            return f"No unpaid invoices found for customer '{customer_name}'."
        invoice = invoices[0]

    payment = {
        "CustomerRef": {
            "value": customer["Id"],
            "name": customer.get("DisplayName", ""),
        },
        "TotalAmt": amount,
        "TxnDate": date,
        "Line": [
            {
                "Amount": amount,
                "LinkedTxn": [{"TxnId": invoice["Id"], "TxnType": "Invoice"}],
            }
        ],
    }

    if deposit_account:
        safe_acct = deposit_account.replace("'", "")
        accts = (
            (
                await qb_query(
                    f"SELECT * FROM Account WHERE Name LIKE '%{_q_escape(safe_acct)}%' AND AccountType = 'Bank' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("Account", [])
        )
        if accts:
            payment["DepositToAccountRef"] = {
                "value": accts[0]["Id"],
                "name": accts[0].get("Name", ""),
            }

    if payment_method:
        # Look up payment method
        pm_result = (
            (
                await qb_query(
                    f"SELECT * FROM PaymentMethod WHERE Name LIKE '%{_q_escape(payment_method)}%' MAXRESULTS 5"
                )
            )
            .get("QueryResponse", {})
            .get("PaymentMethod", [])
        )
        if pm_result:
            payment["PaymentMethodRef"] = {
                "value": pm_result[0]["Id"],
                "name": pm_result[0].get("Name", ""),
            }

    if memo:
        payment["PrivateNote"] = memo

    result = await qb_request("POST", "payment", json_body=payment)
    pmt = result.get("Payment", {})

    if pmt.get("Id"):
        _audit_log(
            "RECORD_INVOICE_PAYMENT",
            f"id={pmt['Id']} customer={customer_name} amount={amount} invoice={invoice['Id']}",
        )
        return (
            f"✅ Invoice payment recorded\n"
            f"  **Payment ID:** {pmt['Id']} | **Amount:** {fmt(amount)}\n"
            f"  **Customer:** {customer_name} | **Invoice:** #{invoice['Id']}\n"
            f"  **Date:** {date}"
        )
    return "Error: Payment creation failed."


# ===================================================================
# GETTING PAID — send invoices + chase overdue (Phase 5 slice 1)
# ===================================================================


def _invoice_line(inv: dict) -> str:
    """One-line summary of an invoice for send/reminder output."""
    bal = float(inv.get("Balance", 0) or 0)
    total = float(inv.get("TotalAmt", 0) or 0)
    due = inv.get("DueDate", "N/A")
    cust = inv.get("CustomerRef", {}).get("name", "?")
    status = "PAID" if bal == 0 else "OPEN"
    return (
        f"#{inv.get('DocNumber', inv.get('Id'))} · {cust} · {fmt(total)} "
        f"(balance {fmt(bal)}) · due {due} · {status}"
    )


async def _send_one_invoice(invoice_id: str, send_to: str = "") -> tuple[bool, str]:
    """Email a single invoice via QuickBooks' send endpoint. Returns (ok, note).
    send_to overrides the recipient; otherwise QuickBooks uses the invoice's
    BillEmail. QuickBooks sets EmailStatus to 'EmailSent' on success."""
    params = {"sendTo": send_to} if send_to else None
    try:
        resp = await qb_request(
            "POST", f"invoice/{invoice_id}/send", params=params, json_body=None
        )
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    inv = resp.get("Invoice", {})
    to = send_to or inv.get("BillEmail", {}).get("Address", "the customer on file")
    return True, f"emailed to {to} (status: {inv.get('EmailStatus', 'EmailSent')})"


@mcp.tool(annotations={"destructiveHint": True})
async def qb_send_invoice(invoice_id: str, send_to: str = "") -> str:
    """Email an existing invoice to the customer through QuickBooks. This sends a
    real email — it is confirm-gated. invoice_id: the QuickBooks invoice ID (from
    qb_list_invoices). send_to: optional email to override the invoice's saved
    BillEmail (comma-separate for several). Re-sending an open invoice is exactly
    how you send a payment reminder for a single customer."""
    invoice_id = _sanitize_input(invoice_id, "invoice_id")
    if _demo_active():
        return (
            f"🎭 *Demo Mode* — would email invoice {invoice_id} to "
            f"{send_to or 'the customer on file'} (no email sent in demo)."
        )
    try:
        inv = (await qb_read("invoice", invoice_id)).get("Invoice", {})
    except Exception:
        inv = {}
    if not inv:
        return f"Invoice {invoice_id} not found. Use qb_list_invoices to find the ID."
    if not send_to and not inv.get("BillEmail", {}).get("Address"):
        return (
            f"Invoice {invoice_id} has no email on file. Pass send_to='name@example.com', "
            "or add the customer's email in QuickBooks first."
        )
    ok, note = await _send_one_invoice(invoice_id, send_to)
    _audit_log("SEND_INVOICE", f"id={invoice_id} ok={ok}")
    if not ok:
        return f"⚠️ Could not send invoice {invoice_id}: {note}"
    return f"✅ Invoice {_invoice_line(inv)}\n  {note}"


@mcp.tool(annotations={"destructiveHint": True})
async def qb_send_payment_reminders(
    as_of_date: str = "", apply: bool = False, max_sends: int = 25
) -> str:
    """Chase overdue invoices: find every invoice past its due date with an open
    balance and re-email it as a reminder. DEFAULTS TO A PREVIEW — it lists who
    would be emailed and sends nothing until you re-run with apply=True (these are
    real customer emails; human confirms the batch). Skips invoices with no email
    on file (listed separately). as_of_date: YYYY-MM-DD overdue cutoff (default
    today); max_sends caps one batch."""
    from datetime import date as _date

    as_of = (
        _sanitize_input(as_of_date, "as_of_date") if as_of_date else str(_date.today())
    )
    if _demo_active():
        return (
            "🎭 *Demo Mode* — would preview/send overdue reminders (no email in demo)."
        )

    res = await qb_query_all(
        "SELECT * FROM Invoice WHERE Balance > '0' MAXRESULTS 1000"
    )
    invoices = res.get("QueryResponse", {}).get("Invoice", [])
    overdue = [
        i
        for i in invoices
        if i.get("DueDate")
        and i["DueDate"] < as_of
        and float(i.get("Balance", 0) or 0) > 0
    ]
    if not overdue:
        return f"No overdue invoices as of {as_of} — nothing to chase. 🎉"
    overdue.sort(key=lambda i: i.get("DueDate", ""))

    emailable = [i for i in overdue if i.get("BillEmail", {}).get("Address")]
    no_email = [i for i in overdue if not i.get("BillEmail", {}).get("Address")]
    total_open = sum(float(i.get("Balance", 0) or 0) for i in overdue)

    if not apply:
        lines = [
            f"## Overdue reminders — preview (as of {as_of})\n",
            f"**{len(overdue)} overdue invoices · {fmt(total_open)} open.** "
            "Nothing sent yet — re-run with apply=True to email the batch.\n",
            f"**Would email ({min(len(emailable), max_sends)}):**",
        ]
        for i in emailable[:max_sends]:
            to = i.get("BillEmail", {}).get("Address", "")
            lines.append(f"  - {_invoice_line(i)} → {to}")
        if len(emailable) > max_sends:
            lines.append(f"  … and {len(emailable) - max_sends} more beyond max_sends.")
        if no_email:
            lines.append(f"\n**No email on file ({len(no_email)}) — skipped:**")
            for i in no_email[:15]:
                lines.append(f"  - {_invoice_line(i)}")
            lines.append("  Add these customers' emails in QuickBooks to include them.")
        return "\n".join(lines)

    sent = failed = 0
    fail_notes = []
    for i in emailable[:max_sends]:
        ok, note = await _send_one_invoice(str(i.get("Id")))
        if ok:
            sent += 1
        else:
            failed += 1
            if len(fail_notes) < 5:
                fail_notes.append(f"  - #{i.get('DocNumber', i.get('Id'))}: {note}")
    _audit_log("SEND_REMINDERS", f"sent={sent} failed={failed} overdue={len(overdue)}")
    out = [
        f"## Overdue reminders sent (as of {as_of})\n",
        f"  Emailed: {sent}",
        *([f"  Failed: {failed}"] + fail_notes if failed else []),
        *(
            [f"  Beyond this batch: {len(emailable) - max_sends} — re-run to continue."]
            if len(emailable) > max_sends
            else []
        ),
        *([f"  Skipped (no email): {len(no_email)}"] if no_email else []),
    ]
    return "\n".join(out)


# ===================================================================
# NEW: Create Estimate
# ===================================================================


@mcp.tool(annotations={"destructiveHint": True})
async def qb_create_estimate(
    customer_name: str,
    line_items: str,
    expiration_date: str = "",
    memo: str = "",
    tax_code: str = "",
    tax_inclusive: bool = False,
) -> str:
    """Create a customer estimate/quote.
    customer_name: customer to quote. line_items: JSON string array
    [{"description": "Consulting", "amount": 5000}]. expiration_date: YYYY-MM-DD (optional).
    memo: internal note.
    Canada/global editions: tax_code applies a sales tax code to all lines, e.g. 'HST ON'; per-line override via 'tax_code' key in line_items JSON; tax_inclusive=True when amounts already include tax.
    """
    # Find customer
    safe_name = customer_name
    customers = (
        (
            await qb_query(
                f"SELECT * FROM Customer WHERE DisplayName LIKE '%{_q_escape(safe_name)}%' MAXRESULTS 5"
            )
        )
        .get("QueryResponse", {})
        .get("Customer", [])
    )
    if not customers:
        return f"Error: Customer '{customer_name}' not found. Create them first with qb_create_customer."
    customer = customers[0]

    try:
        items = json.loads(line_items)
    except (json.JSONDecodeError, TypeError):
        return 'Error: line_items must be valid JSON array. Example: [{"description": "Service", "amount": 100}]'

    if not isinstance(items, list) or not items:
        return "Error: line_items must be a non-empty array."

    region = (await _get_region())["region"]
    default_tax_id = None
    tax_cache: dict = {}
    if region != "US" and tax_code:
        try:
            default_tax_id, _ = await _resolve_tax_code(tax_code)
        except ValueError as e:
            return str(e)

    lines = []
    total = 0.0
    for i, item in enumerate(items):
        amt = float(item.get("amount", 0))
        total += amt
        line = {
            "DetailType": "SalesItemLineDetail",
            "Amount": amt,
            "Description": item.get("description", f"Line item {i+1}"),
            "SalesItemLineDetail": {
                "UnitPrice": amt,
                "Qty": 1,
            },
        }
        try:
            line_tax = await _line_tax_code_ref(item, region, tax_cache)
        except ValueError as e:
            return str(e)
        if line_tax:
            line["SalesItemLineDetail"]["TaxCodeRef"] = line_tax
        lines.append(line)

    if (
        region != "US"
        and not default_tax_id
        and not any("TaxCodeRef" in l["SalesItemLineDetail"] for l in lines)
    ):
        return _TAX_CODE_REQUIRED_MSG

    estimate = {
        "CustomerRef": {
            "value": customer["Id"],
            "name": customer.get("DisplayName", ""),
        },
        "Line": lines,
        "TxnDate": datetime.now().strftime("%Y-%m-%d"),
    }

    if expiration_date:
        estimate["ExpirationDate"] = _validate_date(expiration_date, "expiration_date")
    if memo:
        estimate["PrivateNote"] = memo
    _apply_global_tax(
        estimate, "Line", "SalesItemLineDetail", default_tax_id, tax_inclusive, region
    )

    result = await qb_request("POST", "estimate", json_body=estimate)
    est = result.get("Estimate", {})

    if est.get("Id"):
        _audit_log(
            "CREATE_ESTIMATE", f"id={est['Id']} customer={customer_name} total={total}"
        )
        return (
            f"✅ Estimate created\n"
            f"  **Estimate ID:** {est['Id']} | **Total:** {fmt(total)}\n"
            f"  **Customer:** {customer_name}\n"
            f"  **Line items:** {len(lines)}\n"
            f"  **Status:** Pending\n"
            f"  → Convert to invoice with `qb_convert_estimate_to_invoice` when accepted."
        )
    return "Error: Estimate creation failed."


# ===================================================================
# CANADA TAX SUITE — GST/HST, T2125, CCA, T4A, CRA INSTALMENTS
# ===================================================================
# Canadian counterparts to the US tax tools above (qb_schedule_c,
# qb_estimate_quarterly_tax, qb_depreciation_schedule,
# qb_1099_contractor_report). All amounts render in home currency (CAD).
# Sources for the constants below:
# - GST34 return lines (CRA): 101 total sales & revenue; 103/105 GST/HST
#   collected + adjustments; 106/108 input tax credits (ITCs);
#   109 net tax = line 105 - line 108.
# - ITA s.67.1: only 50% of the GST/HST on meals & entertainment is
#   claimable as an ITC.
# - Quick Method eligibility: taxable supplies (tax-included) <= $400,000
#   over the prior four fiscal quarters; accountants/bookkeepers/financial
#   consultants are ineligible. Remittance rates vary (e.g. ~3.6% for
#   services in 5% GST provinces, 8.8% for Ontario services) with a 1%
#   credit on the first $30,000 of eligible supplies.
# - T2125 Part 4 expense line numbers (CRA form T2125).
# - CCA classes/rates: Schedule II, Income Tax Regulations. Accelerated
#   Investment Incentive & immediate expensing: Budget 2025 / Bill C-15 —
#   property acquired on/after Jan 1 2025 and available for use before
#   2030 gets 1.5x the first-year rate with no half-year rule (some
#   M&P/clean-energy/ZEV property gets 100% immediate expensing);
#   phase-out 2030-2033.
# - CPP/CPP2: CRA payroll tables. 2026: 5.95% each (11.9% self-employed)
#   between the $3,500 exemption and YMPE $74,600; CPP2 4% each (8%
#   self-employed) between YMPE and YAMPE $85,000. 2025: YMPE $71,300,
#   YAMPE $81,200. Self-employed pay both halves; half of base CPP is
#   deductible.
# - CRA instalments (individuals): due Mar 15 / Jun 15 / Sep 15 / Dec 15;
#   required when net tax owing > $3,000 in the current year AND either
#   of the two prior years. GST/HST annual filers owing >= $3,000 pay
#   quarterly instalments one month after each fiscal quarter end.


def _purchase_meals_split(txn: dict) -> tuple:
    """(meals_amount, other_amount) across a purchase/bill's expense lines.

    Meals/entertainment lines are detected by AccountRef name (ITA s.67.1
    restricts the ITC on these to 50%)."""
    meals = other = 0.0
    for line in txn.get("Line", []):
        try:
            amt = float(line.get("Amount", 0) or 0)
        except (ValueError, TypeError):
            amt = 0.0
        detail = line.get("AccountBasedExpenseLineDetail") or {}
        name = ((detail.get("AccountRef") or {}).get("name") or "").lower()
        if "meal" in name or "entertain" in name:
            meals += amt
        else:
            other += amt
    return meals, other


@mcp.tool(annotations={"readOnlyHint": True})
@require_region(
    "CA",
    "Use qb_sales_tax_summary / qb_schedule_c for US sales tax and income tax prep.",
)
async def qb_gst_hst_return(
    start_date: str, end_date: str, agency_name: str = ""
) -> str:
    """Build a GST/HST (GST34) return workpaper for a filing period.
    Computes lines 101 (sales & revenue), 103/105 (GST/HST collected),
    106/108 (input tax credits, with the 50% meals & entertainment
    restriction), and 109 (net tax) from QuickBooks transactions, and also
    pulls the QuickBooks TaxSummary report when available.
    start_date/end_date: YYYY-MM-DD filing period. agency_name: tax agency
    (defaults to the Canada Revenue Agency entry)."""
    start_date = _validate_date(start_date, "start_date")
    end_date = _validate_date(end_date, "end_date")

    prov = (await _get_region()).get("subdivision", "")
    regime = _ca_regime(prov)

    lines = [
        "## GST/HST Return Workpaper (GST34)",
        f"**Filing period:** {start_date} to {end_date}",
    ]
    if regime:
        lines.append(f"**Province:** {_ca_regime_describe(prov)}")
    lines.append("")

    # ---- Resolve the tax agency for the reports/TaxSummary endpoint ----
    try:
        agencies = (
            (await qb_query_all("SELECT * FROM TaxAgency MAXRESULTS 1000"))
            .get("QueryResponse", {})
            .get("TaxAgency", [])
        )
    except Exception as e:
        logger.debug(f"TaxAgency query failed: {e}")
        agencies = []

    provincial_agencies = [
        a for a in agencies if _ca_agency_is_provincial(a.get("DisplayName") or "")
    ]
    pst_name = (regime or {}).get("pst_name", "PST/QST")

    agency = None
    if agency_name:
        wanted = agency_name.lower()
        matches = [
            a for a in agencies if wanted in (a.get("DisplayName") or "").lower()
        ]
        if not matches:
            names = ", ".join(a.get("DisplayName", "?") for a in agencies) or "(none)"
            return f"Tax agency '{agency_name}' not found. Available agencies: {names}"
        agency = matches[0]
    elif len(agencies) == 1 and not provincial_agencies:
        agency = agencies[0]
    else:
        cra = [
            a
            for a in agencies
            if any(
                k in (a.get("DisplayName") or "").lower()
                for k in ("canada revenue", "cra", "receiver general")
            )
        ]
        if cra:
            agency = cra[0]
        elif agencies:
            names = ", ".join(a.get("DisplayName", "?") for a in agencies)
            lines.append(
                f"*Multiple tax agencies found ({names}) — pass agency_name= "
                f"to pull the QuickBooks TaxSummary report for one of them.*\n"
            )

    for pa in provincial_agencies:
        lines.append(
            f"⚠️ {pst_name} amounts owed to {pa.get('DisplayName', '?')} are filed "
            f"separately with that agency — they do not belong on your GST34.\n"
        )

    # ---- QuickBooks TaxSummary report (non-US editions only) ----
    if agency is not None:
        try:
            rep = await qb_request(
                "GET",
                "reports/TaxSummary",
                params={
                    "start_date": start_date,
                    "end_date": end_date,
                    "agency_id": agency.get("Id"),
                },
            )
            rep_rows = rep.get("Rows", {}).get("Row", [])
            if rep_rows:
                lines.append(
                    f"### QuickBooks TaxSummary report — {agency.get('DisplayName', '?')}"
                )
                _parse_report_rows(rep_rows, lines)
                lines.append("")
        except Exception as e:
            logger.debug(f"reports/TaxSummary failed: {e}")
            lines.append(
                "*QuickBooks TaxSummary report unavailable for this "
                "period/agency — using transaction-derived figures below.*\n"
            )

    # ---- Transaction-derived workpaper (always computed) ----
    line_101 = 0.0  # sales & revenue (net of GST/HST)
    line_103 = 0.0  # GST/HST collected (TxnTaxDetail.TotalTax on sales docs)
    sales_count = 0
    for entity in ("Invoice", "SalesReceipt"):
        result = await qb_query_all(
            f"SELECT * FROM {entity} WHERE TxnDate >= '{start_date}' "
            f"AND TxnDate <= '{end_date}' MAXRESULTS 1000"
        )
        for txn in result.get("QueryResponse", {}).get(entity, []):
            total = float(txn.get("TotalAmt", 0) or 0)
            tax = float((txn.get("TxnTaxDetail") or {}).get("TotalTax", 0) or 0)
            line_101 += total - tax
            line_103 += tax
            sales_count += 1

    line_106 = 0.0  # ITCs (tax on purchases, after meals restriction)
    meals_restricted = 0.0  # disallowed half of meals & entertainment GST/HST
    purchase_count = 0
    for entity in ("Purchase", "Bill"):
        result = await qb_query_all(
            f"SELECT * FROM {entity} WHERE TxnDate >= '{start_date}' "
            f"AND TxnDate <= '{end_date}' MAXRESULTS 1000"
        )
        for txn in result.get("QueryResponse", {}).get(entity, []):
            tax = float((txn.get("TxnTaxDetail") or {}).get("TotalTax", 0) or 0)
            if tax == 0:
                continue
            purchase_count += 1
            meals, other = _purchase_meals_split(txn)
            if meals > 0 and (meals + other) > 0:
                # ITA s.67.1: only 50% of GST/HST on the meals portion is claimable
                claimable = tax * (
                    (other + _MEALS_ITC_FACTOR * meals) / (meals + other)
                )
                meals_restricted += tax - claimable
            else:
                claimable = tax
            line_106 += claimable

    line_105 = line_103  # 103 + adjustments (104) — none derived here
    line_108 = line_106  # 106 + adjustments (107) — none derived here
    line_109 = line_105 - line_108

    lines.append("### Transaction-derived return lines")
    lines.append(
        f"  Line 101 — Sales and other revenue (net of GST/HST): {fmt(line_101)}"
    )
    lines.append(f"  Line 103 — GST/HST collected or collectible: {fmt(line_103)}")
    lines.append(f"  Line 105 — Total GST/HST and adjustments: {fmt(line_105)}")
    lines.append(f"  Line 106 — Input tax credits (ITCs): {fmt(line_106)}")
    lines.append(f"  Line 108 — Total ITCs and adjustments: {fmt(line_108)}")
    lines.append(f"  **Line 109 — Net tax (105 − 108): {fmt(line_109)}**")
    lines.append(
        f"\n  Derived from {sales_count} sales documents and "
        f"{purchase_count} taxed purchase documents."
    )
    if meals_restricted > 0:
        lines.append(
            f"  Meals & entertainment ITC restriction applied (50% of "
            f"GST/HST disallowed): {fmt(meals_restricted)} excluded from line 106."
        )

    if regime and regime["regime"] in ("GST_PST", "GST_QST"):
        lines.append(
            f"\n⚠️ Transaction-derived line 103 sums each document's TotalTax, "
            f"which includes {regime['pst_name']} — only the GST portion belongs "
            f"on the GST34. Use the CRA-agency TaxSummary report figures above "
            f"for filing."
        )
    elif regime and sales_count >= 3 and line_101 > 0:
        expected = regime["hst"] if regime["regime"] == "HST" else regime["gst"]
        effective = line_103 / line_101
        if abs(effective - expected) > 0.2 * expected:
            label = "HST" if regime["regime"] == "HST" else "GST"
            lines.append(
                f"\n⚠️ Collected tax averages {effective * 100:.1f}% of sales but "
                f"{prov} {label} is {expected * 100:g}% — check the tax codes on "
                f"your sales documents (run qb_list_tax_codes)."
            )

    # ---- Tax payments recorded against filed returns ----
    # Filed returns aren't exposed by the API; TaxPayment (CA/AU/UK) records
    # payments against them.
    tax_payments = []
    try:
        tp_result = await qb_query_all("SELECT * FROM TaxPayment MAXRESULTS 300")
        for tp in tp_result.get("QueryResponse", {}).get("TaxPayment", []):
            pay_date = tp.get("PaymentDate") or tp.get("TxnDate") or ""
            if start_date <= pay_date <= end_date:
                tax_payments.append(tp)
    except Exception as e:
        logger.debug(f"TaxPayment query failed: {e}")

    if tax_payments:
        lines.append("\n### Tax payments in period")
        for tp in tax_payments:
            amt = tp.get("PaymentAmount", tp.get("TotalAmt", 0))
            date = tp.get("PaymentDate") or tp.get("TxnDate") or "?"
            refund = " (refund)" if tp.get("Refund") else ""
            lines.append(f"  - {date}: {fmt(float(amt or 0))}{refund}")

    # ---- Quick Method eligibility note ----
    lines.append("\n### Quick Method note")
    if line_101 + line_103 <= _GST_QUICK_METHOD_LIMIT:
        lines.append(
            f"  Taxable supplies in this period ({fmt(line_101 + line_103)} tax-included) are "
            f"within the {fmt(_GST_QUICK_METHOD_LIMIT)} Quick Method limit (measured over the "
            f"prior four fiscal quarters) — you may be eligible to elect the Quick Method "
            f"(e.g. ~3.6% remittance for services in 5% GST provinces, 8.8% for Ontario "
            f"services, with a 1% credit on the first {fmt(_GST_QUICK_METHOD_CREDIT_BASE)} of "
            f"supplies). Accountants, bookkeepers, and financial consultants are ineligible."
        )
    else:
        lines.append(
            f"  Taxable supplies exceed the {fmt(_GST_QUICK_METHOD_LIMIT)} Quick Method "
            f"eligibility limit — regular method applies."
        )

    if regime and regime["regime"] == "GST_QST":
        lines.append(
            "\n*Québec: the GST is administered by Revenu Québec — file the "
            "combined GST/QST return (FPZ-500). The line mapping above still "
            "applies to the GST portion.*"
        )

    lines.append(f"\n---\n⚠️ {_GST_WORKPAPER_FOOTER}")
    _audit_log(
        "GST_HST_RETURN", f"period={start_date}/{end_date} net_tax={fmt(line_109)}"
    )
    return "\n".join(lines) + tax_data_footer()


@mcp.tool(annotations={"readOnlyHint": True})
@require_region(
    "CA", "Use qb_schedule_c / qb_schedule_c_detailed for the IRS Schedule C."
)
async def qb_t2125_summary(year: int = 0) -> str:
    """Generate a CRA T2125 (Statement of Business or Professional Activities)
    line-by-line mapping for a tax year. Maps QuickBooks expense accounts to
    T2125 Part 4 lines (8521 Advertising, 8523 Meals at 50%, 8910 Rent, ...)
    the way qb_schedule_c maps to Schedule C. year: e.g. 2025 (default: current year).
    """
    from datetime import date as _date

    year = int(year) or _date.today().year
    start = f"{year}-01-01"
    end = f"{year}-12-31"

    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={
            "start_date": start,
            "end_date": end,
            "summarize_column_by": "Total",
        },
    )

    # Shared extractor: reconciles at every tree level, so amounts posted
    # directly to a PARENT account are captured (not just leaves) — same fix as
    # Schedule C. Keeps the two jurisdictions on one code path.
    expense_dict = _extract_pl_expense_accounts(result)

    # Chart maps (P&L rows carry only names): subtype for classification, FQN so
    # home-office sub-accounts are caught by parent chain. Income split correctly —
    # Sales/fees → gross sales; refunds → reduce it; interest & other income →
    # its own line. The old loop let 'Total Other Income' overwrite 'Total Income'.
    name_sub, name_fqn = await _chart_maps()
    gross_receipts, returns_allow, _cogs, other_income = _pl_income_breakdown(
        result, name_sub
    )
    net_sales = round(gross_receipts - returns_allow, 2)
    gross_business_income = round(net_sales + other_income, 2)

    # Expenses: classify → ALLOCATE (taxpayer %) → LIMIT (statutory %) — one code
    # path with Schedule C. Home-office costs route to line 9945 (business-use-of-
    # home) with the loss limitation + carryforward; the motor-vehicle line (9281)
    # takes the business-use %; meals (8523) are 50% (ITA s.67.1).
    profile = await _get_allocation_profile(int(year))
    res = _map_expenses_to_schedule_c(
        expense_dict, name_sub, profile, name_fqn, jurisdiction="CA"
    )
    pl_total = _pl_expense_total(result)
    unmapped = [
        acct[0]
        for d in res["lines"].values()
        if d.get("line") == "9270"
        for acct in d["accounts"]
    ]

    lines = [f"## CRA T2125 — Statement of Business Activities — {year}\n"]
    lines.append("### Income")
    lines.append(
        f"  Line 8000 — Gross sales, commissions or fees: {fmt(gross_receipts)}"
    )
    if returns_allow:
        lines.append(
            f"  Line 8000a — Returns, allowances & discounts: ({fmt(returns_allow)})"
        )
        lines.append(f"  Net sales: {fmt(net_sales)}")
    if other_income:
        lines.append(
            f"  Line 8230 — Other income (interest, etc.): {fmt(other_income)}"
        )
        lines.append(
            "    *Interest/investment income may be reportable on Schedule 4 "
            "(T5), not T2125 — confirm it is business income before including.*"
        )
    lines.append(f"  Line 8299 — Gross business income: {fmt(gross_business_income)}")
    lines.append(
        "  *GST/HST registrants: report revenue net of GST/HST collected "
        "(QuickBooks sales figures above exclude tax when tax codes are used).*\n"
    )

    # Part 4 expenses via the shared renderer — allocation (business-use %),
    # statutory 50% meals, business-use-of-home (line 9945) with the loss limit +
    # carryforward, totals (9368 / 9369), non-deductibles, and the "needs a
    # business-use %" warning. Same engine as Schedule C; conservation enforced.
    net = _render_schedule_c_expenses(
        res,
        profile,
        int(year),
        gross_business_income,
        pl_total,
        lines,
        jurisdiction="CA",
    )

    lines.append(
        "\n**Line 9936 — Capital cost allowance (CCA):** not computed here — "
        "run qb_cca_schedule for the class-by-class UCC schedule."
    )
    if not res["home_indirect"]:
        lines.append(
            "**Line 9945 — Business-use-of-home:** none detected in the books. If you "
            "work from home, book the home costs (or designate them with "
            "qb_allocation_profile) — must be your principal place of business OR used "
            "regularly to meet clients; prorate by area; cannot create or increase a "
            "loss (excess carries forward)."
        )

    if unmapped:
        lines.append(
            f"\n*Unmapped accounts placed on line 9270 — review: "
            f"{', '.join(sorted(set(unmapped)))}*"
        )

    lines.extend(
        [
            "\n### Filing deadlines",
            "  - T1 return (self-employed): June 15",
            "  - Balance owing due: April 30",
            "  - Meals & entertainment: only 50% deductible (line 8523, ITA s.67.1)",
            "\n*Workpaper only — verify mappings with your accountant before filing.*",
        ]
    )

    _audit_log(
        "T2125_SUMMARY",
        f"year={year} income={fmt(gross_business_income)} " f"net={fmt(net)}",
    )
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("CA", "US corporations file an 1120-S / 1120 — not a T2.")
async def qb_t2_summary(year: int = 0) -> str:
    """CRA T2 (corporation income tax) WORKPAPER for a tax year: a GIFI-coded
    Schedule 125 income statement built from the books, plus a Schedule 1
    book-to-tax reconciliation (add back book amortization on line 104 and the
    50% non-deductible half of meals & entertainment on line 121 per ITA s.67.1;
    deduct capital cost allowance on line 403 from Schedule 8 / qb_cca_schedule)
    ending at net income for income tax purposes. This prepares the records your
    accountant files the T2 from — AccountingQB never files, and no corporate
    tax-liability figure is computed. Requires the entity declaration
    (qb_allocation_profile: entity_type='corporation') — entity type is never
    guessed. year: e.g. 2025 (default: current year)."""
    import re as _re
    from datetime import date as _date

    year = int(year) or _date.today().year
    start = f"{year}-01-01"
    end = f"{year}-12-31"

    profile = await _get_allocation_profile(year)
    ent = profile.get("entity") or {}
    if ent.get("type") != "corporation":
        return (
            f"## CRA T2 Workpaper — {year}\n\n"
            "This company isn't declared as a corporation, and entity type is "
            "never guessed. If it is incorporated (files a T2), declare it first:\n\n"
            "  qb_allocation_profile(tax_year=" + str(year) + ", "
            "entity_type='corporation')\n\n"
            "Then re-run. (Unincorporated sole proprietors / partnerships use "
            "qb_t2125_summary instead.)"
        )

    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={"start_date": start, "end_date": end, "summarize_column_by": "Total"},
    )
    name_sub, _name_fqn = await _chart_maps()

    # Income (Schedule 125): gross revenue + other income, via the shared,
    # jurisdiction-neutral P&L breakdown. COGS is captured here (and excluded
    # from the operating-expense extractor), so there is no double count.
    gross, returns_allow, cogs, other_income = _pl_income_breakdown(result, name_sub)
    net_sales = round(gross - returns_allow, 2)
    total_revenue = round(net_sales + other_income, 2)

    # Expenses (Schedule 125): classify each account onto its GIFI line. The
    # corporate difference vs. T2125 — meals and book amortization are reported
    # in FULL here (the financial statements); their tax restrictions are
    # Schedule 1 ADD-BACKS, never applied on Schedule 125.
    expense_accounts = _extract_pl_expense_accounts(result)
    t2cat = _CATALOG_T2()
    gifi: dict = {}  # line -> {"total", "accounts": [(name, amt)]}
    meals_total = 0.0
    amortization_total = 0.0
    nonded_review: list = []  # corporate items to flag for review, never guessed

    def _post(line, name, amt):
        b = gifi.setdefault(line, {"total": 0.0, "accounts": []})
        b["total"] = round(b["total"] + amt, 2)
        b["accounts"].append((name, amt))

    _amort = _re.compile(r"\b(depreciation|amortization|amortisation)\b", _re.I)

    for name, amt in sorted(expense_accounts.items()):
        amt = abs(amt)
        subtype = name_sub.get(name, "")
        # Book amortization/depreciation → GIFI 8670; added back on Schedule 1.
        if (
            _amort.search(name)
            or "Depreciation" in subtype
            or "Amortization" in subtype
        ):
            amortization_total += amt
            _post("8670", name, amt)
            continue
        line, _desc, flags = classify_account(name, subtype, "CA")
        if line == "8523":  # meals & entertainment — full here, 50% add-back on S1
            meals_total += amt
        if "nondeductible" in flags:
            # CA 'NONDED' (e.g. charitable) is still a real BOOK expense — keep it
            # in book income under Other expenses (9270) so net income is correct,
            # and flag it; corporate charitable is a separate T2 deduction.
            nonded_review.append((name, amt))
            line = "9270"
        _post(line, name, amt)

    total_expenses = round(sum(b["total"] for b in gifi.values()), 2)
    book_net_income = round(total_revenue - cogs - total_expenses, 2)

    def _gifi_desc(line):
        return t2cat.get(line, {}).get("desc", "Other expenses")

    # --- Schedule 125 — income statement ---------------------------------
    lines = [
        f"## CRA T2 Workpaper — {year}",
        f"**Period:** {start} to {end} · entity declared **corporation**",
        "**Workpaper to prepare your records — AccountingQB never files.** Your "
        "accountant files the T2 from these GIFI-coded records; no corporate "
        "tax-liability figure is computed here.\n",
        "### Schedule 125 — Income statement (GIFI)",
        f"  Line 8000 — Sales/revenue: {fmt(gross)}",
    ]
    if returns_allow:
        lines.append(
            f"  Line 8000a — Returns, allowances & discounts: ({fmt(returns_allow)})"
        )
    if cogs:
        lines.append(f"  Cost of goods sold: {fmt(cogs)}")
    if other_income:
        lines.append(
            f"  Line 8230 — Other income (interest, etc.): {fmt(other_income)}"
        )
    lines.append(f"  **Line 8299 — Total revenue: {fmt(total_revenue)}**\n")
    lines.append("  Operating expenses:")
    for line in sorted(gifi, key=lambda x: int(x) if x.isdigit() else 10**9):
        b = gifi[line]
        lines.append(f"  Line {line} — {_gifi_desc(line)}: {fmt(b['total'])}")
        for nm, amt in b["accounts"]:
            lines.append(f"    - {nm}: {fmt(amt)}")
    lines.append(f"  **Line 9368 — Total operating expenses: {fmt(total_expenses)}**")
    lines.append(
        f"  **Line 9999 — Net income/(loss) per financial statements: "
        f"{fmt(book_net_income)}**\n"
    )
    lines.append(
        "  *GST/HST registrants: revenue above is net of GST/HST collected when "
        "tax codes are used.*\n"
    )

    # --- Schedule 1 — net income for income tax purposes ------------------
    meals_factor, meals_cite = line_limitation("8523", "CA")  # 0.50, ITA s.67.1
    meals_addback = round(meals_total * (1 - meals_factor), 2)
    subtotal = round(book_net_income + amortization_total + meals_addback, 2)
    lines.append("### Schedule 1 — Net income (loss) for income tax purposes")
    lines.append(
        f"  Net income/(loss) per financial statements (GIFI 9999): "
        f"{fmt(book_net_income)}"
    )
    lines.append("  **Add (book-only / non-deductible amounts):**")
    if amortization_total:
        lines.append(
            f"    Line 104 — Amortization of tangible assets "
            f"(book, added back): {fmt(amortization_total)}"
        )
    if meals_addback:
        lines.append(
            f"    Line 121 — Non-deductible meals & entertainment "
            f"({(1 - meals_factor):.0%} of {fmt(meals_total)}, {meals_cite}): "
            f"{fmt(meals_addback)}"
        )
    if not amortization_total and not meals_addback:
        lines.append("    (none detected in the books)")
    lines.append(f"  Subtotal before CCA: {fmt(subtotal)}")
    lines.append("  **Deduct:**")
    lines.append(
        "    Line 403 — Capital cost allowance (Schedule 8): run "
        "**qb_cca_schedule** for the class-by-class CCA total, then subtract it "
        "here. (Not computed — CCA needs your asset classes/acquisition dates.)"
    )
    lines.append(
        f"  **Net income/(loss) for income tax purposes (T2 line 300): "
        f"{fmt(subtotal)} − CCA (line 403)**"
    )
    if amortization_total:
        lines.append(
            "\n*Book amortization is added back (line 104) because it is not "
            "deductible for tax; CCA (line 403, from Schedule 8) is the tax "
            "equivalent of depreciation.*"
        )
    if nonded_review:
        names = ", ".join(sorted({n for n, _a in nonded_review}))
        lines.append(
            f"\n*Review — {names}: corporate charitable donations are a separate "
            f"T2 deduction (line 311, limited to 75% of net income), not a "
            f"Schedule 1 add-back — confirm the treatment with your accountant.*"
        )
    lines.append(
        "\n*Workpaper only — verify the GIFI mapping and every Schedule 1 "
        "adjustment with your accountant; AccountingQB prepares records and never "
        "files the T2.*"
    )

    _audit_log(
        "T2_SUMMARY",
        f"year={year} revenue={fmt(total_revenue)} book_net={fmt(book_net_income)}",
    )
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("CA", "Use qb_depreciation_schedule for Section 179 / MACRS.")
async def qb_cca_schedule(assets_json: str = "", year: int = 0) -> str:
    """Compute a Capital Cost Allowance (CCA) schedule by class (T2125 Area A).
    Declining-balance CCA with the half-year rule, Accelerated Investment
    Incentive (1.5x first-year rate, no half-year, for property acquired on or
    after Jan 1 2025), and the Class 10.1 / Class 54 cost ceilings.
    assets_json: JSON array [{"name": "MacBook", "cost": 3000, "class": "50",
    "acquired": "YYYY-MM-DD", "ucc_opening": 1200 (optional)}].
    Call with no arguments first to list fixed-asset accounts as candidates.
    year: CCA claim year (defaults to the current year)."""
    if not year:
        year = datetime.now().year

    if not assets_json.strip():
        # Pull fixed-asset accounts as candidates (mirrors qb_depreciation_schedule)
        result = await qb_query_all(
            "SELECT * FROM Account WHERE AccountType = 'Fixed Asset' MAXRESULTS 200"
        )
        acct_list = result.get("QueryResponse", {}).get("Account", [])
        lines = [f"## CCA Schedule — {year} (setup)\n"]
        if acct_list:
            lines.append("Fixed-asset accounts found in QuickBooks (candidates):")
            for a in acct_list:
                bal = float(a.get("CurrentBalance", 0) or 0)
                lines.append(f"  - {a.get('Name', '?')}: {fmt(bal)}")
        else:
            lines.append("No fixed-asset accounts found in QuickBooks.")
        lines.append(
            "\nQuickBooks doesn't track CCA class or acquisition dates, so pass "
            "assets_json to compute the schedule, e.g.:\n"
            '`[{"name": "MacBook Pro", "cost": 3000, "class": "50", '
            '"acquired": "2026-02-01"}, {"name": "Car", "cost": 45000, '
            '"class": "10.1", "acquired": "2025-06-15"}]`\n'
            "Optional `ucc_opening` overrides the opening UCC for assets "
            "acquired in earlier years.\n\n### CCA classes"
        )
        for cls, (rate, desc) in _CCA_CLASSES.items():
            lines.append(f"  - Class {cls} ({rate * 100:g}%): {desc}")
        return "\n".join(lines)

    try:
        assets = json.loads(assets_json)
        assert isinstance(assets, list) and assets
    except (json.JSONDecodeError, AssertionError):
        return (
            "Error: assets_json must be a non-empty JSON array like "
            '[{"name": "MacBook", "cost": 3000, "class": "50", '
            '"acquired": "2026-02-01"}]'
        )

    from collections import defaultdict

    by_class = defaultdict(list)
    for a in assets:
        cls = str(a.get("class", "")).strip()
        if cls not in _CCA_CLASSES:
            return (
                f"Error: unknown CCA class '{cls}'. Supported classes: "
                f"{', '.join(_CCA_CLASSES)}"
            )
        by_class[cls].append(a)

    lines = [f"## CCA Schedule — {year}\n"]
    lines.append(
        "| Class | Asset | Cost (capped) | Opening UCC | CCA {0} | Closing UCC |".format(
            year
        )
    )
    lines.append("|---|---|---|---|---|---|")

    total_cca = 0.0
    ceiling_notes = []
    for cls in sorted(by_class, key=float):
        rate, _desc = _CCA_CLASSES[cls]
        for a in by_class[cls]:
            name = a.get("name", "?")
            try:
                cost = float(a.get("cost", 0))
                acq_year = int(str(a.get("acquired", ""))[:4])
            except (ValueError, TypeError):
                return (
                    f"Error: asset '{name}' needs numeric cost and acquired=YYYY-MM-DD."
                )
            if acq_year > year:
                continue

            # Cost ceilings (full 2001+ acquisition-year history in the registry)
            capped_cost = cost
            if cls == "10.1":
                try:
                    ceiling, _c_note = tax_value_or_latest(
                        "CLASS_10_1_CEILING", acq_year
                    )
                except TaxDataError as e:
                    return str(e)
                if _c_note:
                    ceiling_notes.append(_c_note)
                if cost > ceiling:
                    capped_cost = ceiling
                    ceiling_notes.append(
                        f"{name}: Class 10.1 cost capped at {fmt(ceiling)} "
                        f"({acq_year} ceiling, plus GST/HST/PST on that amount)."
                    )
            elif cls == "54" and cost > _CLASS_54_ZEV_CEILING:
                capped_cost = _CLASS_54_ZEV_CEILING
                ceiling_notes.append(
                    f"{name}: Class 54 ZEV cost capped at {fmt(_CLASS_54_ZEV_CEILING)}."
                )

            # UCC simulation from acquisition year to the claim year.
            # Year 1: AII (1.5x rate, no half-year) for property acquired on or
            # after Jan 1 2025 (and available for use before 2030); otherwise
            # the half-year rule (half the net addition gets the rate).
            if a.get("ucc_opening") is not None:
                opening = float(a["ucc_opening"])
                cca = opening * rate
            else:
                ucc = capped_cost
                cca = 0.0
                opening = capped_cost
                for y in range(acq_year, year + 1):
                    opening = ucc
                    if y == acq_year:
                        if acq_year >= _AII_START_YEAR:
                            cca = ucc * rate * _AII_FIRST_YEAR_FACTOR
                        else:
                            cca = ucc * rate * 0.5  # half-year rule
                        cca = min(cca, ucc)
                    else:
                        cca = ucc * rate
                    ucc -= cca
            closing = opening - cca
            total_cca += cca

            lines.append(
                f"| {cls} ({rate * 100:g}%) | {name} | {fmt(capped_cost)} | "
                f"{fmt(opening)} | {fmt(cca)} | {fmt(closing)} |"
            )

    lines.append(f"\n**Total CCA claim (line 9936): {fmt(total_cca)}**")
    if ceiling_notes:
        lines.append("")
        for n in ceiling_notes:
            lines.append(f"  - {n}")

    lines.extend(
        [
            "\n### Rules applied",
            f"  - Half-year rule: half the net addition gets the class rate in year 1 "
            f"(pre-{_AII_START_YEAR} acquisitions).",
            f"  - Accelerated Investment Incentive (Budget 2025 / Bill C-15): property "
            f"acquired on/after Jan 1 {_AII_START_YEAR} and available for use before 2030 "
            f"gets {_AII_FIRST_YEAR_FACTOR}x the first-year rate with no half-year rule; "
            f"phase-out 2030-2033.",
            "  - Class 10.1: no terminal loss; half-year CCA allowed in the year of sale.",
            "\n*Verify with your accountant — 100% immediate expensing may apply to "
            "eligible manufacturing & processing, clean-energy, and zero-emission "
            "vehicle property.*",
        ]
    )

    _audit_log("CCA_SCHEDULE", f"year={year} assets={len(assets)} cca={fmt(total_cca)}")
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("CA", "Use qb_1099_contractor_report for IRS 1099-NEC prep.")
async def qb_t4a_contractor_report(year: int) -> str:
    """Generate T4A (box 048 — fees for services) contractor reporting data for
    a calendar year. Lists vendors paid for services, flags missing business
    numbers (BN) and addresses, and notes the T5018 regime for construction.
    year: calendar year, e.g. 2025."""
    start = f"{year}-01-01"
    end = f"{year}-12-31"

    vendor_result = await qb_query_all("SELECT * FROM Vendor MAXRESULTS 500")
    vendors = vendor_result.get("QueryResponse", {}).get("Vendor", [])
    if not vendors:
        return "No vendors found."

    purchase_result = await qb_query_all(
        f"SELECT * FROM Purchase WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
    )
    purchases = purchase_result.get("QueryResponse", {}).get("Purchase", [])

    bill_result = await qb_query_all(
        f"SELECT * FROM Bill WHERE TxnDate >= '{start}' AND TxnDate <= '{end}' MAXRESULTS 1000"
    )
    bills = bill_result.get("QueryResponse", {}).get("Bill", [])

    vendor_map = {}
    for v in vendors:
        vid = v.get("Id", "")
        addr = v.get("BillAddr", {})
        parts = [
            addr.get("Line1", ""),
            addr.get("City", ""),
            addr.get("CountrySubDivisionCode", ""),
            addr.get("PostalCode", ""),
        ]
        vendor_map[vid] = {
            "name": v.get("DisplayName", "?"),
            "company": v.get("CompanyName", ""),
            "bn": v.get("TaxIdentifier", ""),
            "email": v.get("PrimaryEmailAddr", {}).get("Address", ""),
            "address": ", ".join(p for p in parts if p),
            "total_paid": 0.0,
            "payment_count": 0,
        }

    for p in purchases:
        vid = p.get("EntityRef", {}).get("value", "")
        if vid in vendor_map:
            vendor_map[vid]["total_paid"] += float(p.get("TotalAmt", 0) or 0)
            vendor_map[vid]["payment_count"] += 1

    for b in bills:
        vid = b.get("VendorRef", {}).get("value", "")
        if vid in vendor_map:
            vendor_map[vid]["total_paid"] += float(b.get("TotalAmt", 0) or 0)
            vendor_map[vid]["payment_count"] += 1

    reportable = [
        v for v in vendor_map.values() if v["total_paid"] >= _T4A_ADMIN_THRESHOLD
    ]
    below = [
        v for v in vendor_map.values() if 0 < v["total_paid"] < _T4A_ADMIN_THRESHOLD
    ]
    reportable.sort(key=lambda x: x["total_paid"], reverse=True)

    lines = [
        f"## T4A Contractor Report (box 048 — fees for services) — {year}",
        f"**Threshold shown:** {fmt(_T4A_ADMIN_THRESHOLD)} (no legislated minimum for "
        f"box 048 — the {fmt(_T4A_ADMIN_THRESHOLD)} cutoff is common CRA administrative practice)",
        f"**Vendors at/above threshold:** {len(reportable)}\n",
    ]

    grand_total = 0.0
    missing_bn = missing_addr = 0
    for i, v in enumerate(reportable, 1):
        grand_total += v["total_paid"]
        if not v["bn"]:
            missing_bn += 1
        if not v["address"]:
            missing_addr += 1
        lines.append(f"### {i}. {v['name']}")
        lines.append(
            f"  **Total Paid:** {fmt(v['total_paid'])} ({v['payment_count']} payments)"
        )
        lines.append(
            f"  **BN/SIN Status:** {'✅ On file' if v['bn'] else '⚠️ MISSING'}"
        )
        if v["company"]:
            lines.append(f"  **Company:** {v['company']}")
        lines.append(
            f"  **Address:** {v['address'] or '⚠️ MISSING — needed for the T4A slip'}"
        )
        if v["email"]:
            lines.append(f"  **Email:** {v['email']}")
        lines.append("")

    lines.extend(
        [
            "---",
            "### Summary",
            f"  Total reportable payments: {fmt(grand_total)}",
            f"  Vendors needing a T4A slip: {len(reportable)}",
            f"  Missing BN/SIN: {missing_bn} | Missing address: {missing_addr}",
            f"  Vendors below {fmt(_T4A_ADMIN_THRESHOLD)} (usually not slipped): {len(below)}",
            "",
            "### Filing notes",
            "  - Report fees for services in **box 048** of the T4A (amounts exclude GST/HST).",
            f"  - T4A slips and summary are due the **last day of February {year + 1}**.",
            "  - Construction businesses: file **T5018** slips instead — report ALL "
            "subcontractor payments with no minimum threshold.",
            "  - Exclude payments for goods only; box 048 covers services.",
            "\n*Verify recipient details and slip requirements with your accountant.*",
        ]
    )

    _audit_log(
        "T4A_REPORT", f"year={year} vendors={len(reportable)} total={fmt(grand_total)}"
    )
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
@require_region("CA", "Use qb_estimate_quarterly_tax for US federal/state estimates.")
async def qb_estimate_instalments(year: int = 0, province: str = "") -> str:
    """Estimate CRA tax instalments and CPP for a self-employed Canadian based
    on YTD P&L. CPP/CPP2 (2025/2026 YMPE/YAMPE) is exact; income tax uses
    approximate 2025/2026 brackets plus a flat provincial factor — a rough
    planning estimate only. province: two-letter code (ON, BC, AB, QC, ...)."""
    from datetime import date

    today = date.today()
    if not year:
        year = today.year
    province = (province or "ON").strip().upper()

    start = f"{year}-01-01"
    end = min(today.strftime("%Y-%m-%d"), f"{year}-12-31")

    result = await qb_request(
        "GET",
        "reports/ProfitAndLoss",
        params={
            "start_date": start,
            "end_date": end,
        },
    )

    # Income split correctly (never let 'Other Income' overwrite Sales); sum
    # expenses across both 'Total Expenses' and 'Total Other Expenses'.
    gr, ret, cogs, oth = _pl_income_breakdown(result)
    total_income = round(gr - ret - cogs + oth, 2)
    total_expenses = 0.0
    for section in result.get("Rows", {}).get("Row", []):
        cols = section.get("Summary", {}).get("ColData", [])
        if len(cols) >= 2:
            label = cols[0].get("value", "").lower()
            try:
                val = float(cols[-1].get("value", "0") or 0)
            except (ValueError, TypeError):
                val = 0.0
            if "expense" in label and "net" not in label:
                total_expenses += abs(val)

    net_income = round(total_income - total_expenses, 2)

    # ---- CPP (exact for 2025/2026) ----
    params = _CPP_PARAMS.get(year)
    cpp_year_note = ""
    if params is None:
        params = _CPP_PARAMS[max(_CPP_PARAMS)]
        cpp_year_note = f" (using {max(_CPP_PARAMS)} ceilings — {year} not tabulated)"
    ympe, yampe = params["ympe"], params["yampe"]
    # Per-year self-employed first-tier rate (CRA cut the base rate for 2027,
    # so 2027 is 11.5% vs 11.9% earlier); fall back to the flat default.
    rate_self = params.get("rate_self", _CPP_RATE_SELF)

    pensionable = max(0.0, net_income)
    base_cpp = max(0.0, min(pensionable, ympe) - _CPP_BASIC_EXEMPTION) * rate_self
    cpp2 = max(0.0, min(pensionable, yampe) - ympe) * _CPP2_RATE_SELF
    cpp_total = base_cpp + cpp2

    # ---- Income tax (APPROXIMATE) ----
    # Rough: deduct half of base CPP (employer share) and the basic personal
    # amount, then run approximate federal brackets + a flat provincial factor.
    taxable = max(0.0, net_income - base_cpp / 2 - _CA_BPA_APPROX)
    federal_tax = 0.0
    prev_cap = 0.0
    for cap, rate in _CA_FED_BRACKETS_APPROX:
        if taxable <= prev_cap:
            break
        federal_tax += (min(taxable, cap) - prev_cap) * rate
        prev_cap = cap

    prov_rate = _CA_PROV_FLAT_APPROX.get(province, 0.10)
    prov_tax = taxable * prov_rate

    total_annual = federal_tax + prov_tax + cpp_total
    quarterly = total_annual / 4

    lines = [f"## CRA Instalment Estimate — {year}\n"]
    lines.append(
        f"**YTD Net self-employment income:** {fmt(net_income)} ({start} to {end})"
    )
    lines.append(f"**Province:** {province}\n")

    lines.append(f"### CPP (self-employed — both halves){cpp_year_note}")
    lines.append(
        f"  Base CPP: {fmt(base_cpp)} — 11.9% on earnings between "
        f"{fmt(_CPP_BASIC_EXEMPTION)} and YMPE {fmt(ympe)}"
    )
    lines.append(
        f"  CPP2: {fmt(cpp2)} — 8% on earnings between YMPE {fmt(ympe)} "
        f"and YAMPE {fmt(yampe)}"
    )
    lines.append(
        f"  **Total CPP: {fmt(cpp_total)}** (half of base CPP — "
        f"{fmt(base_cpp / 2)} — is deductible)\n"
    )

    lines.append("### Income tax (approximate 2025/2026 brackets)")
    lines.append(f"  Federal (approx.): {fmt(federal_tax)}")
    lines.append(
        f"  {province} provincial (flat ~{prov_rate * 100:g}%, approx.): {fmt(prov_tax)}"
    )
    if province == "QC":
        lines.append(
            "  *Québec: Revenu Québec collects its own tax and requires "
            "separate provincial instalments (form TP-1026.A-V; the "
            "federal instalment threshold is $1,800 for Québec residents); "
            "QPP replaces CPP — QPP rates differ slightly from the CPP "
            "shown above.*"
        )

    lines.append(f"\n**Total estimated annual tax + CPP: {fmt(total_annual)}**")
    lines.append(f"**Each quarterly instalment: {fmt(quarterly)}**\n")

    lines.append("### Instalment schedule (individuals)")
    for due in _CRA_INSTALMENT_DATES:
        lines.append(f"  {due}, {year}: {fmt(quarterly)}")

    if total_annual > _CRA_INSTALMENT_THRESHOLD:
        lines.append(
            f"\nInstalments are required when net tax owing exceeds "
            f"{fmt(_CRA_INSTALMENT_THRESHOLD)} in the current year AND either of the "
            f"two prior years — this estimate exceeds the threshold."
        )
    else:
        lines.append(
            f"\nEstimated net tax owing is at or below {fmt(_CRA_INSTALMENT_THRESHOLD)} — "
            f"instalments likely not required (threshold applies to the current "
            f"year and either of the two prior years)."
        )

    lines.append(
        "\n### GST/HST instalments\n"
        f"  Annual GST/HST filers owing {fmt(_CRA_INSTALMENT_THRESHOLD)} or more pay "
        f"quarterly GST/HST instalments due one month after each fiscal quarter end."
    )
    lines.append(
        "\n---\n*Rough planning estimate — income tax uses approximate 2025/2026 "
        "brackets and a flat provincial factor. CPP amounts and instalment dates "
        "are exact. Confirm with CRA My Account and your accountant.*"
    )

    _audit_log(
        "ESTIMATE_INSTALMENTS",
        f"year={year} net={fmt(net_income)} total={fmt(total_annual)}",
    )
    return "\n".join(lines) + tax_data_footer(year)


@mcp.tool(annotations={"readOnlyHint": True})
async def qb_tax_data_info() -> str:
    """Show the provenance of every tax rate and threshold this server uses:
    per-table sources, verified dates, review cadence, covered years, and
    the append-only tax-data ledger status. This is the transparency layer —
    every tax tool's footer points here."""
    lines = [
        "## Tax Data Registry",
        f"**Version:** TAX_DATA v{TAX_DATA_VERSION} · verified {TAX_DATA_VERIFIED}",
        "\nEvery value below carries a source and review date; changes ship "
        "only through an append-only, hash-chained ledger reviewed by a "
        "human. Future-year requests use the latest tables with a visible "
        "note — never silently.",
    ]

    by_jur: dict = {}
    for name, entry in TABLES.items():
        by_jur.setdefault(entry["jurisdiction"], []).append((name, entry))

    for jur in sorted(by_jur):
        lines.append(f"\n### {jur}")
        for name, e in sorted(by_jur[jur]):
            years = _tt.table_year_keys(e) if e.get("year_keyed") else []
            vintage = (
                f"{years[0]}–{years[-1]}"
                if years
                else {
                    "stable_statute": "statutory",
                    "approximation": "planning approx.",
                    "exact": "current",
                }[e["kind"]]
            )
            lines.append(
                f"- **{e['description']}** — {vintage} · {e['kind']} · "
                f"verified {e['verified']} · review: {e['review']}\n"
                f"  Source: {e['source']}"
            )

    rows = load_ledger()
    superseded = {r["supersedes"] for r in rows if r.get("supersedes")}
    chain_ok = verify_ledger_chain(rows)
    lines.append(
        f"\n### Ledger\n"
        f"- {len(rows)} rows ({len(rows) - len(superseded)} live, "
        f"{len(superseded)} superseded)\n"
        f"- Hash chain: {'✓ verified' if chain_ok else '⚠️ FAILED VERIFICATION'}\n"
        f"- Latest entry: {max(r['verified_date'] for r in rows) if rows else 'n/a'}"
    )
    return "\n".join(lines)


# ===================================================================
# LICENSE GATING — AUTO-WRAP PAID TOOLS
# ===================================================================
# Instead of manually decorating each tool, we wrap all non-free tools
# at startup. This is cleaner and means adding a new tool automatically
# gets gated unless you add it to FREE_TOOLS.


def _apply_license_gating():
    """Wrap all registered MCP tools that aren't in FREE_TOOLS."""
    # Only gate when license infrastructure is configured
    if not LICENSE_KEY and not _LICENSE_VALIDATION_URL:
        logger.info("No license system configured — all tools unlocked (dev mode)")
        return

    gated_count = 0
    for tool_name in list(mcp._tool_manager._tools.keys()):
        if tool_name not in FREE_TOOLS:
            tool = mcp._tool_manager._tools[tool_name]
            original_fn = tool.fn
            tool.fn = require_license(original_fn)
            gated_count += 1

    logger.info(
        f"License gating active: {len(FREE_TOOLS)} free tools, "
        f"{gated_count} paid tools"
    )


def _apply_usage_tracking():
    """Wrap all registered MCP tools with usage tracking.

    Wrapping is unconditional: the effective license is resolved per call in
    the wrapper (single-tenant uses QB_LICENSE_KEY; the remote multi-tenant
    server sets ctx.license_key per request from the JWT, so the module-level
    LICENSE_KEY is empty there). The wrapper no-ops when no license is in
    effect, so dev/no-license runs still emit nothing."""
    tracked_count = 0
    for tool_name in list(mcp._tool_manager._tools.keys()):
        tool = mcp._tool_manager._tools[tool_name]
        original_fn = tool.fn
        tool.fn = track_usage(original_fn)
        tracked_count += 1

    logger.info(
        f"Usage tracking active: {tracked_count} tools wrapped "
        f"(runtime-gated on effective license)"
    )


def _tool_is_read_only(tool) -> bool:
    """A tool is read-only iff its manifest annotation readOnlyHint is True."""
    ann = getattr(tool, "annotations", None)
    if ann is None:
        return False
    if isinstance(ann, dict):
        return ann.get("readOnlyHint") is True
    return getattr(ann, "readOnlyHint", None) is True


# Names of every read-only/report tool (readOnlyHint=True). Everything else is a
# book-mutating tool. Exposed for the remote connector's read-only tools/list filter
# and the read-only invariant test.
READ_ONLY_TOOLS: set[str] = set()


def require_not_readonly(func):
    """Gate a book-mutating tool behind the per-request read-only flag. When the
    connection is read-only (client-selected `licenses.read_only`, set on the
    QBContext by the remote service), the tool refuses BEFORE running — a hard,
    server-enforced lock, not just the client's per-action approval. Mirrors
    require_license / require_region."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        if getattr(get_ctx(), "read_only", False):
            return (
                f"⚠️ This connection is read-only — {func.__name__} "
                "(create/update/delete/reconcile) is disabled. Reports and "
                "read-only tools remain available."
            )
        return await func(*args, **kwargs)

    return wrapper


def company_context_footer(func):
    """Append the ACTIVE COMPANY to every tool response when more than one
    company is connected — so a report from the wrong file is obvious at a
    glance (user-requested after a company-switch incident: with multiple
    corporations, nothing in the output said which books answered).
    Single-company connections stay noise-free. Never fails the tool."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        result = await func(*args, **kwargs)
        if not isinstance(result, str):
            return result
        try:
            ctx = get_ctx()
            companies = getattr(ctx, "hosted_companies", None) or []
            if len(companies) > 1 and ctx.realm_id:
                name = next(
                    (
                        c.get("companyName")
                        for c in companies
                        if c.get("realmId") == ctx.realm_id
                    ),
                    None,
                )
                if name:
                    result += f"\n\n🏢 *Active company: {name}*"
        except Exception:  # the footer must never break a tool response
            pass
        return result

    return wrapper


def _apply_company_footer():
    """Wrap every tool with the active-company footer (cf. _apply_usage_tracking
    — unconditional; the wrapper itself no-ops for single-company contexts)."""
    for tool_name in list(mcp._tool_manager._tools.keys()):
        tool = mcp._tool_manager._tools[tool_name]
        tool.fn = company_context_footer(tool.fn)
    logger.info("Active-company footer installed on all tools (multi-company only)")


def _apply_readonly_gating():
    """Wrap every book-mutating tool with require_not_readonly (cf.
    _apply_license_gating). Read-only/report tools are left untouched."""
    global READ_ONLY_TOOLS
    READ_ONLY_TOOLS = {
        name
        for name, tool in mcp._tool_manager._tools.items()
        if _tool_is_read_only(tool)
    }
    gated = 0
    for tool_name in list(mcp._tool_manager._tools.keys()):
        if tool_name not in READ_ONLY_TOOLS:
            tool = mcp._tool_manager._tools[tool_name]
            tool.fn = require_not_readonly(tool.fn)
            gated += 1
    logger.info(
        f"Read-only gating installed: {len(READ_ONLY_TOOLS)} read tools, "
        f"{gated} write tools gated (refuse when the connection is read-only)"
    )


# Apply gating and tracking after all tools are registered
_apply_license_gating()
_apply_usage_tracking()
_apply_readonly_gating()
_apply_company_footer()


# ===================================================================
# ENTRY POINT
# ===================================================================

if __name__ == "__main__":
    mcp.run()
