from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import sqlite3
import uuid
from weakref import WeakValueDictionary
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from contextlib import contextmanager

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from fastapi import Depends
from orb_plan_dates import client_zone, local_zone, released

async def _billing_zone(request: Request):
    token = client_zone.set(local_zone(request.headers.get("X-Orb-Timezone")))
    try:
        yield
    finally:
        client_zone.reset(token)

router = APIRouter(prefix="/api/billing", tags=["billing"], dependencies=[Depends(_billing_zone)])

MP_API = "https://api.mercadopago.com"
ASAAS_API = os.getenv("ASAAS_API_BASE_URL", "https://api.asaas.com/v3").rstrip("/")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://orb-4mrh.onrender.com").rstrip("/")
REQUEST_TIMEOUT = httpx.Timeout(25.0, connect=10.0)
OWNER_COUNT_REFRESH_SECONDS = 120
OWNER_COUNT_MAX_STALE_SECONDS = 86400
OWNER_COUNT_INITIAL_WAIT_SECONDS = 7.0
OWNER_COUNT_RPC_TIMEOUT = httpx.Timeout(5.0, connect=2.0)
_owner_count_snapshot: dict[str, Any] | None = None
_owner_count_reconcile_dirty = False
_owner_count_refresh_task: asyncio.Task[dict[str, Any]] | None = None
_owner_count_refresh_lock = asyncio.Lock()
_billing_logger = logging.getLogger("orb.billing")

MP_ACCESS_TOKEN = os.getenv("MERCADO_PAGO_ACCESS_TOKEN", "").strip()
MP_WEBHOOK_SECRET = os.getenv("MERCADO_PAGO_WEBHOOK_SECRET", "").strip()
ASAAS_API_KEY = os.getenv("ASAAS_API_KEY", "").strip()
ASAAS_WEBHOOK_TOKEN = os.getenv("ASAAS_WEBHOOK_TOKEN", "").strip()

# The exception is server-controlled and requires a confirmed Auth identity.
DEVELOPER_EMAIL_HASH = "2c8c3e1d1bcef1415230705c38bafb7403905850a7f37c5206bd5cfc055c6aeb"
SUPABASE_URL = os.getenv("ORB_SUPABASE_URL", os.getenv("SUPABASE_URL", "https://twhmhdqmbvogezofvfqg.supabase.co")).rstrip("/")
SUPABASE_KEY = os.getenv("ORB_SUPABASE_PUBLISHABLE_KEY", os.getenv("SUPABASE_PUBLISHABLE_KEY", os.getenv("SUPABASE_ANON_KEY", ""))).strip()

DB_PATH = os.getenv("ORB_BILLING_DB_PATH", "orb_billing.sqlite3").strip()


def _payment_email(value: str | None) -> str | None:
    if value is None:
        return None
    import re
    value = value.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) or len(value) > 254:
        raise ValueError("invalid payment email")
    return value


class CheckoutRequest(BaseModel):
    customer_ref: str = Field(min_length=8, max_length=200)
    email: str = Field(min_length=5, max_length=254)
    name: str | None = Field(default=None, max_length=200)
    plan: Literal["monthly", "yearly"]
    payer_email: str | None = Field(default=None, min_length=5, max_length=254)

    @field_validator("payer_email")
    @classmethod
    def validate_payer_email(cls, value: str | None) -> str | None:
        return _payment_email(value)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        email = value.strip()
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            raise ValueError("invalid email")
        return email


def _price(plan: str) -> float:
    key = "ORB_PREMIUM_MONTHLY_PRICE" if plan == "monthly" else "ORB_PREMIUM_YEARLY_PRICE"
    raw = os.getenv(key, "").strip()
    try:
        value = round(float(raw), 2)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        raise HTTPException(status_code=503, detail=f"{key} is not configured")
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db() -> sqlite3.Connection:
    if DB_PATH != ":memory:":
        Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS billing_subscriptions (
            checkout_ref TEXT PRIMARY KEY,
            customer_ref TEXT NOT NULL,
            provider TEXT NOT NULL,
            provider_subscription_id TEXT,
            checkout_id TEXT,
            email TEXT NOT NULL,
            plan TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'BRL',
            status TEXT NOT NULL,
            checkout_url TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_billing_provider_subscription "
        "ON billing_subscriptions(provider, provider_subscription_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_billing_checkout_id "
        "ON billing_subscriptions(provider, checkout_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS billing_events (
            provider TEXT NOT NULL,
            event_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(provider, event_id)
        )
        """
    )
    conn.commit()
    return conn


def _save_checkout(
    *,
    checkout_ref: str,
    customer_ref: str,
    provider: str,
    provider_subscription_id: str | None,
    checkout_id: str | None,
    email: str,
    plan: str,
    amount: float,
    status: str,
    checkout_url: str | None,
) -> None:
    now = _now()
    with _db() as conn:
        conn.execute(
            """
            INSERT INTO billing_subscriptions (
                checkout_ref, customer_ref, provider, provider_subscription_id,
                checkout_id, email, plan, amount, currency, status,
                checkout_url, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'BRL', ?, ?, ?, ?)
            ON CONFLICT(checkout_ref) DO UPDATE SET
                provider_subscription_id=excluded.provider_subscription_id,
                checkout_id=excluded.checkout_id,
                status=excluded.status,
                checkout_url=excluded.checkout_url,
                updated_at=excluded.updated_at
            """,
            (
                checkout_ref,
                customer_ref,
                provider,
                provider_subscription_id,
                checkout_id,
                email,
                plan,
                amount,
                status,
                checkout_url,
                now,
                now,
            ),
        )
        conn.commit()


def _update_by_checkout_ref(
    checkout_ref: str,
    *,
    status: str | None = None,
    provider_subscription_id: str | None = None,
) -> None:
    sets: list[str] = ["updated_at=?"]
    values: list[Any] = [_now()]
    if status is not None:
        sets.append("status=?")
        values.append(status)
    if provider_subscription_id is not None:
        sets.append("provider_subscription_id=?")
        values.append(provider_subscription_id)
    values.append(checkout_ref)
    with _db() as conn:
        conn.execute(
            f"UPDATE billing_subscriptions SET {', '.join(sets)} WHERE checkout_ref=? AND status!='canceled'",
            values,
        )
        conn.commit()


def _update_by_provider_id(
    provider: str,
    provider_subscription_id: str,
    *,
    status: str,
) -> None:
    with _db() as conn:
        conn.execute(
            """
            UPDATE billing_subscriptions
            SET status=?, updated_at=?
            WHERE provider=? AND provider_subscription_id=? AND status!='canceled'
            """,
            (status, _now(), provider, provider_subscription_id),
        )
        conn.commit()


def _update_by_checkout_id(provider: str, checkout_id: str, *, status: str) -> None:
    with _db() as conn:
        conn.execute(
            """
            UPDATE billing_subscriptions
            SET status=?, updated_at=?
            WHERE provider=? AND checkout_id=? AND status!='canceled'
            """,
            (status, _now(), provider, checkout_id),
        )
        conn.commit()


def _event_once(provider: str, event_id: str) -> bool:
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO billing_events(provider, event_id, created_at) VALUES (?, ?, ?)",
                (provider, event_id, _now()),
            )
            conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def _normalize_mp_status(value: str | None) -> str:
    return {
        "authorized": "active",
        "pending": "pending",
        "paused": "paused",
        "cancelled": "canceled",
        "canceled": "canceled",
    }.get((value or "").lower(), "pending")


def _premium(status: str) -> bool:
    return status == "active"


def billing_entitlement_for_email(email: str | None) -> dict[str, Any]:
    """Return the current billing-derived Premium entitlement for an account."""
    wanted = (email or "").strip().lower()
    if not wanted:
        return {"premium": False, "plan": None, "status": "none", "updatedAt": None}
    try:
        with _db() as conn:
            active = conn.execute(
                """
                SELECT plan, status, updated_at
                FROM billing_subscriptions
                WHERE lower(email)=? AND status='active'
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (wanted,),
            ).fetchone()
            row = active or conn.execute(
                """
                SELECT plan, status, updated_at
                FROM billing_subscriptions
                WHERE lower(email)=?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (wanted,),
            ).fetchone()
    except sqlite3.Error:
        row = None

    if row is None:
        return {"premium": False, "plan": None, "status": "none", "updatedAt": None}

    data = dict(row)
    return {
        "premium": _premium(str(data.get("status") or "")),
        "plan": data.get("plan"),
        "status": data.get("status"),
        "updatedAt": data.get("updated_at"),
    }


def _server_premium_override_for_account_hash(account_hash: str) -> bool | None:
    supabase_url = os.getenv(
        "SUPABASE_URL",
        os.getenv("ORB_SUPABASE_URL", "https://twhmhdqmbvogezofvfqg.supabase.co"),
    ).rstrip("/")
    supabase_key = os.getenv(
        "SUPABASE_PUBLISHABLE_KEY",
        os.getenv(
            "ORB_SUPABASE_PUBLISHABLE_KEY",
            os.getenv("SUPABASE_ANON_KEY", ""),
        ),
    ).strip()
    if not supabase_url or not supabase_key:
        return None

    try:
        response = httpx.post(
            f"{supabase_url}/rest/v1/rpc/orb_premium_override_for_hash",
            headers={
                "apikey": supabase_key,
                "Authorization": f"Bearer {supabase_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json={"p_account_hash": account_hash},
            timeout=8.0,
        )
        if response.status_code >= 400:
            return None
        value = response.json()
        if value is None:
            return None
        return bool(value)
    except Exception:
        return None


def premium_entitled_for_account_hash(account_hash: str) -> bool:
    """Server-side Premium entitlement lookup without exposing account email.

    Automix receives only a SHA-256 account hash. Billing keeps the checkout
    email locally; compare hashes here so the playback service never needs the
    raw address and a modified client cannot grant itself Premium merely by
    toggling a local flag.
    """
    wanted = account_hash.strip().lower()
    if len(wanted) != 64:
        return False

    manual_override = _server_premium_override_for_account_hash(wanted)
    if manual_override is not None:
        return manual_override

    try:
        with _db() as conn:
            rows = conn.execute(
                """
                SELECT email
                FROM billing_subscriptions
                WHERE status='active'
                """
            ).fetchall()
    except sqlite3.Error:
        return False

    for row in rows:
        email = str(row["email"] or "").strip().lower()
        if not email:
            continue
        digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
        if hmac.compare_digest(digest, wanted):
            return True
    return False


def _configured_price(plan: Literal["monthly", "yearly"]) -> float | None:
    """Return the positive Premium price currently loaded in the process.

    The provider endpoint must expose the same values used by the checkout
    functions. Prices are read from the runtime environment on every request,
    so a redeployed/restarted Render service immediately reflects the current
    ORB_PREMIUM_*_PRICE variables. No price is hardcoded in the API.
    """
    key = (
        "ORB_PREMIUM_MONTHLY_PRICE"
        if plan == "monthly"
        else "ORB_PREMIUM_YEARLY_PRICE"
    )
    raw = os.getenv(key, "").strip()

    try:
        value = round(float(raw), 2)
    except (TypeError, ValueError):
        return None

    return value if math.isfinite(value) and value > 0 else None


class SubscriptionCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: Literal["monthly", "yearly"] = "monthly"
    payer_email: str | None = Field(default=None, min_length=5, max_length=254)

    @field_validator("payer_email")
    @classmethod
    def validate_payer_email(cls, value: str | None) -> str | None:
        return _payment_email(value)


# Canonical monthly catalogue for isolated sandbox checkout. Existing real
# Mercado Pago subscriptions retain their historical plan identifiers.
SANDBOX_TIERS = {
    "individual": {"name": "Individual", "seats": 1, "cents": 697},
    "duo": {"name": "Duo", "seats": 2, "cents": 1197},
    "family": {"name": "Familia", "seats": 7, "cents": 2897},
}

class SandboxCheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: Literal["individual", "duo", "family", "monthly"] = "individual"

def _sandbox_tier(plan: str):
    return SANDBOX_TIERS["individual" if plan == "monthly" else plan]

class SubscriptionConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checkout_ref: str = Field(min_length=32, max_length=64)


# A bounded, in-memory cache of remote-confirmed identities; token digests only.
# Local JWT validation is still mandatory before any cache reuse.
_identity_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_IDENTITY_CACHE_TTL = 300.0
_IDENTITY_CACHE_MAX = 512

async def _verified_identity(authorization: str | None, *, allow_local: bool = False) -> dict[str, Any]:
    if allow_local and authorization:
        import time
        from orb_sense_api import verified_session_claims, is_pilot_owner, _PROJECT_ISSUER
        # Cache and verifier must be tied to the same configured project.
        if SUPABASE_URL + "/auth/v1" == _PROJECT_ISSUER:
            claims = None
            try:
                claims = await verified_session_claims(authorization)
            except HTTPException as exc:
                if exc.status_code != 503:
                    raise
                # Only unavailable keys permit remote verification, never
                # a bad signature, expired token, unknown key or wrong issuer.
            if claims is not None:
                email = claims.get("email")
                if isinstance(email, str):
                    email = email.strip().lower()
                    if is_pilot_owner(claims["sub"]) and hmac.compare_digest(
                            hashlib.sha256(email.encode()).hexdigest(), DEVELOPER_EMAIL_HASH):
                        return {"id": claims["sub"], "email": email, "developer": True}
                digest = hashlib.sha256(authorization.encode()).hexdigest()
                cached = _identity_cache.get(digest)
                if cached and time.monotonic() < cached[0] and cached[1]["id"] == claims["sub"]:
                    return dict(cached[1])
    identity = await _remote_verified_identity(authorization)
    if authorization:
        import time
        now = time.monotonic()
        for key, (expires, _) in list(_identity_cache.items()):
            if expires <= now:
                _identity_cache.pop(key, None)
        if len(_identity_cache) >= _IDENTITY_CACHE_MAX:
            _identity_cache.pop(next(iter(_identity_cache)), None)
        digest = hashlib.sha256(authorization.encode()).hexdigest()
        _identity_cache[digest] = (now + _IDENTITY_CACHE_TTL, dict(identity))
    return identity


async def _remote_verified_identity(authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in to Orb first")
    if not SUPABASE_KEY:
        raise HTTPException(status_code=503, detail="Billing Auth is not configured")
    response = None
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(7.0, connect=4.0)) as client:
                response = await client.get(
                    f"{SUPABASE_URL}/auth/v1/user",
                    headers={"Authorization": authorization, "apikey": SUPABASE_KEY},
                )
            if response.status_code < 500:
                break
            logging.getLogger("uvicorn.error").warning("Billing Auth upstream HTTP=%s attempt=%s", response.status_code, attempt + 1)
        except httpx.HTTPError as error:
            logging.getLogger("uvicorn.error").warning("Billing Auth transport=%s attempt=%s", type(error).__name__, attempt + 1)
        if attempt == 0:
            await asyncio.sleep(0.35)
    if response is None:
        raise HTTPException(503, detail={"code": "BILLING_AUTH_UNAVAILABLE"})
    if response.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Orb session expired")
    if response.status_code != 200:
        raise HTTPException(status_code=503, detail={"code": "BILLING_AUTH_UNAVAILABLE"})
    user = response.json()
    email = str(user.get("email") or "").strip().lower()
    if not user.get("id") or not email or not user.get("email_confirmed_at"):
        raise HTTPException(status_code=403, detail="A confirmed Orb account is required")
    # Never authorize from request email, account hashes or user_metadata.
    return {"id": str(user["id"]), "email": email,
            "developer": hmac.compare_digest(hashlib.sha256(email.encode()).hexdigest(), DEVELOPER_EMAIL_HASH)}


def _account_rows(identity: dict[str, Any]) -> list[sqlite3.Row]:
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM billing_subscriptions WHERE customer_ref=? ORDER BY created_at DESC, rowid DESC",
            (identity["id"],),
        ).fetchall()


async def _verified_courtesy_entitlement(authorization: str | None) -> dict[str, Any]:
    """Fetch only the authenticated Orb user's unexpired complimentary Premium grant.

    Supabase derives user_id from the signed user JWT, never from a client
    argument or a payer's email. A lookup failure must not produce a payable
    checkout when the user might already have Premium.
    """
    if not SUPABASE_KEY or not authorization:
        raise HTTPException(status_code=503, detail="Premium entitlement verification unavailable")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/orb_current_courtesy_entitlement",
                headers={
                    "apikey": SUPABASE_KEY,
                    "Authorization": authorization,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json={},
            )
        if response.status_code != 200:
            import logging
            logging.getLogger("orb.billing").warning("Courtesy RPC unavailable: http_status=%s", response.status_code)
            raise HTTPException(status_code=503, detail={"code": "COURTESY_LOOKUP_UNAVAILABLE"})
        value = response.json()
        if not isinstance(value, dict) or not isinstance(value.get("premium"), bool):
            raise HTTPException(status_code=503, detail="Premium entitlement verification unavailable")
        return value
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Premium entitlement verification unavailable") from exc


def _subscription_state(
    identity: dict[str, Any], courtesy: dict[str, Any] | None = None
) -> dict[str, Any]:
    rows = _account_rows(identity)
    active = next((row for row in rows if row["status"] == "active"), None)
    # Keep the early-access starting state only until the first explicit action.
    preview = identity["developer"] and not rows
    complimentary = bool(courtesy and courtesy.get("premium") is True)
    current = active or (rows[0] if rows else None)
    is_premium = active is not None or preview or complimentary
    state = {
        "userId": identity["id"],
        "premium": is_premium,
        "status": "active" if is_premium else (current["status"] if current else "inactive"),
        "developer": identity["developer"],
        "amount": 0.0 if identity["developer"] or complimentary else _configured_price("monthly"),
        "currency": "BRL",
        "checkoutRef": current["checkout_ref"] if current else None,
        "premiumPlan": current["plan"] if current and is_premium else None,
        "billingActive": active is not None and active["provider"] == "mercadopago",
        "premiumSource": "billing" if active else ("developer" if identity["developer"] else None),
        "nextRenewalAt": None,
    }
    if complimentary and active is None:
        state["premiumSource"] = "courtesy"
        state["premiumPlan"] = courtesy.get("plan")
        state["premiumExpiresAt"] = courtesy.get("expiresAt")
    # Additive compatibility projection only. Existing clients still see
    # premiumPlan and all historic billing fields exactly as before.
    if is_premium:
        state["planTier"] = "individual"
        state["planSeats"] = 1
        state["planRole"] = "owner"
        if active is not None and active["provider"] == "mercadopago":
            state["contractedAmount"] = active["amount"]
            state["contractedInterval"] = active["plan"]
        else:
            state["contractedAmount"] = 0.0
            state["contractedInterval"] = None
    return state


def beta_preview_allowed(account_hash: str) -> bool:
    """An owner cancellation must also disable the old Automix beta bypass."""
    if not hmac.compare_digest(account_hash.strip().lower(), DEVELOPER_EMAIL_HASH):
        return True
    with _db() as conn:
        rows = conn.execute("SELECT email FROM billing_subscriptions WHERE provider='developer'").fetchall()
    return not any(hmac.compare_digest(hashlib.sha256(str(row["email"]).strip().lower().encode()).hexdigest(), DEVELOPER_EMAIL_HASH) for row in rows)



def _orb_signed_checkout_ref(user_id: str) -> str:
    """Provider reference is bound to the initiating Orb identity, not payer email."""
    if not MP_ACCESS_TOKEN:
        raise HTTPException(status_code=503, detail="Mercado Pago is not configured")
    user_hex = uuid.UUID(user_id).hex
    nonce = uuid.uuid4().hex
    body = f"orb2_{user_hex}_{nonce}"
    # A dedicated signing secret survives Mercado Pago credential rotation.
    # Existing orb2 references signed with the older MP token remain readable.
    signing_key = os.getenv("ORB_BILLING_LINK_SECRET", "").strip() or MP_ACCESS_TOKEN
    signature = hmac.new(
        signing_key.encode("utf-8"),
        ("orb-checkout-v2:" + body).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{body}_{signature}"


def _orb_signed_ref_owner(reference: str) -> str | None:
    import re
    if not re.fullmatch(r"orb2_[0-9a-f]{32}_[0-9a-f]{32}_[0-9a-f]{32}", reference):
        return None
    unsigned, actual = reference.rsplit("_", 1)
    stable_key = os.getenv("ORB_BILLING_LINK_SECRET", "").strip()
    # Legacy checkouts were signed with MP_ACCESS_TOKEN; never invalidate
    # them merely because newer checkouts use the permanent Orb secret.
    keys = tuple(dict.fromkeys(key for key in (stable_key, MP_ACCESS_TOKEN) if key))
    verified = any(hmac.compare_digest(
        hmac.new(key.encode("utf-8"), ("orb-checkout-v2:" + unsigned).encode("utf-8"),
                 hashlib.sha256).hexdigest()[:32], actual
    ) for key in keys)
    if not verified:
        return None
    try:
        return str(uuid.UUID(hex=reference.split("_")[1]))
    except (ValueError, IndexError):
        return None


async def _persist_checkout_for_account(
    authorization: str | None, checkout_ref: str, provider_id: str, plan: str
) -> None:
    """Store provider linkage in persistent Supabase before exposing the pay URL."""
    if not authorization or not SUPABASE_KEY:
        raise HTTPException(status_code=503, detail="Checkout persistence unavailable")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/orb_billing_store_checkout_link",
                headers={
                    "apikey": SUPABASE_KEY,
                    "Authorization": authorization,
                    "Content-Type": "application/json",
                },
                json={
                    "p_checkout_ref": checkout_ref,
                    "p_provider_subscription_id": provider_id,
                    "p_plan": plan,
                },
            )
        if response.status_code != 200 or response.json() is not True:
            raise HTTPException(status_code=503, detail="Checkout persistence unavailable")
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Checkout persistence unavailable") from exc


async def _recover_persisted_mp_link(
    identity: dict[str, Any], authorization: str | None
) -> None:
    """Restore an Orb user's paid Premium from immutable Supabase linkage.

    Each persisted entry is independently checked against Mercado Pago's
    authoritative subscription status and its signed external reference.
    """
    if not MP_ACCESS_TOKEN or not SUPABASE_KEY or not authorization:
        return
    if _subscription_state(identity)["premium"]:
        return
    import logging
    logger = logging.getLogger("orb.billing")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            links_response = await client.get(
                f"{SUPABASE_URL}/rest/v1/orb_billing_checkout_links",
                headers={"apikey": SUPABASE_KEY, "Authorization": authorization},
                params={
                    "select": "checkout_ref,provider_subscription_id,plan",
                    "user_id": f"eq.{identity['id']}",
                    "order": "created_at.desc",
                    "limit": "10",
                },
            )
            if links_response.status_code != 200:
                logger.warning("Premium persistent-link lookup failed: %s", links_response.status_code)
                raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"})
            links = links_response.json()
            if not isinstance(links, list):
                return
            for link in links:
                if not isinstance(link, dict):
                    continue
                checkout_ref = str(link.get("checkout_ref") or "")
                provider_id = str(link.get("provider_subscription_id") or "")
                if _orb_signed_ref_owner(checkout_ref) != identity["id"] or not provider_id:
                    continue
                response = await client.get(
                    f"{MP_API}/preapproval/{provider_id}",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                )
                if response.status_code != 200:
                    raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"})
                payment = response.json()
                if not isinstance(payment, dict):
                    continue
                if (str(payment.get("id") or "") != provider_id
                    or str(payment.get("external_reference") or "") != checkout_ref
                    or str(payment.get("reason") or "").strip() != "Orb Premium"
                    or payment.get("status") != "authorized"):
                    continue
                terms = payment.get("auto_recurring") or {}
                if not isinstance(terms, dict) or terms.get("currency_id") != "BRL":
                    continue
                plan = link.get("plan")
                if plan not in ("monthly", "yearly"):
                    continue
                if terms.get("frequency_type") != "months" or terms.get("frequency") != (1 if plan == "monthly" else 12):
                    continue
                try:
                    amount = float(terms.get("transaction_amount"))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(amount) or amount <= 0:
                    continue
                _save_checkout(
                    checkout_ref=checkout_ref, customer_ref=identity["id"],
                    provider="mercadopago", provider_subscription_id=provider_id,
                    checkout_id=None, email=identity["email"], plan=plan,
                    amount=amount, status="active", checkout_url=None,
                )
                return
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Premium persistent-link recovery unavailable: %s", type(exc).__name__)
        raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"}) from exc


def _premium_current_status_breakdown(
    contracts: list[dict[str, Any]],
    persisted_links: list[dict[str, Any]] | None = None,
    local_owners: dict[str, str] | None = None,
) -> dict[str, int]:
    """Count CURRENT canceled/inactive customers, never old preapprovals.

    A payer that has any authorized Orb subscription is not canceled,
    regardless of how many old contracts they canceled. Join identities
    using the provider's payer id/email and verified Orb checkout ownership;
    do not guess from name, date or plan. Unknown-identity canceled contracts
    remain diagnostic-only instead of being called current cancellations.
    """
    def uuid_or_none(value: Any) -> str | None:
        try:
            return str(uuid.UUID(str(value)))
        except (TypeError, ValueError, AttributeError):
            return None

    mapping: dict[str, set[str]] = {}
    for link in persisted_links or []:
        if not isinstance(link, dict):
            continue
        pid = str(link.get("provider_subscription_id") or "").strip()
        uid = uuid_or_none(link.get("user_id"))
        if pid and uid:
            mapping.setdefault(pid, set()).add(uid)

    parent: dict[str, str] = {}

    def root(value: str) -> str:
        parent.setdefault(value, value)
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def unite(first: str, second: str) -> None:
        a, b = root(first), root(second)
        if a != b:
            parent[a] = b

    def identity_tokens(contract: dict[str, Any]) -> list[str]:
        pid = str(contract.get("id") or "").strip()
        tokens: list[str] = []
        payer_id = str(contract.get("payer_id") or "").strip()
        if payer_id:
            tokens.append("mp:" + payer_id)
        payer_email = str(contract.get("payer_email") or "").strip().casefold()
        if payer_email and "@" in payer_email:
            tokens.append("email:" + payer_email)
        owner = uuid_or_none(_orb_signed_ref_owner(
            str(contract.get("external_reference") or "")
        ))
        linked_owners = mapping.get(pid, set())
        if owner is None and len(linked_owners) == 1:
            owner = next(iter(linked_owners))
        if owner is None and not linked_owners:
            owner = uuid_or_none((local_owners or {}).get(pid))
        if owner:
            tokens.append("orb:" + owner)
        return tokens

    grouped: dict[str, set[str]] = {}
    unresolved_canceled = 0
    historical_canceled = 0
    seen: set[str] = set()
    # First establish the equivalence classes across every verified identity
    # before assigning contract statuses to a group.
    indexed: list[tuple[dict[str, Any], list[str]]] = []
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        pid = str(contract.get("id") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        tokens = identity_tokens(contract)
        indexed.append((contract, tokens))
        if tokens:
            for token in tokens[1:]:
                unite(tokens[0], token)

    for contract, tokens in indexed:
        status = str(contract.get("status") or "").strip().casefold()
        if status in ("canceled", "cancelled"):
            historical_canceled += 1
        if not tokens:
            if status in ("canceled", "cancelled"):
                unresolved_canceled += 1
            continue
        grouped.setdefault(root(tokens[0]), set()).add(status)

    canceled = sum(
        1 for statuses in grouped.values()
        if "authorized" not in statuses
        and ("canceled" in statuses or "cancelled" in statuses)
    )
    inactive = sum(
        1 for statuses in grouped.values()
        if not statuses.intersection(("authorized", "canceled", "cancelled"))
        and statuses.intersection(("past_due", "expired"))
    )
    return {
        "canceledPaidSubscriptions": canceled,
        "inactivePaidSubscriptions": inactive,
        "historicalCanceledSubscriptions": historical_canceled,
        "unresolvedCanceledSubscriptions": unresolved_canceled,
    }


async def _provider_active_orb_subscriptions(
    status_breakdown: dict[str, int] | None = None,
) -> list[dict[str, str]]:
    """Reconcile current Orb subscriptions with provider-side contract history.

    One payer can have an old canceled preapproval and a newer authorized one.
    Historical canceled contracts must not be reported as current customer
    cancellations. Never infer a paying Orb user from payer_email alone.
    """
    if not MP_ACCESS_TOKEN:
        raise HTTPException(status_code=503, detail="Mercado Pago is not configured")

    def is_orb_product(sub: dict[str, Any]) -> bool:
        return " ".join(str(sub.get("reason") or "").split()).casefold() == "orb premium"

    def valid_recurring(sub: dict[str, Any]) -> bool:
        if not is_orb_product(sub):
            return False
        terms = sub.get("auto_recurring") or {}
        if not isinstance(terms, dict):
            return False
        # Mercado Pago may serialize recurrence numerically or as a string.
        if str(terms.get("frequency")) not in ("1", "12"):
            return False
        if str(terms.get("frequency_type") or "").casefold() != "months":
            return False
        if str(terms.get("currency_id") or "").upper() != "BRL":
            return False
        try:
            amount = float(terms.get("transaction_amount"))
        except (ValueError, TypeError):
            return False
        return math.isfinite(amount) and amount > 0.0

    qualified: dict[str, dict[str, Any]] = {}
    candidate_records: dict[str, dict[str, Any]] = {}
    scan_stats = {"returned": 0, "authorized": 0, "orb_product": 0}

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        page_size = 20
        offset = 0
        for _ in range(50):
            try:
                response = await client.get(
                    f"{MP_API}/preapproval/search",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                    params={"limit": page_size, "offset": offset},
                )
                if response.status_code != 200:
                    raise HTTPException(
                        status_code=503, detail="Premium count unavailable from provider"
                    )
                data = response.json()
                entries = data.get("results") if isinstance(data, dict) else None
                if not isinstance(entries, list):
                    raise HTTPException(
                        status_code=503, detail="Premium count unavailable from provider"
                    )
                for sub in entries:
                    if not isinstance(sub, dict):
                        continue
                    scan_stats["returned"] += 1
                    if not is_orb_product(sub):
                        continue
                    scan_stats["orb_product"] += 1
                    status = str(sub.get("status") or "").strip().lower()
                    if status not in ("authorized", "canceled", "cancelled", "past_due", "expired"):
                        continue
                    provider_id = str(sub.get("id") or "").strip()
                    if provider_id:
                        candidate_records[provider_id] = sub

                paging = data.get("paging") or {}
                if not isinstance(paging, dict):
                    raise HTTPException(
                        status_code=503, detail="Premium count pagination unavailable"
                    )
                total = paging.get("total")
                returned_limit = paging.get("limit")
                if type(returned_limit) is int and returned_limit > 0:
                    page_size = min(returned_limit, 100)
                if not entries:
                    if type(total) is int and offset < total:
                        raise HTTPException(
                            status_code=503, detail="Premium count pagination incomplete"
                        )
                    break
                offset += len(entries)
                if (type(total) is int and offset >= total) or (
                    total is None and len(entries) < page_size
                ):
                    break
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                _billing_logger.warning(
                    "Premium Mercado Pago scan failure=%s offset=%s",
                    type(exc).__name__, offset,
                )
                raise HTTPException(
                    status_code=503, detail="Premium count unavailable from provider"
                ) from exc
        else:
            raise HTTPException(
                status_code=503, detail="Premium count temporarily exceeds scan capacity"
            )

        # Query the CURRENT status and identity of each contract, rather than
        # using a possibly stale search result. Search often omits payer_id
        # or ownership fields, which can falsely inflate current cancellations.
        missing_details = list(candidate_records.values())
        if len(missing_details) > 80:
            raise HTTPException(
                status_code=503, detail="Premium reconciliation needs provider detail audit"
            )
        semaphore = asyncio.Semaphore(6)

        async def fetch_complete(sub: dict[str, Any]) -> dict[str, Any]:
            async with semaphore:
                try:
                    response = await client.get(
                        f"{MP_API}/preapproval/{sub['id']}",
                        headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                    )
                    if response.status_code != 200:
                        raise HTTPException(
                            status_code=503, detail="Premium contract detail unavailable"
                        )
                    body = response.json()
                    if not isinstance(body, dict) or str(body.get("id") or "") != str(sub["id"]):
                        raise HTTPException(
                            status_code=503, detail="Premium contract detail mismatch"
                        )
                    return {**sub, **body}
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    raise HTTPException(
                        status_code=503, detail="Premium contract detail unavailable"
                    ) from exc

        if missing_details:
            resolved = await asyncio.gather(
                *(fetch_complete(sub) for sub in missing_details)
            )
            for sub in resolved:
                candidate_records[str(sub["id"])] = sub

    for pid, sub in candidate_records.items():
        if valid_recurring(sub):
            qualified[pid] = sub

    # The scanner can reconcile Mercado Pago identity immediately. The owner
    # endpoint refines that result with Supabase/SQLite checkout owners below,
    # so an older cancellation with missing payer data cannot remain active.
    status_counts = _premium_current_status_breakdown(list(qualified.values()))
    active: dict[str, dict[str, str]] = {}
    for pid, sub in qualified.items():
        if str(sub.get("status") or "").lower() == "authorized":
            active[pid] = {
                "id": pid,
                "external_reference": str(sub.get("external_reference") or ""),
            }
    if status_breakdown is not None:
        status_breakdown.update(status_counts)
        # Internal ephemeral contracts; pop before constructing the response.
        status_breakdown["_verifiedContracts"] = list(qualified.values())
    _billing_logger.info(
        "Premium provider scan returned=%s orb=%s active_contracts=%s "
        "historical_canceled=%s unresolved_identity=%s",
        scan_stats["returned"], scan_stats["orb_product"], len(active),
        status_counts["historicalCanceledSubscriptions"],
        status_counts["unresolvedCanceledSubscriptions"],
    )
    return list(active.values())


def _normalize_owner_count_snapshot(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    fields = (
        "activePremiumUsers", "paidPremiumUsers", "courtesyPremiumUsers",
        "unlinkedPaidSubscriptions",
    )
    if any(type(value.get(field)) is not int or value[field] < 0 for field in fields):
        return None
    # paidPremiumUsers is the number of confirmed subscriptions in the
    # historical snapshot schema, not necessarily the number of identifiable
    # accounts: one owner may have multiple subscriptions, or none may be linked.
    if not value["courtesyPremiumUsers"] <= value["activePremiumUsers"] <= (
        value["paidPremiumUsers"] + value["courtesyPremiumUsers"]
    ):
        return None
    if value["unlinkedPaidSubscriptions"] > value["paidPremiumUsers"]:
        return None
    try:
        updated = datetime.fromisoformat(str(value["updatedAt"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    if updated.tzinfo is None:
        return None
    return {**{field: value[field] for field in fields},
            "updatedAt": updated.astimezone(timezone.utc).isoformat()}


def _owner_count_snapshot_age(value: dict[str, Any]) -> float:
    updated = datetime.fromisoformat(value["updatedAt"])
    return max(0.0, (datetime.now(timezone.utc) - updated).total_seconds())


def _owner_count_headers(authorization: str) -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY, "Authorization": authorization,
        "Content-Type": "application/json",
    }


async def _load_persisted_owner_count(authorization: str) -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=OWNER_COUNT_RPC_TIMEOUT) as client:
            response = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/orb_owner_premium_count_snapshot_get",
                headers=_owner_count_headers(authorization), json={},
            )
        if response.status_code != 200:
            _billing_logger.warning("Premium owner count cache read status=%s", response.status_code)
            return None
        return _normalize_owner_count_snapshot(response.json())
    except (httpx.HTTPError, ValueError, TypeError):
        _billing_logger.warning("Premium owner count cache read unavailable")
        return None


async def _save_persisted_owner_count(authorization: str, snapshot: dict[str, Any]) -> None:
    try:
        async with httpx.AsyncClient(timeout=OWNER_COUNT_RPC_TIMEOUT) as client:
            response = await client.post(
                f"{SUPABASE_URL}/rest/v1/rpc/orb_owner_premium_count_snapshot_save",
                headers=_owner_count_headers(authorization),
                json={
                    "p_active": snapshot["activePremiumUsers"],
                    "p_paid": snapshot["paidPremiumUsers"],
                    "p_courtesy": snapshot["courtesyPremiumUsers"],
                    "p_unlinked": snapshot["unlinkedPaidSubscriptions"],
                },
            )
        if response.status_code != 200:
            _billing_logger.warning("Premium owner count cache write status=%s", response.status_code)
    except (httpx.HTTPError, ValueError, TypeError):
        _billing_logger.warning("Premium owner count cache write unavailable")


def _premium_account_count_breakdown(
    courtesy_ids: list[str],
    persisted_links: list[dict[str, Any]],
    local_owners: dict[str, str],
    provider_subscriptions: list[dict[str, str]],
) -> dict[str, int]:
    """Deduplicate verified Orb accounts without losing unlinked paid records.

    Mercado Pago must confirm subscription status before any linked checkout
    contributes. A persisted checkout mapping is owner-protected by Supabase.
    Do not invent an account ID for a legacy unlinked payment.
    """
    def account_id(raw: Any) -> str | None:
        try:
            return str(uuid.UUID(str(raw)))
        except (ValueError, TypeError, AttributeError):
            return None

    courtesy = {value for raw in courtesy_ids if (value := account_id(raw))}
    persisted: dict[str, set[str]] = {}
    for link in persisted_links:
        if not isinstance(link, dict):
            continue
        pid = str(link.get("provider_subscription_id") or "").strip()
        uid = account_id(link.get("user_id"))
        if pid and uid:
            persisted.setdefault(pid, set()).add(uid)

    paid_accounts: set[str] = set()
    payment_ids: set[str] = set()
    unlinked: set[str] = set()
    for subscription in provider_subscriptions:
        pid = str(subscription.get("id") or "").strip()
        if not pid or pid in payment_ids:
            continue
        payment_ids.add(pid)
        signed = _orb_signed_ref_owner(str(subscription.get("external_reference") or ""))
        mapped = persisted.get(pid, set())
        linked = next(iter(mapped)) if len(mapped) == 1 else None
        # A signed ref takes precedence; ambiguous persisted links cannot
        # override it. Local SQLite is only fallback when there is no mapping.
        owner = account_id(
            signed or linked or (local_owners.get(pid) if not mapped else None)
        )
        if owner:
            paid_accounts.add(owner)
        else:
            unlinked.add(pid)

    return {
        "activePremiumUsers": len(courtesy | paid_accounts),
        # Legacy snapshot schema: this field counts verified paid subscription
        # records, including unlinked purchases. Distinct paid user accounts
        # are returned separately to avoid pretending a subscription is a user.
        "paidPremiumUsers": len(payment_ids),
        "linkedPaidUsers": len(paid_accounts),
        "activePaidSubscriptions": len(payment_ids),
        "courtesyPremiumUsers": len(courtesy),
        "overlappingPremiumUsers": len(courtesy & paid_accounts),
        "unlinkedPaidSubscriptions": len(unlinked),
        "totalPremiumGrants": len(payment_ids) + len(courtesy),
    }


async def _refresh_verified_owner_count(authorization: str) -> dict[str, Any]:
    """Only a fully verified provider scan may replace the last good snapshot."""
    global _owner_count_snapshot, _owner_count_reconcile_dirty
    async with asyncio.timeout(55.0):
        provider_status_counts: dict[str, int] = {}
        async def load_owners() -> tuple[list[Any], list[Any]]:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                courtesy_response, links_response = await asyncio.gather(
                    client.post(
                        f"{SUPABASE_URL}/rest/v1/rpc/orb_owner_active_courtesy_user_ids",
                        headers=_owner_count_headers(authorization), json={},
                    ),
                    client.post(
                        f"{SUPABASE_URL}/rest/v1/rpc/orb_owner_billing_link_map",
                        headers=_owner_count_headers(authorization), json={},
                    ),
                )
            if courtesy_response.status_code != 200 or links_response.status_code != 200:
                raise HTTPException(503, detail="Premium owner count entitlement lookup unavailable")
            courtesy_ids, links = courtesy_response.json(), links_response.json()
            if not isinstance(courtesy_ids, list) or not isinstance(links, list):
                raise HTTPException(503, detail="Premium owner count entitlement lookup unavailable")
            if not all(isinstance(uid, str) for uid in courtesy_ids):
                raise HTTPException(503, detail="Premium owner count entitlement lookup unavailable")
            return courtesy_ids, links

        (courtesy_ids, persisted_links), provider_subscriptions = await asyncio.gather(
            load_owners(), _provider_active_orb_subscriptions(provider_status_counts)
        )
        with _db() as conn:
            local_owners = {
                str(row["provider_subscription_id"]): str(row["customer_ref"])
                for row in conn.execute(
                    "SELECT provider_subscription_id, customer_ref FROM billing_subscriptions "
                    "WHERE provider='mercadopago' AND provider_subscription_id IS NOT NULL"
                ).fetchall()
            }
        # Link the provider contracts to authenticated Orb checkout owners
        # before calculating cancellations. Existing authorized plans always
        # supersede historical canceled contracts for the same payer.
        verified_contracts = provider_status_counts.pop("_verifiedContracts", [])
        provider_status_counts.update(_premium_current_status_breakdown(
            verified_contracts, persisted_links, local_owners
        ))
        counts = _premium_account_count_breakdown(
            courtesy_ids, persisted_links, local_owners, provider_subscriptions
        )
        previous_snapshot = _owner_count_snapshot
        snapshot = {
            **counts,
            # A missing field means the provider status scan did not return
            # that metric; never present missing data as zero.
            **provider_status_counts,
            "updatedAt": _now(),
            "countSource": "provider-verified",
            "providerVerified": True,
            "reconciliationRevision": 2,
            "previousSnapshotUsers": (
                previous_snapshot.get("activePremiumUsers")
                if previous_snapshot else None
            ),
        }
        # Diagnostics expose only aggregates, never user IDs or MP references.
        _billing_logger.info(
            "Premium owner reconciled accounts=%s payments=%s paid_accounts=%s "
            "courtesy=%s overlap=%s unlinked=%s",
            counts["activePremiumUsers"], counts["activePaidSubscriptions"],
            counts["linkedPaidUsers"], counts["courtesyPremiumUsers"],
            counts["overlappingPremiumUsers"], counts["unlinkedPaidSubscriptions"],
        )
    _owner_count_snapshot = snapshot
    _owner_count_reconcile_dirty = False
    # Durability is best-effort; the latest verified in-memory result remains valid.
    await _save_persisted_owner_count(authorization, snapshot)
    return snapshot


async def _begin_owner_count_refresh(authorization: str) -> asyncio.Task[dict[str, Any]]:
    global _owner_count_refresh_task
    async with _owner_count_refresh_lock:
        if _owner_count_refresh_task is None or _owner_count_refresh_task.done():
            _owner_count_refresh_task = asyncio.create_task(
                _refresh_verified_owner_count(authorization)
            )
            # Background refreshes can finish after the owner closes the sheet.
            _owner_count_refresh_task.add_done_callback(
                lambda task: task.exception() if not task.cancelled() else None
            )
        return _owner_count_refresh_task


@router.get("/owner/active-premium-count")
async def owner_active_premium_count(
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Fast, owner-only snapshot; refresh Mercado Pago without blocking the sheet."""
    global _owner_count_snapshot
    identity = await _verified_identity(authorization, allow_local=True)
    if not identity["developer"]:
        raise HTTPException(status_code=403, detail="Owner access required")
    if not SUPABASE_KEY or not authorization:
        raise HTTPException(status_code=503, detail="Premium count temporarily unavailable")

    snapshot = _owner_count_snapshot
    if snapshot is None:
        stored = await _load_persisted_owner_count(authorization)
        if stored:
            snapshot = stored
            _owner_count_snapshot = stored

    if snapshot:
        # A previously verified count must survive a provider outage or a
        # Render restart. Age changes freshness, never the validity of the
        # last confirmed snapshot; the refresh runs without delaying the UI.
        stale = (
            _owner_count_snapshot_age(snapshot) >= OWNER_COUNT_REFRESH_SECONDS
            or snapshot.get("reconciliationRevision") != 2
            or bool(globals().get("_owner_count_reconcile_dirty", False))
        )
        if stale:
            try:
                await _begin_owner_count_refresh(authorization)
            except Exception as exc:
                _billing_logger.warning(
                    "Premium owner count refresh scheduling failed: %s",
                    type(exc).__name__,
                )
        return {
            "userId": identity["id"],
            **snapshot,
            "stale": stale,
            "countSource": (
                snapshot.get("countSource", "cached-snapshot")
                if not stale else "cached-snapshot"
            ),
            "providerVerified": bool(snapshot.get("providerVerified", False)) and not stale,
        }

    # No previously verified snapshot: give a first-time scan a short head start,
    # but leave it running after the Android request times out.
    task = await _begin_owner_count_refresh(authorization)
    try:
        snapshot = await asyncio.wait_for(
            asyncio.shield(task), timeout=OWNER_COUNT_INITIAL_WAIT_SECONDS
        )
        return {"userId": identity["id"], **snapshot, "stale": False}
    except (TimeoutError, HTTPException, httpx.HTTPError, ValueError, TypeError) as exc:
        _billing_logger.warning("Premium owner count has no verified snapshot: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Premium count temporarily unavailable") from exc

async def _reconcile_mp_account(identity: dict[str, Any]) -> None:
    """Reconcile account-owned pending Mercado Pago preapprovals.

    Client-supplied payment status is never trusted; only the provider API
    can authorize a subscription, bound to an existing account checkout.
    """
    if not MP_ACCESS_TOKEN:
        return
    rows = [
        row for row in _account_rows(identity)
        if row["provider"] == "mercadopago"
        and row["status"] in ("pending", "paused", "past_due")
        and row["provider_subscription_id"]
    ][:5]
    if not rows:
        return
    import logging
    logger = logging.getLogger("orb.billing")
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        for row in rows:
            try:
                response = await client.get(
                    f"{MP_API}/preapproval/{row['provider_subscription_id']}",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                )
                if response.status_code != 200:
                    logger.warning("Premium reconciliation provider_status=%s", response.status_code)
                    continue
                provider = response.json()
                if not isinstance(provider, dict):
                    continue
                if (str(provider.get("id") or "") != row["provider_subscription_id"]
                        or str(provider.get("external_reference") or "") != row["checkout_ref"]):
                    logger.warning("Premium reconciliation reference mismatch")
                    continue
                # The Orb account that created the checkout owns the subscription.
                # Payment-provider email can legitimately differ from Orb email.
                status = _normalize_mp_status(provider.get("status"))
                if status == "active":
                    _update_by_checkout_ref(row["checkout_ref"], status="active")
                elif status in ("paused", "canceled"):
                    _update_by_checkout_ref(row["checkout_ref"], status=status)
            except (httpx.HTTPError, ValueError, TypeError):
                logger.warning("Premium reconciliation temporary failure")
                continue


async def _recover_mp_subscription_by_email(identity: dict[str, Any]) -> None:
    """Recover an authorized Orb subscription whose local checkout row was lost.

    Query Mercado Pago with the authenticated account email; verify the specific
    subscription with the provider and cross-check product, recurring terms,
    external reference and ownership before creating an idempotent local record.
    Never create a new charge or trust a browser-return status.
    """
    if not MP_ACCESS_TOKEN or _subscription_state(identity)["premium"]:
        return
    import logging
    logger = logging.getLogger("orb.billing")
    headers = {"Authorization": f"Bearer {MP_ACCESS_TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.get(
                f"{MP_API}/preapproval/search",
                headers=headers,
                params={"payer_email": identity["email"], "limit": 20, "offset": 0},
            )
            if response.status_code != 200:
                logger.warning("Premium recovery search provider_status=%s", response.status_code)
                raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"})
            result = response.json()
            items = result.get("results") if isinstance(result, dict) else None
            if not isinstance(items, list):
                return
            for item in items[:20]:
                if not isinstance(item, dict) or item.get("status") != "authorized":
                    continue
                provider_id = str(item.get("id") or "").strip()
                if not provider_id:
                    continue
                detail_response = await client.get(
                    f"{MP_API}/preapproval/{provider_id}", headers=headers
                )
                if detail_response.status_code != 200:
                    raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"})
                sub = detail_response.json()
                if not isinstance(sub, dict):
                    continue
                if str(sub.get("id") or "") != provider_id or sub.get("status") != "authorized":
                    continue
                if str(sub.get("reason") or "").strip() != "Orb Premium":
                    continue
                payer = str(sub.get("payer_email") or item.get("payer_email") or "").strip().lower()
                if payer and payer != identity["email"]:
                    continue
                checkout_ref = str(sub.get("external_reference") or "").strip()
                try:
                    if str(uuid.UUID(checkout_ref)) != checkout_ref.lower():
                        continue
                except (ValueError, AttributeError):
                    continue
                recurring = sub.get("auto_recurring") or {}
                if not isinstance(recurring, dict) or recurring.get("currency_id") != "BRL":
                    continue
                if recurring.get("frequency_type") != "months":
                    continue
                frequency = recurring.get("frequency")
                if frequency not in (1, 12):
                    continue
                plan = "monthly" if frequency == 1 else "yearly"
                try:
                    amount = round(float(recurring.get("transaction_amount")), 2)
                except (ValueError, TypeError):
                    continue
                expected = _configured_price(plan)
                if expected is None or amount != round(float(expected), 2):
                    continue
                # Never overwrite a subscription linked to another Orb account.
                with _db() as conn:
                    owner = conn.execute(
                        "SELECT customer_ref FROM billing_subscriptions "
                        "WHERE checkout_ref=? OR (provider='mercadopago' AND provider_subscription_id=?) "
                        "LIMIT 1", (checkout_ref, provider_id)
                    ).fetchone()
                if owner and owner["customer_ref"] != identity["id"]:
                    logger.warning("Premium recovery account ownership conflict")
                    continue
                if not owner:
                    _save_checkout(
                        checkout_ref=checkout_ref,
                        customer_ref=identity["id"],
                        provider="mercadopago",
                        provider_subscription_id=provider_id,
                        checkout_id=None,
                        email=identity["email"],
                        plan=plan,
                        amount=amount,
                        status="active",
                        checkout_url=None,
                    )
                else:
                    _update_by_checkout_ref(checkout_ref, status="active", provider_subscription_id=provider_id)
                logger.info("Premium subscription recovered from provider for verified account")
                return
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("Premium recovery temporarily unavailable: %s", type(exc).__name__)
        raise HTTPException(503, detail={"code": "BILLING_RECOVERY_UNAVAILABLE"}) from exc


async def _next_renewal_for_account(identity: dict[str, Any]) -> str | None:
    """Display-only provider metadata. A missing date cannot block checkout/status."""
    row = next((r for r in _account_rows(identity)
                if r["status"] == "active" and r["provider"] == "mercadopago"
                and r["provider_subscription_id"]), None)
    if row is None or not MP_ACCESS_TOKEN:
        return None
    try:
        async with asyncio.timeout(3.0):
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.5, connect=1.5)) as client:
                response = await client.get(f"{MP_API}/preapproval/{row['provider_subscription_id']}",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"})
            if response.status_code != 200:
                return None
            data = response.json()
            if (not isinstance(data, dict) or data.get("id") != row["provider_subscription_id"]
                    or data.get("external_reference") != row["checkout_ref"]
                    or data.get("status") != "authorized"):
                return None
            value = data.get("next_payment_date")
            if not isinstance(value, str):
                return None
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                return None
            return date.astimezone(timezone.utc).isoformat()
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError):
        return None


def _shared_entitlements_enabled():
    # Paid Asaas access and cancellation remain available even when new sales
    # are paused. The owner has approved the production cutover.
    return _asaas_cutover_active()

async def _verified_shared_entitlement(identity):
    actor=str(uuid.UUID(identity["id"]))
    raw=await _billing_rpc("orb_group_access_v1",{"p_actor":actor})
    if raw is None:
        return None
    try:
        if not isinstance(raw,dict) or raw["userId"]!=actor or raw["provider"] not in ("asaas","mercadopago","courtesy"):
            raise ValueError("identity/provider")
        tier=raw["tier"]
        if tier not in ("individual","duo","family") or type(raw["seats"]) is not int or raw["seats"]!={"individual":1,"duo":2,"family":7}[tier]:
            raise ValueError("tier")
        role=raw["role"]
        if role not in ("owner","member") or (tier=="individual" and role!="owner"):
            raise ValueError("role")
        if raw["status"] not in ("active","cancel_at_end"):
            raise ValueError("status")
        end=datetime.fromisoformat(raw["validUntil"].replace("Z","+00:00"))
        if end.tzinfo is None:
            raise ValueError("expiry")
        if end<=datetime.now(timezone.utc):
            return None
        cents=raw["amountCents"]
        if type(cents) is not int or (cents != 0 if raw["provider"]=="courtesy" else cents<=0):
            raise ValueError("amount")
        gid=str(uuid.UUID(raw["subscriptionId"]))
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError):
        raise HTTPException(503,detail={"code":"PREMIUM_GROUP_INVALID_ENTITLEMENT"}) from None
    owner=role=="owner"
    if raw["provider"]=="courtesy":
        return {"userId":actor,"premium":True,"status":"active","developer":False,
            "premiumPlan":tier,"premiumSource":"courtesy","provider":None,
            "groupSubscriptionId":gid,"planTier":tier,"planSeats":raw["seats"],"planRole":role,
            "billingActive":False,"cancelAtPeriodEnd":False,"amount":0,"currency":"BRL",
            "contractedAmount":None,"contractedInterval":None,"nextRenewalAt":None,
            "premiumExpiresAt":end.isoformat() if end.year < 9999 else None,"checkoutRef":None}
    recurring=owner and raw["status"]=="active"
    return {"userId":actor,"premium":True,"status":"active","developer":False,
        "premiumPlan":"monthly","premiumSource":"billing","provider":raw["provider"],
        "groupSubscriptionId":gid,"planTier":tier,"planSeats":raw["seats"],"planRole":role,
        "billingActive":recurring,"cancelAtPeriodEnd":raw["status"]=="cancel_at_end",
        "amount":cents/100 if owner else 0.0,"currency":"BRL",
        "contractedAmount":cents/100 if owner else 0.0,"contractedInterval":"monthly" if owner else None,
        "nextRenewalAt":end.isoformat() if recurring else None,
        "premiumExpiresAt":end.isoformat(),"checkoutRef":None}

async def subscription_for_identity(
    identity: dict[str, Any],
    authorization: str | None,
    *,
    allow_legacy_recovery: bool = True,
) -> dict[str, Any]:
    """Resolve verified account access; keep slower legacy recovery off app startup."""
    # A developer preview or a provider-verified active local subscription is
    # already a known entitlement. A transient Supabase or Mercado Pago delay
    # must not force a paid user (or the developer) through slow recovery.
    known = _subscription_state(identity)
    if known["premium"] and (identity["developer"] or known["billingActive"]):
        known["nextRenewalAt"] = await _next_renewal_for_account(identity)
        return known
    receipts = await _mp_cancel_status_receipts(identity)
    if receipts:
        retained = _mp_cancel_projection(identity, receipts)
        if retained["premium"]:
            return retained
    courtesy = await _verified_courtesy_entitlement(authorization)

    # A valid, unexpired courtesy grant is already verified by Supabase.
    # Never make its recognition depend on Mercado Pago availability.
    if courtesy["premium"]:
        return _subscription_state(identity, courtesy)

    if _shared_entitlements_enabled() or _asaas_pilot_identity(identity) or await _pilot_group_member(identity):
        shared=await _verified_shared_entitlement(identity)
        if shared is not None:
            return shared

    await _reconcile_mp_account(identity)
    if not _subscription_state(identity)["premium"]:
        await _recover_persisted_mp_link(identity, authorization)
    if allow_legacy_recovery and not _subscription_state(identity)["premium"]:
        await _recover_mp_subscription_by_email(identity)

    state = _subscription_state(identity, courtesy)
    if receipts and not state["premium"]:
        return _mp_cancel_projection(identity, receipts)
    state["nextRenewalAt"] = await _next_renewal_for_account(identity)
    return state


STATUS_BUDGET_SECONDS = 16.0
CHECKOUT_BUDGET_SECONDS = 35.0
_checkout_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


# Additive read-only group projection. Do not grant production benefits from
# this staging model until verified payment reconciliation is implemented.
def _group_service_headers():
    key = (os.getenv("ORB_PREMIUM_SUPABASE_SERVICE_KEY") or
           os.getenv("SUPABASE_SERVICE_ROLE_KEY") or
           os.getenv("SUPABASE_SECRET_KEY") or
           os.getenv("ORB_SENSE_SUPABASE_SERVICE_KEY") or "").strip()
    if not key:
        raise HTTPException(503, detail={"code": "PREMIUM_GROUP_STORAGE_UNAVAILABLE"})
    headers = {"apikey": key, "Accept": "application/json"}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = "Bearer " + key
    return headers

async def _group_snapshot_for_actor(actor: str):
    try:
        actor = str(uuid.UUID(actor))
    except (ValueError, TypeError):
        raise HTTPException(401, detail={"code": "INVALID_ACCOUNT"}) from None
    headers = _group_service_headers()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) as client:
            response = await client.post(
                SUPABASE_URL + "/rest/v1/rpc/orb_premium_v2_snapshot",
                headers=headers, json={"p_actor": actor})
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict) or not isinstance(value.get("invites"), list):
            raise ValueError("Invalid group snapshot")
        return {"userId": actor, "group": value.get("group"),
                "invites": value["invites"], "managementEnabled": _group_mutations_enabled() or _pilot_group_management(value,actor)}
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, detail={"code": "PREMIUM_GROUP_STORAGE_UNAVAILABLE"}) from None

@router.get("/premium/group")
async def premium_group_snapshot(authorization: str | None = Header(default=None)):
    identity = await _verified_identity(authorization, allow_local=True)
    return await _group_snapshot_for_actor(identity["id"])

# Use integer cents and microseconds; never floating point for money.
# All dates and paid credit are server-verified, not supplied by the app.
def _quote_plan_change(current: str, target: str, paid_cents: int,
                       period_start: datetime, period_end: datetime, at: datetime):
    from decimal import Decimal, ROUND_HALF_UP
    if current not in SANDBOX_TIERS or target not in SANDBOX_TIERS or current == target:
        raise ValueError("INVALID_PLAN_CHANGE")
    if type(paid_cents) is not int or paid_cents <= 0:
        raise ValueError("PAID_PERIOD_REQUIRED")
    if any(t.tzinfo is None or t.utcoffset() is None for t in (period_start, period_end, at)):
        raise ValueError("INVALID_PERIOD")
    if not period_start <= at < period_end:
        raise ValueError("INVALID_PERIOD")
    # Legacy annual contracts require their own verified credit policy.
    if not 27 <= (period_end - period_start).total_seconds() / 86400 <= 32:
        raise ValueError("MONTHLY_PAID_PERIOD_REQUIRED")
    before, after = SANDBOX_TIERS[current], SANDBOX_TIERS[target]
    def micros(delta):
        return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    remaining = Decimal(micros(period_end-at)) / Decimal(micros(period_end-period_start))
    downgrade = after["seats"] < before["seats"]
    due = 0
    if target == "family" and not downgrade:
        due = int((Decimal(max(0,after["cents"]-paid_cents))*remaining)
                  .quantize(Decimal("1"),rounding=ROUND_HALF_UP))
    return {
        "fromTier":current,"toTier":target,"currency":"BRL",
        "chargeNowCents":due,"nextRenewalCents":after["cents"],
        "nextRenewalAt":period_end.astimezone(timezone.utc).isoformat(),
        "effective": "next_renewal" if downgrade else ("after_payment" if due else "after_authorization"),
        "nextProvider":"asaas",
        "paidCreditCents":paid_cents,
        "requiresVerifiedAuthorization":True
    }

# Kept fail-closed until the provider reconciliation, legacy subscription
# conflict check and entitlement cutover have all been implemented and tested.
def _group_mutations_enabled():
    # Existing pilot members retain management; public shared plan launch
    # follows the already announced date, independently of sales pause.
    return _shared_entitlements_enabled() and _asaas_shared_launch_reached()

async def _group_candidate_eligible(identity):
    actor=str(uuid.UUID(identity["id"]))
    if identity.get("developer") is True:
        raise HTTPException(409,detail={"code":"RECIPIENT_UNAVAILABLE"})
    snapshot=await _billing_rpc("orb_premium_v2_checkout_preflight",{"p_actor":actor})
    if (not isinstance(snapshot,dict) or type(snapshot.get("hasMembership")) is not bool
        or type(snapshot.get("hasCourtesy")) is not bool or not isinstance(snapshot.get("legacyLinks"),list)
        or "openIntent" not in snapshot):
        raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"})
    if snapshot["hasMembership"] or snapshot["hasCourtesy"] or snapshot.get("openIntent") is not None:
        raise HTTPException(409,detail={"code":"RECIPIENT_UNAVAILABLE"})
    try:
        await _asaas_assert_no_legacy_contract(identity,snapshot)
    except HTTPException as exc:
        if exc.status_code==409:
            raise HTTPException(409,detail={"code":"RECIPIENT_UNAVAILABLE"}) from None
        raise

async def _group_check_invite(actor, fields):
    # Verify owner/paid plan BEFORE looking up another user's identity.
    paid=await _billing_rpc("orb_group_access_v1",{"p_actor":actor})
    if (not isinstance(paid,dict) or paid.get("userId")!=actor or paid.get("role")!="owner"
        or paid.get("subscriptionId")!=fields["p_subscription"]):
        raise HTTPException(403,detail={"code":"NOT_OWNER"})
    if paid.get("status")!="active":
        raise HTTPException(409,detail={"code":"SUBSCRIPTION_INACTIVE"})
    if paid.get("tier") not in ("duo","family"):
        raise HTTPException(409,detail={"code":"NO_SHARED_PLAN"})
    if fields["p_recipient"]==actor:
        raise HTTPException(409,detail={"code":"INVALID_RECIPIENT"})
    try:
        candidate=await _asaas_activation_identity(fields["p_recipient"])
        await _group_candidate_eligible(candidate)
    except HTTPException as exc:
        # The inviter must not learn the recipient's email, provider status,
        # billing history, account existence or internal provider error codes.
        if exc.status_code in (401,403,404,409):
            raise HTTPException(409,detail={"code":"RECIPIENT_UNAVAILABLE"}) from None
        raise HTTPException(503,detail={"code":"PREMIUM_RECIPIENT_VERIFICATION_UNAVAILABLE"}) from None

async def _group_check_accept(identity, fields):
    actor=str(uuid.UUID(identity["id"]))
    ctx=await _billing_rpc("orb_premium_v2_invite_response_context",{"p_actor":actor,"p_invite":fields["p_invite"]})
    if not isinstance(ctx,dict) or ctx.get("id")!=fields["p_invite"]:
        raise HTTPException(403,detail={"code":"INVITE_NOT_FOUND"})
    if ctx.get("status")=="pending":
        await _group_candidate_eligible(identity)
    # The SQL transaction rechecks receipt, group, slot, invite expiry and
    # conflicts under lock. Completed invitation responses are idempotent.


class GroupInviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subscriptionId: uuid.UUID
    recipientId: uuid.UUID

class GroupRespondRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inviteId: uuid.UUID
    accept: bool

class GroupRemoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subscriptionId: uuid.UUID
    memberId: uuid.UUID

class GroupRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inviteId: uuid.UUID

async def _group_mutation(authorization, function, fields):
    identity = await _verified_identity(authorization)  # real verification for writes
    if not _group_mutations_enabled() and not await _pilot_group_action(identity,function,fields):
        raise HTTPException(409, detail={"code":"PREMIUM_GROUPS_NOT_LIVE"})
    actor = str(uuid.UUID(identity["id"]))
    if function == "invite":
        await _group_check_invite(actor,fields)
    elif function == "respond" and fields.get("p_accept"):
        await _group_check_accept(identity,fields)
    allowed = {"invite":"orb_premium_v2_invite","respond":"orb_premium_v2_respond",
               "remove":"orb_premium_v2_remove","revoke":"orb_premium_v2_revoke",
               "leave":"orb_premium_v2_leave"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            result = await client.post(SUPABASE_URL+"/rest/v1/rpc/"+allowed[function],
                headers=_group_service_headers(),json={"p_actor":actor,**fields})
        if result.status_code >= 400:
            try:
                error = result.json()
                code = error.get("message")
            except (ValueError,AttributeError,TypeError):
                code = None
            if not isinstance(code,str):
                code=None
            if code in {"NOT_OWNER","INVITE_NOT_FOUND"}:
                raise HTTPException(403,detail={"code":code})
            if code in {"PLAN_FULL","RECIPIENT_UNAVAILABLE","INVALID_RECIPIENT",
                         "SUBSCRIPTION_INACTIVE","NO_SHARED_PLAN","CANNOT_REMOVE_OWNER","INVALID_RESPONSE"}:
                raise HTTPException(409,detail={"code":code})
            raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"})
        value=result.json()
        if function=="leave" and type(value) is not bool:
            raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"})
        return {"userId":actor,"result":value}
    except (httpx.HTTPError,ValueError,TypeError):
        raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"}) from None

@router.post("/premium/group/invite")
async def premium_group_invite(body: GroupInviteRequest, authorization: str | None = Header(default=None)):
    return await _group_mutation(authorization,"invite",{"p_subscription":str(body.subscriptionId),"p_recipient":str(body.recipientId)})

@router.post("/premium/group/respond")
async def premium_group_respond(body: GroupRespondRequest, authorization: str | None = Header(default=None)):
    return await _group_mutation(authorization,"respond",{"p_invite":str(body.inviteId),"p_accept":body.accept})

@router.post("/premium/group/remove")
async def premium_group_remove(body: GroupRemoveRequest, authorization: str | None = Header(default=None)):
    return await _group_mutation(authorization,"remove",{"p_subscription":str(body.subscriptionId),"p_member":str(body.memberId)})

@router.post("/premium/group/revoke")
async def premium_group_revoke(body: GroupRevokeRequest, authorization: str | None = Header(default=None)):
    return await _group_mutation(authorization,"revoke",{"p_invite":str(body.inviteId)})

class GroupLeaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subscriptionId: uuid.UUID

@router.post("/premium/group/leave")
async def premium_group_leave(body: GroupLeaveRequest, authorization: str | None = Header(default=None)):
    # Actor is exclusively the verified session, never a client-supplied member.
    return await _group_mutation(authorization,"leave",{"p_subscription":str(body.subscriptionId)})

@router.get("/premium/group/expired-invites/{subscription_id}")
async def premium_group_expired_invites(subscription_id:uuid.UUID, authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    actor=str(uuid.UUID(identity["id"]))
    group=(await _group_snapshot_for_actor(actor)).get("group")
    if (not isinstance(group,dict) or group.get("id")!=str(subscription_id)
        or group.get("role")!="owner" or group.get("status")!="active"):
        raise HTTPException(403,detail={"code":"NOT_OWNER"})
    rows=await _billing_rpc("orb_premium_v2_expired_invites",{"p_actor":actor,"p_subscription":str(subscription_id)})
    try:
        if not isinstance(rows,list) or len(rows)>50:
            raise ValueError("history")
        items=[]
        for row in rows:
            invite=str(uuid.UUID(row["id"]))
            user=str(uuid.UUID(row["userId"]))
            expires=datetime.fromisoformat(row["expiresAt"].replace("Z","+00:00"))
            if user==actor or expires.tzinfo is None or expires>datetime.now(timezone.utc):
                raise ValueError("history scope")
            items.append({"id":invite,"userId":user,"expiresAt":expires.isoformat()})
        if len({x["userId"] for x in items})!=len(items):
            raise ValueError("duplicate")
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"}) from None
    return {"userId":actor,"items":items,"managementEnabled":_group_mutations_enabled()}

class PremiumNotificationsReadRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    ids: list[uuid.UUID]=Field(min_length=1,max_length=100)

@router.get("/premium/group/notifications")
async def premium_group_notifications(limit:int=Query(default=50,ge=1,le=100),authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    actor=str(uuid.UUID(identity["id"]))
    value=await _billing_rpc("orb_premium_v2_notifications",{"p_actor":actor,"p_limit":limit})
    if (not isinstance(value,dict) or not isinstance(value.get("items"),list)
        or len(value["items"])>limit or type(value.get("unreadCount")) is not int or value["unreadCount"]<0):
        raise HTTPException(503,detail={"code":"PREMIUM_NOTIFICATIONS_UNAVAILABLE"})
    return {"userId":actor,"items":value["items"],"unreadCount":value["unreadCount"],
        "managementEnabled":_group_mutations_enabled() or _pilot_group_management(await _pilot_group_snapshot(actor),actor)}

@router.post("/premium/group/notifications/read")
async def premium_group_notifications_read(body:PremiumNotificationsReadRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    actor=str(uuid.UUID(identity["id"]))
    ids=list(dict.fromkeys(str(x) for x in body.ids))
    value=await _billing_rpc("orb_premium_v2_notifications_read",{"p_actor":actor,"p_ids":ids})
    if type(value) is not int or not 0<=value<=len(ids):
        raise HTTPException(503,detail={"code":"PREMIUM_NOTIFICATIONS_UNAVAILABLE"})
    return {"userId":actor,"updated":value}

class PremiumPlanChangeQuoteRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    targetPlan: Literal["individual","duo","family"]
    retainedMemberIds: list[uuid.UUID]|None=Field(default=None,max_length=6)
    prepare: bool=False

@router.post("/premium/plan-change/quote")
async def premium_plan_change_quote(body:PremiumPlanChangeQuoteRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    actor=str(uuid.UUID(identity["id"]))
    if identity.get("developer"):
        raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    if not released(body.targetPlan):
        raise HTTPException(409,detail={"code":"SHARED_NOT_RELEASED"})
    keep=None if body.retainedMemberIds is None else [str(x) for x in body.retainedMemberIds]
    if keep is not None and (len(set(keep))!=len(keep) or actor in keep
        or len(keep)>SANDBOX_TIERS[body.targetPlan]["seats"]-1):
        raise HTTPException(422,detail={"code":"INVALID_RETAINED_MEMBERS"})
    if _mp_shared_management.enabled():
        current=await _billing_rpc("orb_premium_v2_paid_entitlement",{"p_actor":actor})
        if isinstance(current,dict) and current.get("provider")=="mercadopago":
            raise HTTPException(409,detail={"code":"MP_PLAN_CHANGE_NOT_AVAILABLE"})
    # The database derives the price, receipt, owner and membership itself.
    # Preparing a draft neither schedules a plan change nor charges the card.
    value=await _billing_rpc("orb_premium_v2_quote_change",{"p_actor":actor,"p_target":body.targetPlan,
        "p_keep":keep,"p_prepare":body.prepare})
    if (not isinstance(value,dict) or value.get("toTier")!=body.targetPlan or value.get("currency")!="BRL"
        or value.get("fromTier") not in SANDBOX_TIERS or value.get("fromTier")==body.targetPlan
        or type(value.get("chargeNowCents")) is not int or value["chargeNowCents"]<0
        or value.get("nextRenewalCents")!=SANDBOX_TIERS[body.targetPlan]["cents"]
        or value.get("executionEnabled") is not False
        or value.get("requiresVerifiedAuthorization") is not True
        or (body.prepare and not value.get("quoteId"))):
        raise HTTPException(503,detail={"code":"PREMIUM_PLAN_QUOTE_UNAVAILABLE"})
    # Never display a charge inconsistent with the published commercial policy.
    current=SANDBOX_TIERS[value["fromTier"]]
    target=SANDBOX_TIERS[body.targetPlan]
    charge=value["chargeNowCents"]
    if (body.targetPlan!="family" and charge!=0
        or target["seats"]<current["seats"] and charge!=0
        or charge>target["cents"]):
        raise HTTPException(503,detail={"code":"PREMIUM_PLAN_QUOTE_UNAVAILABLE"})
    return {**value,"userId":actor,"executionEnabled":False,"draftOnly":True}

async def _reprice_provider_payments(contract):
    creds=_asaas_production_credentials()
    if not creds or not _asaas_provider_id(contract):
        raise HTTPException(503,detail={"code":"ASAAS_PROVIDER_READ_FAILED"})
    rows=[]
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        for offset in range(0,10000,100):
            r=await client.get(ASAAS_PRODUCTION_URL+"/subscriptions/"+contract+"/payments",
                params={"offset":offset,"limit":100},
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
            r.raise_for_status()
            obj=r.json()
            if not isinstance(obj.get("data"),list) or type(obj.get("hasMore")) is not bool:
                raise ValueError("Incomplete provider listing")
            rows.extend(obj["data"])
            if not obj["hasMore"]: return rows
    raise ValueError("Provider listing limit exceeded")

@router.get("/premium/plan-change/reprice/{quote_id}")
async def premium_reprice_preflight(quote_id:uuid.UUID,authorization:str|None=Header(default=None)):
    from premium_reprice import prepare_reprice,PRICES
    from datetime import timedelta
    from decimal import Decimal
    identity=await _verified_identity(authorization)
    if identity.get("developer"):
        raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    actor=str(uuid.UUID(identity["id"]))
    ctx=await _billing_rpc("orb_reprice_context",{"p_actor":actor,"p_quote":str(quote_id)})
    try:
        if ctx.get("executionEnabled") is not False or ctx["renewalCents"]!=PRICES[ctx["target"]]:
            raise ValueError("Invalid quote")
        contract=ctx["contract"]
        receipt=await _asaas_verified_object("payments",ctx["receipt"])
        sub=await _asaas_verified_object("subscriptions",contract)
        if (receipt.get("subscription")!=contract or receipt.get("customer")!=sub.get("customer")
            or receipt.get("status") not in ("CONFIRMED","RECEIVED") or receipt.get("deleted") is True
            or receipt.get("billingType")!="CREDIT_CARD" or Decimal(str(receipt["value"]))*100!=ctx["paidCents"]):
            raise ValueError("Receipt changed")
        payments=await _reprice_provider_payments(contract)
        if len([p for p in payments if p.get("id")==receipt["id"] and p.get("status")==receipt["status"] and p.get("value")==receipt["value"]])!=1:
            raise ValueError("Receipt absent from listing")
        # Match the existing receipt convention: midnight Brazil UTC-03.
        tz=timezone(timedelta(hours=-3))
        renewal=datetime.fromisoformat(ctx["renewal"].replace("Z","+00:00")).astimezone(tz).date()
        today=datetime.now(tz).date()
        plan=prepare_reprice(sub,payments,contract=contract,customer=sub["customer"],
            current=ctx["current"],target=ctx["target"],renewal=renewal,now=today)
    except (httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        raise HTTPException(409,detail={"code":"REPRICE_PROVIDER_REVIEW_REQUIRED"}) from None
    return {"userId":actor,"quoteId":str(quote_id),"fromTier":ctx["current"],"toTier":ctx["target"],
        "chargeNowCents":ctx["chargeCents"],"nextRenewalCents":plan["target_cents"],
        "nextRenewalDate":renewal.isoformat(),"updatePendingPayments":plan["payload"]["updatePendingPayments"],
        "providerPreflightPassed":True,"executionEnabled":False,"entitlementGranted":False}

def _reprice_execution_enabled():
    # Explicit launch gate; live tokenization and end-to-end financial
    # certification are required before changing this constant.
    return False

class _ProductionRepriceProvider:
    async def read(self,contract):
        return await _asaas_verified_object("subscriptions",contract),await _reprice_provider_payments(contract)
    async def payment(self,payment):
        return await _asaas_verified_object("payments",payment)
    async def _write(self,method,path,payload):
        if not _reprice_execution_enabled() or not _asaas_sales_enabled():
            raise HTTPException(503,detail={"code":"REPRICE_EXECUTION_DISABLED"})
        creds=_asaas_production_credentials()
        if not creds: raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT,follow_redirects=False) as client:
            r=await client.request(method,ASAAS_PRODUCTION_URL+path,json=payload,
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
            r.raise_for_status()
            return r.json()
    async def create_proration(self,operation,customer,amount):
        payload={"billingTypes":["CREDIT_CARD"],"chargeTypes":["DETACHED"],
            "customer":customer,"minutesToExpire":60,"externalReference":operation,
            "callback":{k:PUBLIC_BASE_URL+"/api/billing/return/asaas-production?result="+v for k,v in
                (("successUrl","success"),("cancelUrl","cancel"),("expiredUrl","expired"))},
            "items":[_asaas_checkout_item("Orb Premium - Upgrade","Diferenca proporcional do periodo atual",amount)]}
        value=await self._write("POST","/checkouts",payload)
        return _asaas_provider_id(value.get("id"))
    async def update(self,contract,payload):
        if not _asaas_provider_id(contract) or set(payload)!={"value","updatePendingPayments"}:
            raise ValueError("Invalid price update")
        await self._write("PUT","/subscriptions/"+contract,payload)

def _require_reprice_execution():
    if not _reprice_execution_enabled() or not _asaas_sales_enabled():
        raise HTTPException(503,detail={"code":"REPRICE_EXECUTION_DISABLED"})

@router.post("/premium/plan-change/reprice/{quote_id}/accept")
async def premium_accept_reprice(quote_id:uuid.UUID,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    _require_reprice_execution()
    if identity.get("developer"): raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    actor=str(uuid.UUID(identity["id"]))
    result=await _billing_rpc("orb_reprice_accept",{"p_actor":actor,"p_quote":str(quote_id)})
    try:
        operation=str(uuid.UUID(result["id"]))
        if result.get("executionEnabled") is not False: raise ValueError("Invalid acceptance")
    except (KeyError,ValueError,TypeError,AttributeError):
        raise HTTPException(503,detail={"code":"REPRICE_ACCEPT_REVIEW"}) from None
    return {"userId":actor,"operationId":operation,"state":result["state"],"chargeNowCents":result["chargeCents"]}

@router.post("/premium/plan-change/operation/{operation_id}/advance")
async def premium_advance_reprice(operation_id:uuid.UUID,authorization:str|None=Header(default=None)):
    from premium_reprice_flow import advance
    from datetime import timedelta
    identity=await _verified_identity(authorization)
    _require_reprice_execution()
    if identity.get("developer"): raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    actor=str(uuid.UUID(identity["id"]))
    try:
        async with _checkout_locks.setdefault(actor,asyncio.Lock()):
            result=await advance(actor,str(operation_id),_billing_rpc,_ProductionRepriceProvider(),
                datetime.now(timezone(timedelta(hours=-3))).date(),enabled=True)
    except (httpx.HTTPError,ValueError,KeyError,TypeError,AttributeError,ArithmeticError):
        raise HTTPException(409,detail={"code":"REPRICE_OPERATION_REVIEW_REQUIRED"}) from None
    if result.get("checkoutId"):
        result["checkoutUrl"]="https://asaas.com/checkoutSession/show?id="+quote(result.pop("checkoutId"),safe="")
    return {"userId":actor,"operationId":str(operation_id),**result}

async def _plan_switch_journal(actor, quote_id, action):
    value=await _billing_rpc("orb_switch_journal_draft",{
        "p_actor":actor,"p_quote":str(quote_id),"p_action":action})
    if value is None and action=="read":
        raise HTTPException(404,detail={"code":"PLAN_SWITCH_NOT_PREPARED"})
    if (not isinstance(value,dict) or value.get("executionEnabled") is not False
        or value.get("state") not in ("prepared","authorization_review","manual_review","abandoned")
        or type(value.get("revision")) is not int or value["revision"]<0):
        raise HTTPException(503,detail={"code":"PLAN_SWITCH_JOURNAL_UNAVAILABLE"})
    try:
        journal_id=str(uuid.UUID(value["id"]))
    except (ValueError,TypeError,KeyError,AttributeError):
        raise HTTPException(503,detail={"code":"PLAN_SWITCH_JOURNAL_UNAVAILABLE"}) from None
    return {"id":journal_id,"state":value["state"],"revision":value["revision"],
        "executionEnabled":False,"draftOnly":True}

@router.post("/premium/plan-change/journal/{quote_id}")
async def prepare_plan_switch_journal(quote_id:uuid.UUID,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if identity.get("developer"):
        raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    return await _plan_switch_journal(str(uuid.UUID(identity["id"])),quote_id,"prepare")

@router.get("/premium/plan-change/journal/{quote_id}")
async def read_plan_switch_journal(quote_id:uuid.UUID,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if identity.get("developer"):
        raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    return await _plan_switch_journal(str(uuid.UUID(identity["id"])),quote_id,"read")

def _premium_payment_policy():
    sales = _asaas_sales_enabled()
    cutover = _asaas_cutover_active()
    return {
        "newSubscriptionProvider": "asaas",
        "planChangeProvider": "asaas",
        "legacyRenewalProvider": "mercadopago",
        "legacyRenewalsPreserved": True,
        "customerChoosesProvider": False,
        "customerChoosesPaymentMethod": True,
        "asaasProductionReady": sales,
        "asaasProductionCredentialsConfigured": _asaas_production_credentials() is not None,
        "cutoverActive": cutover,
        "currentNewSubscriptionProvider": "asaas" if cutover else "mercadopago",
        "sharedProductionEnabled": sales and _asaas_shared_launch_reached(),
        "cancellation": {
            "scope": "asaas",
            "ordinaryCancellation": "stop_renewal_keep_paid_period",
            "ordinaryCancellationAutomaticRefund": False,
            "legalWithdrawalDays": 7,
            "legalWithdrawalRefund": "statutory_right",
            "otherStatutoryRefundsPreserved": True,
            "refundRequestHandling": "support_review",
            "providerReversalHandling": "verified_financial_event",
            "legacyPaidPeriodPreservationVerified": False
        },
        "migration": {
            "requiresVerifiedNewAuthorization": True,
            "preservePaidPeriod": True,
            "preventOverlappingRenewals": True,
            "individualToDuoImmediateChargeCents": 0,
            "familyUpgradeProration": "paid_cycle_credit",
            "downgradeEffective": "next_renewal"
        },
        "methods": [
            {"id": "credit_card", "provider": "asaas", "renewal": "automatic",
             "productionEnabled": sales, "sandboxEnabled": _asaas_sandbox_ready()},
            {"id": "pix_automatic", "provider": "asaas", "renewal": "automatic",
             "productionEnabled": False, "sandboxEnabled": False},
            {"id": "pix", "provider": "asaas", "renewal": "manual",
             "productionEnabled": False, "sandboxEnabled": False}
        ]
    }

# Production secrets are intentionally distinct from the current sandbox.
# No checkout or money movement is performed by these readiness endpoints.
ASAAS_PRODUCTION_URL = "https://api.asaas.com/v3"
def _asaas_production_credentials():
    key = os.getenv("ASAAS_PRODUCTION_API_KEY", "").strip()
    token = os.getenv("ASAAS_PRODUCTION_WEBHOOK_TOKEN", "").strip()
    if not key or not token or key == ASAAS_API_KEY or token == ASAAS_WEBHOOK_TOKEN or len(token)<32:
        return None
    return key, token

async def _asaas_production_probe():
    creds = _asaas_production_credentials()
    if not creds:
        raise HTTPException(503, detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r = await client.get(ASAAS_PRODUCTION_URL+"/myAccount/status/",
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
        if r.status_code != 200:
            raise HTTPException(502,detail={"code":"ASAAS_PRODUCTION_API_REJECTED","providerStatus":r.status_code})
        state=r.json().get("general")
        return state if state in {"APPROVED","PENDING","AWAITING_APPROVAL","REJECTED"} else "UNKNOWN"
    except (httpx.HTTPError,ValueError,AttributeError):
        raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_PROBE_FAILED"}) from None

async def _asaas_production_webhook_configuration():
    creds = _asaas_production_credentials()
    if not creds:
        return {"status":"not_configured"}
    expected = PUBLIC_BASE_URL.rstrip("/") + "/api/billing/webhooks/asaas-production"
    required = (_ASAAS_SETTLEMENT_EVENTS | _ASAAS_REVERSAL_EVENTS |
                _ASAAS_SUBSCRIPTION_STOP_EVENTS | {"PAYMENT_OVERDUE","CHECKOUT_PAID","CHECKOUT_CREATED"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r = await client.get(ASAAS_PRODUCTION_URL+"/webhooks",
                params={"offset":0,"limit":100},
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
        if r.status_code != 200:
            return {"status":"api_rejected","http":r.status_code}
        data = r.json()
        if not isinstance(data,dict) or not isinstance(data.get("data"),list):
            return {"status":"invalid_listing"}
        if data.get("hasMore") is not False:
            return {"status":"incomplete_listing"}
        if not all(isinstance(item,dict) for item in data["data"]):
            return {"status":"invalid_listing"}
        matches = [item for item in data["data"] if item.get("url")==expected]
        if not matches:
            return {"status":"not_found_on_page","hasMore":data.get("hasMore") is True}
        hook = matches[0]
        token = hook.get("authToken")
        token_match = (hmac.compare_digest(token.encode("utf-8"),creds[1].encode("utf-8"))
                       if isinstance(token,str) and token and "*" not in token else None)
        events = hook.get("events")
        missing = sorted(required-set(events)) if isinstance(events,list) and all(isinstance(x,str) for x in events) else None
        return {"status":"found","matches":len(matches),"enabled":hook.get("enabled") is True,
                "interrupted":hook.get("interrupted"),"tokenMatches":token_match,"missingEvents":missing}
    except (httpx.HTTPError,ValueError,AttributeError,TypeError):
        return {"status":"unavailable"}

async def _repair_production_webhook():
    # Explicit maintenance only; no checkout, subscription or payment writes.
    if (os.getenv("ORB_ASAAS_WEBHOOK_MAINTENANCE")!="REPAIR_EXISTING_ORB_HOOK"
        or _asaas_sales_enabled() or _asaas_pilot_owner() or _asaas_shared_pilot_owners()):
        return "disabled"
    creds=_asaas_production_credentials()
    if not creds or await _asaas_production_probe()!="APPROVED":
        return "account_not_ready"
    expected="https://orb-4mrh.onrender.com/api/billing/webhooks/asaas-production"
    if PUBLIC_BASE_URL.rstrip("/")+"/api/billing/webhooks/asaas-production"!=expected:
        return "unexpected_url"
    required=(_ASAAS_SETTLEMENT_EVENTS | _ASAAS_REVERSAL_EVENTS |
              _ASAAS_SUBSCRIPTION_STOP_EVENTS | {"PAYMENT_OVERDUE","CHECKOUT_PAID","CHECKOUT_CREATED"})
    headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r=await client.get(ASAAS_PRODUCTION_URL+"/webhooks",params={"offset":0,"limit":100},headers=headers)
            r.raise_for_status()
            data=r.json()
            hooks=data.get("data")
            if not isinstance(hooks,list) or data.get("hasMore") is not False or not all(isinstance(h,dict) for h in hooks):
                return "incomplete_listing"
            matches=[h for h in hooks if isinstance(h,dict) and h.get("url")==expected]
            if len(matches)!=1:
                return "ambiguous_hook"
            h=matches[0]
            hook_id=_asaas_provider_id(h.get("id"))
            events=h.get("events")
            if (not hook_id or h.get("enabled") is not True or h.get("interrupted") is not False
                or not isinstance(events,list) or not all(isinstance(e,str) for e in events)):
                return "hook_review"
            missing=required-set(events)
            if not missing:
                return "events_already_complete"
            # Preserve all existing settings and events; reuse the existing
            # receiver secret, not the API key. No secrets enter logs.
            r=await client.put(ASAAS_PRODUCTION_URL+"/webhooks/"+hook_id,
                headers=headers,json={"events":sorted(set(events)|required),"authToken":creds[1]})
            if r.status_code!=200:
                return "provider_rejected_"+str(r.status_code)
            saved=r.json()
            if not isinstance(saved,dict) or saved.get("id")!=hook_id:
                return "update_review"
        result=await _asaas_production_webhook_configuration()
        if (result.get("status")=="found" and result.get("matches")==1
            and result.get("enabled") is True and result.get("interrupted") is False
            and result.get("missingEvents")==[] and result.get("tokenMatches") is not False):
            return "events_verified_token_configured_delivery_pending"
        return "readback_review"
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        return "maintenance_review"

_production_startup_checked = False
@router.on_event("startup")
async def _asaas_production_startup_check():
    global _production_startup_checked
    if _production_startup_checked or not _asaas_production_credentials():
        return
    _production_startup_checked = True
    log = logging.getLogger("uvicorn.error")
    try:
        account = await _asaas_production_probe()
        log.info("Asaas production read-only probe accountStatus=%s",account)
    except HTTPException as exc:
        detail=exc.detail if isinstance(exc.detail,dict) else {}
        log.warning("Asaas production probe failed HTTP=%s providerHTTP=%s",exc.status_code,detail.get("providerStatus"))
        return
    if os.getenv("ORB_ASAAS_WEBHOOK_MAINTENANCE")=="REPAIR_EXISTING_ORB_HOOK":
        try:
            log.info("Asaas production webhook maintenance=%s",await _repair_production_webhook())
        except Exception as exc:
            log.warning("Asaas production webhook maintenance failed type=%s",type(exc).__name__)
    result=await _asaas_production_webhook_configuration()
    log.info("Asaas production webhook configuration=%s",result)
    try:
        snapshot=await _group_snapshot_for_actor(str(uuid.uuid4()))
        log.info("Asaas production Supabase service read=%s",snapshot.get("group") is None)
    except HTTPException as exc:
        log.warning("Asaas production Supabase service read failed HTTP=%s",exc.status_code)

@router.get("/premium/asaas/production-diagnostic")
async def asaas_production_diagnostic(authorization: str | None = Header(default=None)):
    identity=await _verified_identity(authorization)
    if not identity["developer"]:
        raise HTTPException(403,detail={"code":"ASAAS_DIAGNOSTIC_OWNER_ONLY"})
    account,hook=await asyncio.gather(_asaas_production_probe(),_asaas_production_webhook_configuration())
    ready=_pilot_webhook_ready(hook)
    return {"userId":identity["id"],"environment":"production",
            "accountStatus":account,"salesEnabled":_asaas_sales_enabled(),
            "webhook":hook,"pilotWebhookReady":ready,
            "pilotPreflightReady":account=="APPROVED" and ready,
            "checkoutDeliveryRequired":True}

def _asaas_event_identifiers(body):
    if not isinstance(body,dict):
        raise HTTPException(400,detail={"code":"INVALID_ASAAS_EVENT"})
    def ident(v,limit=200):
        if not isinstance(v,str) or not v or len(v)>limit:
            return None
        if not all(c.isascii() and (c.isalnum() or c in "_-.") for c in v):
            return None
        return v
    def obj(k):
        v=body.get(k)
        return v if isinstance(v,dict) else {}
    checkout,payment,subscription=obj("checkout"),obj("payment"),obj("subscription")
    import re
    raw_event_id=body.get("id")
    event_id=raw_event_id if isinstance(raw_event_id,str) and re.fullmatch(r"[A-Za-z0-9_.&-]{1,200}",raw_event_id) else None
    event_type=ident(body.get("event"),80)
    if not event_id or not event_type:
        raise HTTPException(400,detail={"code":"INVALID_ASAAS_EVENT"})
    if not event_type.startswith(("CHECKOUT_","PAYMENT_","SUBSCRIPTION_")):
        return None
    return {"p_event_id":event_id,"p_event_type":event_type,
            "p_checkout_ref":ident(checkout.get("externalReference") or subscription.get("externalReference") or payment.get("externalReference")),
            "p_checkout_id":ident(checkout.get("id") or payment.get("checkoutSession")),
            "p_subscription_id":ident(subscription.get("id") or payment.get("subscription")),
            "p_payment_id":ident(payment.get("id"))}

@router.post("/webhooks/asaas-production")
async def asaas_production_webhook(request: Request, asaas_access_token: str | None = Header(default=None,alias="asaas-access-token")):
    creds=_asaas_production_credentials()
    if not creds:
        raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
    if not asaas_access_token or not hmac.compare_digest(asaas_access_token.encode("utf-8"),creds[1].encode("utf-8")):
        raise HTTPException(401,detail={"code":"INVALID_WEBHOOK_TOKEN"})
    try:
        body=await request.json()
    except ValueError:
        raise HTTPException(400,detail={"code":"INVALID_ASAAS_EVENT"}) from None
    fields=_asaas_event_identifiers(body)
    if fields is None:
        return {"ok":True,"ignored":True}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r=await client.post(SUPABASE_URL+"/rest/v1/rpc/orb_premium_v2_enqueue_asaas",
                headers=_group_service_headers(),json=fields)
        r.raise_for_status()
        inserted=r.json()
        if type(inserted) is not bool:
            raise ValueError("invalid inbox response")
        return {"ok":True,"duplicate":not inserted,"queued":True}
    except (httpx.HTTPError,ValueError,TypeError):
        # Return failure rather than acknowledging a lost event.
        raise HTTPException(503,detail={"code":"ASAAS_EVENT_STORAGE_UNAVAILABLE"}) from None

# Receipt reconciliation is separate from activation.  Only provider-confirmed
# payment evidence associated with our own persisted checkout is accepted.
async def _billing_rpc(name, fields):
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r=await client.post(SUPABASE_URL+"/rest/v1/rpc/"+name,
                headers=_group_service_headers(),json=fields)
        if r.status_code in (400,409):
            raise HTTPException(409,detail={"code":"ASAAS_RECEIPT_REVIEW_REQUIRED"})
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError,ValueError,TypeError):
        raise HTTPException(503,detail={"code":"ASAAS_RECONCILIATION_STORAGE_UNAVAILABLE"}) from None

def _asaas_provider_id(value):
    import re
    return value if isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}",value) else None

async def _asaas_verified_object(resource, object_id, *, allow_missing=False):
    if resource not in ("payments","subscriptions") or not _asaas_provider_id(object_id):
        raise HTTPException(409,detail={"code":"ASAAS_INVALID_PROVIDER_ID"})
    creds=_asaas_production_credentials()
    if not creds:
        raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r=await client.get(ASAAS_PRODUCTION_URL+"/"+resource+"/"+object_id,
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
        if r.status_code==404 and allow_missing:
            return None
        r.raise_for_status()
        obj=r.json()
        if not isinstance(obj,dict) or obj.get("id")!=object_id:
            raise ValueError("object mismatch")
        return obj
    except (httpx.HTTPError,ValueError,TypeError):
        raise HTTPException(503,detail={"code":"ASAAS_PROVIDER_READ_FAILED"}) from None

def _verified_receipt_fields(payment, subscription, intent):
    import calendar
    from decimal import Decimal,InvalidOperation
    from datetime import date, time, timedelta
    def reject():
        raise HTTPException(409,detail={"code":"ASAAS_RECEIPT_REVIEW_REQUIRED"})
    def cents(v):
        try:
            x=Decimal(str(v))*100
            if not x.is_finite() or x<=0 or x!=x.to_integral_value(): reject()
            return int(x)
        except (InvalidOperation,ValueError,TypeError,OverflowError): reject()
    if (payment.get("status") not in {"CONFIRMED","RECEIVED"}
        or payment.get("deleted") is True or payment.get("billingType")!="CREDIT_CARD"
        or subscription.get("cycle")!="MONTHLY" or subscription.get("billingType")!="CREDIT_CARD"
        or subscription.get("deleted") is True
        or subscription.get("id")!=payment.get("subscription")
        or not payment.get("customer") or payment.get("customer")!=subscription.get("customer")):
        reject()
    amount=cents(payment.get("value"))
    if amount!=intent.get("amountCents") or cents(subscription.get("value"))!=amount: reject()
    checkout=_asaas_provider_id(payment.get("checkoutSession"))
    sid=_asaas_provider_id(subscription.get("id"))
    pid=_asaas_provider_id(payment.get("id"))
    if not sid or not pid or not intent.get("checkoutId"): reject()
    if checkout is not None and checkout!=intent.get("checkoutId"): reject()
    if intent.get("subscriptionId") is None and checkout!=intent.get("checkoutId"): reject()
    if intent.get("subscriptionId") not in (None,sid): reject()
    # Use the provider's original cycle due date, not webhook arrival time.
    # Date-only payment fields are represented at start of day in Brazil.
    try:
        due=date.fromisoformat(payment.get("originalDueDate") or payment.get("dueDate"))
        paid=date.fromisoformat(payment.get("paymentDate") or payment.get("confirmedDate"))
        y,m=due.year+(due.month==12),due.month%12+1
        end=date(y,m,min(due.day,calendar.monthrange(y,m)[1]))
        tz=timezone(timedelta(hours=-3))
        fmt=lambda d:datetime.combine(d,time.min,tzinfo=tz).isoformat()
    except (ValueError,TypeError,OverflowError): reject()
    return {"p_intent":intent["id"],"p_checkout_id":checkout,"p_subscription_id":sid,
            "p_payment_id":pid,"p_amount_cents":amount,"p_paid_at":fmt(paid),
            "p_period_start":fmt(due),"p_period_end":fmt(end)}

async def _reconcile_reprice_proration_event(event_id,payment):
    from datetime import date
    from decimal import Decimal
    checkout=_asaas_provider_id(payment.get("checkoutSession"))
    if not checkout or payment.get("subscription") or payment.get("installment"):
        raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_NOT_RECURRING"})
    ctx=await _billing_rpc("orb_reprice_proration_context",{"p_checkout":checkout})
    if not isinstance(ctx,dict):
        raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_NOT_RECURRING"})
    try:
        amount=ctx["amountCents"]
        if (type(amount) is not int or amount<=0 or Decimal(str(payment["value"]))*100!=amount
            or ctx["checkoutId"]!=checkout or not _asaas_provider_id(payment.get("id"))
            or not _asaas_provider_id(payment.get("customer")) or ctx["customer"]!=payment["customer"]
            or payment.get("deleted") is True or payment.get("billingType")!="CREDIT_CARD"
            or payment.get("status") not in ("CONFIRMED","RECEIVED")):
            raise ValueError("Invalid detached payment")
        date.fromisoformat(payment.get("paymentDate") or payment.get("confirmedDate"))
        operation=str(uuid.UUID(ctx["id"]))
    except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        raise HTTPException(409,detail={"code":"PRORATION_PAYMENT_REVIEW_REQUIRED"}) from None
    result=await _billing_rpc("orb_reprice_record_proration_event",{"p_event_id":event_id,
        "p_id":operation,"p_checkout":checkout,"p_payment":payment["id"],
        "p_customer":payment["customer"],"p_amount":amount})
    if not isinstance(result,dict) or result.get("entitlementGranted") is not False:
        raise HTTPException(503,detail={"code":"PRORATION_RECONCILIATION_INVALID"})
    return result

async def _reconcile_verified_asaas_payment(event_id):
    event=await _billing_rpc("orb_premium_v2_payment_event",{"p_event_id":event_id})
    if not isinstance(event,dict):
        raise HTTPException(404,detail={"code":"ASAAS_EVENT_NOT_FOUND"})
    if event.get("eventType") not in ("PAYMENT_CONFIRMED","PAYMENT_RECEIVED"):
        raise HTTPException(409,detail={"code":"ASAAS_EVENT_NOT_SETTLEMENT"})
    payment=await _asaas_verified_object("payments",event.get("paymentId"))
    sid=_asaas_provider_id(payment.get("subscription"))
    if (event.get("subscriptionId") is not None and event.get("subscriptionId")!=sid
        or event.get("checkoutId") is not None and event.get("checkoutId")!=_asaas_provider_id(payment.get("checkoutSession"))):
        raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_LINK_REVIEW"})
    if not sid:
        return await _reconcile_reprice_proration_event(event_id,payment)
    intent=await _billing_rpc("orb_premium_v2_match_payment",{"p_environment":"production",
        "p_checkout_id":_asaas_provider_id(payment.get("checkoutSession")),"p_subscription_id":sid})
    if not isinstance(intent,dict):
        raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_NOT_LINKED"})
    subscription=await _asaas_verified_object("subscriptions",sid)
    # Existing recurring contracts resolve the price for this billing period.
    # Never trust the current provider price alone as proof of a plan change.
    terms=None
    if intent.get("subscriptionId"):
        from premium_reprice_renewal import inspect_renewal_terms
        try:
            terms=await inspect_renewal_terms(_billing_rpc,payment,subscription,intent)
        except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
            raise HTTPException(409,detail={"code":"REPRICE_RENEWAL_REVIEW_REQUIRED"}) from None
    if terms and terms["source"]=="verified_change":
        fields=_verified_receipt_fields(payment,subscription,{**intent,"amountCents":terms["amountCents"]})
        result=await _billing_rpc("orb_reprice_record_event",{"p_event_id":event_id,**fields,"p_terms_id":terms["termsId"]})
    else:
        fields=_verified_receipt_fields(payment,subscription,intent)
        result=await _billing_rpc("orb_premium_v2_reconcile_event",{"p_event_id":event_id,**fields})
    if not isinstance(result,dict) or result.get("entitlementGranted") is not False:
        raise HTTPException(503,detail={"code":"ASAAS_RECONCILIATION_INVALID_RESPONSE"})
    return result

class AsaasReconcileRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    eventId: str=Field(min_length=1,max_length=200,pattern=r"^[A-Za-z0-9_.&-]+$")

@router.post("/premium/asaas/reconcile-payment")
async def asaas_reconcile_payment(body: AsaasReconcileRequest,authorization: str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if not identity["developer"]:
        raise HTTPException(403,detail={"code":"ASAAS_RECONCILIATION_OWNER_ONLY"})
    return await _reconcile_verified_asaas_payment(body.eventId)

_ASAAS_SETTLEMENT_EVENTS={"PAYMENT_CONFIRMED","PAYMENT_RECEIVED"}
_ASAAS_SUBSCRIPTION_STOP_EVENTS={"SUBSCRIPTION_DELETED","SUBSCRIPTION_INACTIVATED"}
_ASAAS_REVERSAL_EVENTS={"PAYMENT_REFUNDED","PAYMENT_PARTIALLY_REFUNDED","PAYMENT_REFUND_IN_PROGRESS",
    "PAYMENT_CHARGEBACK_REQUESTED","PAYMENT_CHARGEBACK_DISPUTE","PAYMENT_DELETED","PAYMENT_REPROVED_BY_RISK_ANALYSIS"}
_ASAAS_REVERSAL_STATES={"REFUNDED","PARTIALLY_REFUNDED","REFUND_REQUESTED","REFUND_IN_PROGRESS",
    "CHARGEBACK_REQUESTED","CHARGEBACK_DISPUTE","AWAITING_CHARGEBACK_REVERSAL","DELETED","REPROVED_BY_RISK_ANALYSIS"}

async def _reconcile_reprice_reversal(event_id,payment,status):
    from decimal import Decimal
    checkout=_asaas_provider_id(payment.get("checkoutSession"))
    customer=_asaas_provider_id(payment.get("customer"))
    payment_id=_asaas_provider_id(payment.get("id"))
    if (not checkout or not customer or not payment_id or payment.get("subscription")
        or payment.get("installment") or payment.get("billingType")!="CREDIT_CARD"
        or status not in _ASAAS_REVERSAL_STATES):
        raise HTTPException(409,detail={"code":"PRORATION_REVERSAL_REVIEW"})
    try:
        amount=Decimal(str(payment["value"]))*100
        if not amount.is_finite() or amount<=0 or amount!=amount.to_integral_value():
            raise ValueError("Invalid amount")
    except (ValueError,KeyError,TypeError,ArithmeticError):
        raise HTTPException(409,detail={"code":"PRORATION_REVERSAL_REVIEW"}) from None
    return await _billing_rpc("orb_reprice_reverse_proration",{"p_event_id":event_id,
        "p_payment":payment_id,"p_checkout":checkout,"p_customer":customer,
        "p_amount":int(amount),"p_status":status})

async def _reconcile_asaas_lifecycle(event_id):
    event=await _billing_rpc("orb_premium_v2_lifecycle_event",{"p_event_id":event_id})
    if not isinstance(event,dict):
        raise HTTPException(404,detail={"code":"ASAAS_EVENT_NOT_FOUND"})
    if event.get("processed") is True:
        return {"duplicate":True}
    kind=event.get("eventType")
    if kind in _ASAAS_SUBSCRIPTION_STOP_EVENTS:
        sid=_asaas_provider_id(event.get("subscriptionId"))
        if not sid:
            raise HTTPException(409,detail={"code":"ASAAS_SUBSCRIPTION_NOT_LINKED"})
        obj=await _asaas_verified_object("subscriptions",sid,allow_missing=kind=="SUBSCRIPTION_DELETED")
        if obj is None or obj.get("deleted") is True:
            status="DELETED"
        elif obj.get("status")=="INACTIVE":
            status="INACTIVE"
        else:
            raise HTTPException(409,detail={"code":"ASAAS_SUBSCRIPTION_STATE_REVIEW"})
        oid=sid
    elif kind in _ASAAS_REVERSAL_EVENTS or kind=="PAYMENT_OVERDUE":
        oid=_asaas_provider_id(event.get("paymentId"))
        if not oid:
            raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_NOT_LINKED"})
        obj=await _asaas_verified_object("payments",oid)
        sid=_asaas_provider_id(obj.get("subscription"))
        status="DELETED" if obj.get("deleted") is True else obj.get("status")
        if not sid and event.get("subscriptionId") is None and kind in _ASAAS_REVERSAL_EVENTS:
            return await _reconcile_reprice_reversal(event_id,obj,status)
        if not sid or event.get("subscriptionId") not in (None,sid):
            raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_LINK_REVIEW"})
        allowed={"OVERDUE","CONFIRMED","RECEIVED"} if kind=="PAYMENT_OVERDUE" else _ASAAS_REVERSAL_STATES
        if not isinstance(status,str) or status not in allowed:
            raise HTTPException(409,detail={"code":"ASAAS_PAYMENT_STATE_REVIEW"})
    else:
        raise HTTPException(409,detail={"code":"ASAAS_UNSUPPORTED_LIFECYCLE"})
    return await _billing_rpc("orb_premium_v2_apply_lifecycle",{"p_event_id":event_id,
        "p_object_id":oid,"p_subscription_id":sid,"p_provider_status":status})

async def _asaas_reconciliation_batch():
    batch=await _billing_rpc("orb_premium_v2_claim_reconciliation",{"p_limit":2})
    if not isinstance(batch,list) or len(batch)>2:
        raise HTTPException(503,detail={"code":"ASAAS_INVALID_RECONCILIATION_BATCH"})
    processed=0
    for event in batch:
        if not isinstance(event,dict) or not isinstance(event.get("eventId"),str):
            continue
        try:
            if event.get("eventType") in _ASAAS_SETTLEMENT_EVENTS:
                result=await _reconcile_verified_asaas_payment(event["eventId"])
            else:
                result=await _reconcile_asaas_lifecycle(event["eventId"])
            if isinstance(result,dict) and not result.get("pending"):
                processed+=1
        except asyncio.CancelledError:
            raise
        except HTTPException as exc:
            # Durable retry lease remains in the database. Never log provider secrets.
            _billing_logger.warning("Asaas reconciliation pending HTTP=%s",exc.status_code)
        except Exception as exc:
            # One malformed/unexpected event cannot starve the remaining claimed
            # events. Its durable lease still governs retries; do not acknowledge it.
            _billing_logger.warning("Asaas reconciliation event deferred type=%s",type(exc).__name__)
    return {"claimed":len(batch),"processed":processed}

_asaas_worker_task=None
async def _asaas_reconciliation_loop():
    # Settlement storage and activation are independently retryable.
    # This loop never creates a charge.
    while True:
        try:
            await _asaas_reconciliation_batch()
            if _asaas_activation_enabled() or _asaas_pilot_owner() or _asaas_shared_pilot_owners():
                await _asaas_activation_batch()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _billing_logger.warning("Asaas reconciliation loop error=%s",type(exc).__name__)
        await asyncio.sleep(20)

@router.on_event("startup")
async def _start_asaas_reconciliation():
    global _asaas_worker_task
    if _asaas_production_credentials() and (_asaas_worker_task is None or _asaas_worker_task.done()):
        _asaas_worker_task=asyncio.create_task(_asaas_reconciliation_loop())
        _billing_logger.info("Asaas receipt/lifecycle reconciliation worker started; automatic activation=%s",_asaas_activation_enabled())

@router.on_event("shutdown")
async def _stop_asaas_reconciliation():
    global _asaas_worker_task
    if _asaas_worker_task is not None:
        _asaas_worker_task.cancel()
        try:
            await _asaas_worker_task
        except asyncio.CancelledError:
            pass
        _asaas_worker_task=None

def _asaas_pilot_owner():
    # No pilot is configured by default. Keep this owner configured after
    # closing pilot checkout so already paid access and cancellation survive.
    raw=os.getenv("ORB_ASAAS_PILOT_OWNER","").strip()
    try:
        actor=str(uuid.UUID(raw))
        return actor if actor==raw and uuid.UUID(actor).int else None
    except (ValueError,TypeError,AttributeError):
        return None

def _asaas_shared_pilot_owners():
    # Retain owner scope independently of the checkout gate. Never reassign a
    # paid pilot to another tier or remove its scope just to close new sales.
    result={}
    individual=_asaas_pilot_owner()
    for tier in ("duo","family"):
        raw=os.getenv("ORB_ASAAS_"+tier.upper()+"_PILOT_OWNER","").strip()
        try:
            actor=str(uuid.UUID(raw))
            if actor==raw and uuid.UUID(actor).int and actor!=individual:
                result[tier]=actor
        except (ValueError,TypeError,AttributeError):
            pass
    if len(set(result.values()))!=len(result):
        return {}
    return result

def _asaas_pilot_plan(actor):
    if actor and actor==_asaas_pilot_owner():
        return "individual"
    return next((tier for tier,owner in _asaas_shared_pilot_owners().items() if actor==owner),None)

def _asaas_pilot_identity(identity):
    return identity.get("developer") is False and _asaas_pilot_plan(identity.get("id")) is not None

def _asaas_pilot_checkout_enabled(identity,plan):
    if not _asaas_pilot_identity(identity) or _asaas_pilot_plan(identity.get("id"))!=plan:
        return False
    key="ORB_ASAAS_PILOT_CHECKOUT" if plan=="individual" else "ORB_ASAAS_"+plan.upper()+"_PILOT_CHECKOUT"
    return os.getenv(key,"")=="APPROVED_"+plan.upper()+"_PILOT"

def _pilot_group_match(group, actor):
    if not isinstance(group,dict) or group.get("tier") not in _asaas_shared_pilot_owners():
        return False
    members=group.get("members")
    if not isinstance(members,list) or any(not isinstance(m,dict) for m in members):
        return False
    owners=[m.get("userId") for m in members if m.get("slot")==1]
    return (owners==[_asaas_shared_pilot_owners()[group["tier"]]] and
        any(m.get("userId")==actor for m in members))

def _pilot_invite_match(invite):
    return (isinstance(invite,dict) and invite.get("tier") in _asaas_shared_pilot_owners()
        and invite.get("inviterId")==_asaas_shared_pilot_owners()[invite["tier"]])

def _pilot_group_management(snapshot,actor):
    if not isinstance(snapshot,dict):
        return False
    return (_pilot_group_match(snapshot.get("group"),actor) or
        any(_pilot_invite_match(i) for i in snapshot.get("invites",[])))

async def _pilot_group_snapshot(actor):
    if not _asaas_shared_pilot_owners():
        return {}
    value=await _billing_rpc("orb_premium_v2_snapshot",{"p_actor":actor})
    if not isinstance(value,dict) or not isinstance(value.get("invites"),list):
        raise HTTPException(503,detail={"code":"PREMIUM_GROUP_STORAGE_UNAVAILABLE"})
    return value

async def _pilot_group_member(identity):
    if identity.get("developer") is not False or not _asaas_shared_pilot_owners():
        return False
    actor=str(uuid.UUID(identity["id"]))
    return _pilot_group_match((await _pilot_group_snapshot(actor)).get("group"),actor)

async def _pilot_group_action(identity,function,fields):
    if identity.get("developer") is not False or not _asaas_shared_pilot_owners():
        return False
    actor=str(uuid.UUID(identity["id"]))
    snapshot=await _pilot_group_snapshot(actor)
    group=snapshot.get("group")
    own_group=_pilot_group_match(group,actor)
    if function=="respond":
        return any(_pilot_invite_match(i) and i.get("id")==fields.get("p_invite")
            for i in snapshot["invites"])
    if not own_group:
        return False
    if function in ("invite","remove","leave"):
        return fields.get("p_subscription")==group.get("id")
    if function=="revoke":
        return group.get("role")=="owner" and any(i.get("id")==fields.get("p_invite")
            for i in group.get("pending",[]) if isinstance(i,dict))
    return False

@router.get("/premium/asaas/pilot-offer")
async def asaas_pilot_offer(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    scoped=_asaas_pilot_identity(identity)
    tier=_asaas_pilot_plan(identity["id"]) if scoped else None
    enabled=scoped and _asaas_pilot_checkout_enabled(identity,tier) and _asaas_production_credentials() is not None
    return {"userId":identity["id"],"pilot":scoped,"checkoutEnabled":enabled,
            "plan":tier,"amountCents":SANDBOX_TIERS[tier]["cents"] if tier else None,
            "currency":"BRL","provider":"asaas" if scoped else None,
            "publicSalesEnabled":_asaas_sales_enabled()}

def _asaas_cutover_active():
    # Explicit owner-approved deployment marker, distinct from the pause switch.
    return os.getenv("ORB_ASAAS_PUBLIC_CUTOVER", "") == "APPROVED_ASAAS_CUTOVER"

def _asaas_sales_enabled():
    if not _asaas_cutover_active() or os.getenv("ORB_ASAAS_PUBLIC_SALES", "") != "APPROVED_PUBLIC_CREDIT_CARD":
        return False
    if not _asaas_production_credentials() or not MP_ACCESS_TOKEN:
        return False
    try:
        _group_service_headers()
    except HTTPException:
        return False
    return True

def _asaas_shared_launch_reached(plan="duo"):
    return released(plan)

def _asaas_public_plan_enabled(plan):
    return _asaas_sales_enabled() and released(plan)

class AsaasProductionCheckoutRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    plan: Literal["individual","duo","family"]

async def _asaas_checkout_preflight(identity, authorization):
    if identity.get("developer"):
        raise HTTPException(409,detail={"code":"USE_SANDBOX_FOR_DEVELOPER"})
    actor=str(uuid.UUID(identity["id"]))
    snapshot=await _billing_rpc("orb_premium_v2_checkout_preflight",{"p_actor":actor})
    if not isinstance(snapshot,dict) or type(snapshot.get("hasMembership")) is not bool or type(snapshot.get("hasCourtesy")) is not bool or not isinstance(snapshot.get("legacyLinks"),list):
        raise HTTPException(503,detail={"code":"ASAAS_PREFLIGHT_UNAVAILABLE"})
    if snapshot["hasMembership"] or snapshot["hasCourtesy"]:
        raise HTTPException(409,detail={"code":"EXISTING_PREMIUM_PLAN"})
    courtesy=await _verified_courtesy_entitlement(authorization)
    if courtesy.get("premium") is True:
        raise HTTPException(409,detail={"code":"EXISTING_PREMIUM_PLAN"})
    await _asaas_assert_no_legacy_contract(identity, snapshot)
    return snapshot

async def _asaas_assert_no_legacy_contract(identity, snapshot):
    actor=str(uuid.UUID(identity["id"]))
    if not MP_ACCESS_TOKEN:
        raise HTTPException(503,detail={"code":"LEGACY_PROVIDER_UNAVAILABLE"})
    # Historical paid contracts also need a paid-through check. Until migration
    # is implemented, conservatively reserve all previously linked accounts for
    # review rather than sell a second subscription.
    if snapshot["legacyLinks"] or any(row["provider"]=="mercadopago" for row in _account_rows(identity)):
        raise HTTPException(409,detail={"code":"LEGACY_CONTRACT_REVIEW_REQUIRED"})
    try:
        closed={i.subscription_id:i for i in await _checkout_switcher.history(actor)}
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            offset=0
            for _ in range(10):
                response=await client.get(MP_API+"/preapproval/search",
                    headers={"Authorization":"Bearer "+MP_ACCESS_TOKEN},
                    params={"payer_email":identity["email"],"limit":20,"offset":offset})
                response.raise_for_status()
                data=response.json()
                rows=data.get("results")
                if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
                    raise ValueError("invalid legacy page")
                # Unknown product label is treated as a conflict; do not rely on
                # email alone to grant entitlement, only to block a risky purchase.
                for row in rows:
                    item=closed.get(row.get("id"))
                    if item is not None and row.get("external_reference")==item.reference:
                        await _checkout_switcher.verify_closed(item)
                        continue
                    if not row.get("reason") or "orb premium" in str(row["reason"]).casefold() or _orb_signed_ref_owner(str(row.get("external_reference") or ""))==actor:
                        raise HTTPException(409,detail={"code":"LEGACY_CONTRACT_REVIEW_REQUIRED"})
                offset+=len(rows)
                paging=data.get("paging")
                total=paging.get("total") if isinstance(paging,dict) else None
                if type(total) is not int or total<0:
                    raise ValueError("missing legacy pagination")
                if offset>=total:
                    return
                if not rows:
                    break
        raise ValueError("incomplete legacy scan")
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        raise HTTPException(503,detail={"code":"LEGACY_PROVIDER_VERIFICATION_UNAVAILABLE"}) from None

def _asaas_checkout_payload(intent_id,tier):
    from datetime import timedelta
    plan=_sandbox_tier(tier)
    # Same canonical monthly catalog as the isolated checkout; amount from the
    # server catalog, not the Android request.
    return {"billingTypes":["CREDIT_CARD"],"chargeTypes":["RECURRENT"],
        "minutesToExpire":60,"externalReference":intent_id,
        "callback":{k:PUBLIC_BASE_URL+"/api/billing/return/asaas-production?result="+v for k,v in
            (("successUrl","success"),("cancelUrl","cancel"),("expiredUrl","expired"))},
         "items":[_asaas_checkout_item("Orb Premium "+plan["name"],str(plan["seats"])+" conta(s) - mensal",plan["cents"])],
        "subscription":{"cycle":"MONTHLY","nextDueDate":datetime.now(timezone(timedelta(hours=-3))).date().isoformat()}}

def _production_checkout_response(actor,intent_id,checkout_id,plan):
    tier=_sandbox_tier(plan)
    return {"userId":actor,"checkoutRef":intent_id,"checkoutUrl":"https://asaas.com/checkoutSession/show?id="+quote(checkout_id,safe=""),
        "status":"pending","provider":"asaas","planTier":plan,"amount":tier["cents"]/100,
        "currency":"BRL","requiresConfirmation":False}

async def _require_pilot_readiness():
    # Asaas hides authToken in subsequent GETs. Unknown token evidence permits
    # only an unpaid checkout reservation, never publication of its payment URL.
    # _checkout_response_after_delivery requires authenticated matching delivery.
    if await _asaas_production_probe()!="APPROVED":
        raise HTTPException(503,detail={"code":"ASAAS_PILOT_ACCOUNT_NOT_APPROVED"})
    hook=await _asaas_production_webhook_configuration()
    if not _pilot_webhook_ready(hook):
        raise HTTPException(503,detail={"code":"ASAAS_PILOT_WEBHOOK_REVIEW_REQUIRED"})

def _pilot_webhook_ready(hook):
    return (isinstance(hook,dict) and hook.get("status")=="found"
        and type(hook.get("matches")) is int and hook["matches"]==1 and hook.get("enabled") is True
        and hook.get("interrupted") is False and "tokenMatches" in hook
        and (hook["tokenMatches"] is True or hook["tokenMatches"] is None)
        and hook.get("missingEvents")==[])

async def _checkout_response_after_delivery(actor,intent_id,checkout_id,plan):
    # Preserve verified webhook delivery for ALL checkouts, including public sales.
    # Brief bounded polling handles ordinary provider delivery latency; retry
    # reuses the reserved checkout instead of creating another one.
    for attempt in range(5):
        delivered=await _billing_rpc("orb_premium_v2_pilot_checkout_delivery",
            {"p_actor":actor,"p_intent":intent_id,"p_checkout_id":checkout_id})
        if delivered is True:
            return _production_checkout_response(actor,intent_id,checkout_id,plan)
        if attempt < 4:
            await asyncio.sleep(0.75)
    raise HTTPException(409,detail={"code":"ASAAS_PILOT_WEBHOOK_PENDING"})

def _checkout_within_reuse_window(intent, now=None):
    # Local age is only a conservative reuse boundary, NOT provider proof
    # of expiry, cancellation or payment.
    from datetime import timedelta
    if not isinstance(intent,dict) or intent.get("state")!="created" or not _asaas_provider_id(intent.get("checkoutId")):
        return False
    try:
        when=datetime.fromisoformat(intent["createdAt"].replace("Z","+00:00"))
        if when.tzinfo is None or when.utcoffset() is None:
            return False
        age=(now if now is not None else datetime.now(timezone.utc))-when
        return timedelta(0)<=age<timedelta(minutes=55)
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return False

async def _create_production_checkout(identity,authorization,plan):
    if not _asaas_public_plan_enabled(plan) and not _asaas_pilot_checkout_enabled(identity,plan):
        raise HTTPException(503,detail={"code":"ASAAS_SALES_DISABLED"})
    creds=_asaas_production_credentials()
    if not creds:
        raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
    actor=str(uuid.UUID(identity["id"]))
    async with _checkout_locks.setdefault(actor,asyncio.Lock()):
        # Configuration checks are not bypassed by public launch approval.
        await _require_pilot_readiness()
        await _asaas_checkout_preflight(identity,authorization)
        reservation=await _billing_rpc("orb_premium_v2_reserve_checkout",
            {"p_actor":actor,"p_tier":plan,"p_environment":"production"})
        try:
            if not isinstance(reservation,dict) or reservation.get("amountCents")!=_sandbox_tier(plan)["cents"]:
                raise ValueError("reservation")
            intent_id=str(uuid.UUID(reservation["id"]))
            created=reservation["created"]
            if type(created) is not bool:
                raise ValueError("created")
        except (ValueError,TypeError,KeyError,AttributeError):
            raise HTTPException(503,detail={"code":"ASAAS_RESERVATION_INVALID"}) from None
        if not created:
            # Never blindly recreate an ambiguous checkout. A verified existing
            # checkout may be reused only while its original time window is open.
            checkout_id=_asaas_provider_id(reservation.get("checkoutId"))
            if checkout_id and not checkout_id.startswith('card_') and _checkout_within_reuse_window(reservation):
                return await _checkout_response_after_delivery(actor,intent_id,checkout_id,plan)
            raise HTTPException(409,detail={"code":"ASAAS_CHECKOUT_REVIEW_REQUIRED"})
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                response=await client.post(ASAAS_PRODUCTION_URL+"/checkouts",
                    json=_asaas_checkout_payload(intent_id,plan),
                    headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
            response.raise_for_status()
            checkout_id=_asaas_provider_id(response.json().get("id"))
            if not checkout_id:
                raise ValueError("missing id")
        except (httpx.HTTPError,ValueError,TypeError,AttributeError):
            # Reservation intentionally survives transport/response ambiguity.
            raise HTTPException(503,detail={"code":"ASAAS_CHECKOUT_REVIEW_REQUIRED"}) from None
        try:
            bound=await _billing_rpc("orb_premium_v2_bind_checkout",{"p_actor":actor,"p_intent":intent_id,
                "p_environment":"production","p_checkout_id":checkout_id})
        except HTTPException:
            # Do not expose the URL or repeat the provider creation after an
            # ambiguous bind. The existing reservation remains authoritative.
            raise HTTPException(503,detail={"code":"ASAAS_CHECKOUT_LINK_FAILED"}) from None
        if not isinstance(bound,dict) or bound.get("id")!=intent_id or bound.get("checkoutId")!=checkout_id or bound.get("state")!="created":
            raise HTTPException(503,detail={"code":"ASAAS_CHECKOUT_LINK_FAILED"})
        return await _checkout_response_after_delivery(actor,intent_id,checkout_id,plan)

@router.get("/premium/asaas/checkout-status")
async def asaas_checkout_status(authorization:str|None=Header(default=None)):
    # Read-only owner-scoped recovery hint. Never expose raw intent, URLs,
    # legacy identifiers or payment data, and never create a new checkout.
    identity=await _verified_identity(authorization)
    actor=str(uuid.UUID(identity["id"]))
    value=await _billing_rpc("orb_premium_v2_checkout_preflight",{"p_actor":actor})
    if (not isinstance(value,dict) or "openIntent" not in value
        or type(value.get("hasMembership")) is not bool or type(value.get("hasCourtesy")) is not bool):
        raise HTTPException(503,detail={"code":"ASAAS_PREFLIGHT_UNAVAILABLE"})
    intent=value["openIntent"]
    if intent is not None and not isinstance(intent,dict):
        raise HTTPException(503,detail={"code":"ASAAS_PREFLIGHT_UNAVAILABLE"})
    recovery="none" if intent is None else ("within_window" if _checkout_within_reuse_window(intent) else "review_required")
    return {"userId":actor,"pendingCheckout":intent is not None,
        "existingPremium":value["hasMembership"] or value["hasCourtesy"],
        "createsCheckout":False,"paymentVerified":False,"recoveryState":recovery}

@router.post("/premium/asaas/checkout")
async def asaas_production_checkout(body: AsaasProductionCheckoutRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if _mp_shared_management.pilot(identity["id"],body.plan):
        raise HTTPException(409,detail={"code":"USE_UNIFIED_CHECKOUT"})
    if _mp_shared_management.enabled() and not _asaas_pilot_checkout_enabled(identity,body.plan):
        ctx=await _mp_shared_management.context(identity["id"])
        try:
            if _mp_selected_provider(ctx,body.plan)!="asaas":
                raise HTTPException(409,detail={"code":"USE_UNIFIED_CHECKOUT"})
        except _MPSharedReview as exc:
            raise _mp_management_error(exc) from None
    if _checkout_chooser.enabled() and not _asaas_pilot_checkout_enabled(identity,body.plan):
        try:
            options,_=await _checkout_chooser.options(identity["id"],body.plan)
            if "asaas" not in options:
                raise HTTPException(409,detail={"code":"USE_EXTERNAL_CHECKOUT"})
        except _MPSharedReview as exc:
            raise _mp_management_error(exc) from None
    return await _create_production_checkout(identity,authorization,body.plan)

def _asaas_activation_enabled():
    # A pause in new checkouts must never block paid receipts or renewals.
    return _asaas_cutover_active() and _shared_entitlements_enabled()

async def _asaas_activation_identity(owner_id):
    try:
        actor=str(uuid.UUID(owner_id))
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0)) as client:
            r=await client.get(SUPABASE_URL+"/auth/v1/admin/users/"+actor,
                headers=_group_service_headers())
        r.raise_for_status()
        user=r.json()
        if not isinstance(user,dict) or user.get("id")!=actor or not user.get("email_confirmed_at"):
            raise ValueError("identity")
        email=_payment_email(user.get("email"))
        if not email or hmac.compare_digest(hashlib.sha256(email.encode("utf-8")).hexdigest(),DEVELOPER_EMAIL_HASH):
            raise ValueError("ineligible identity")
        return {"id":actor,"email":email,"developer":False}
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        raise HTTPException(503,detail={"code":"ASAAS_ACTIVATION_IDENTITY_UNAVAILABLE"}) from None

async def _asaas_activate_claim(receipt):
    if not _asaas_activation_enabled():
        tier=_asaas_pilot_plan(receipt.get("ownerId"))
        if not tier or receipt.get("planId")!=tier or type(receipt.get("amountCents")) is not int or receipt.get("amountCents")!=SANDBOX_TIERS[tier]["cents"]:
            raise HTTPException(503,detail={"code":"ASAAS_ACTIVATION_DISABLED"})
    try:
        actor=str(uuid.UUID(receipt["ownerId"]))
        intent_id=str(uuid.UUID(receipt["intentId"]))
        pid=_asaas_provider_id(receipt["paymentId"])
        sid=_asaas_provider_id(receipt["subscriptionId"])
        if not pid or not sid or type(receipt["amountCents"]) is not int or receipt["amountCents"]<=0:
            raise ValueError("invalid lease")
    except (ValueError,TypeError,KeyError,AttributeError):
        raise HTTPException(503,detail={"code":"ASAAS_ACTIVATION_INVALID_RECEIPT"}) from None
    identity=await _asaas_activation_identity(actor)
    snapshot=await _billing_rpc("orb_premium_v2_checkout_preflight",{"p_actor":actor})
    if (not isinstance(snapshot,dict) or type(snapshot.get("hasCourtesy")) is not bool
        or not isinstance(snapshot.get("legacyLinks"),list)):
        raise HTTPException(503,detail={"code":"ASAAS_PREFLIGHT_UNAVAILABLE"})
    if snapshot["hasCourtesy"]:
        raise HTTPException(409,detail={"code":"EXISTING_PREMIUM_PLAN"})
    await _asaas_assert_no_legacy_contract(identity,snapshot)
    # Re-fetch authoritative provider objects after the legacy scan, just
    # before committing the receipt. Neither the event payload nor a
    # checkout callback is proof of payment.
    payment=await _asaas_verified_object("payments",pid)
    subscription=await _asaas_verified_object("subscriptions",sid)
    if payment.get("id")!=pid or subscription.get("id")!=sid or subscription.get("status")!="ACTIVE":
        raise HTTPException(409,detail={"code":"ASAAS_ACTIVATION_PROVIDER_REVIEW"})
    intent={"id":intent_id,"amountCents":receipt["amountCents"],
        "checkoutId":receipt.get("checkoutId"),"subscriptionId":sid}
    fields=_verified_receipt_fields(payment,subscription,intent)
    def parse_date(value):
        d=datetime.fromisoformat(value.replace("Z","+00:00"))
        if d.tzinfo is None: raise ValueError("timezone required")
        return d
    try:
        if (fields["p_payment_id"]!=pid or fields["p_subscription_id"]!=sid
            or fields["p_amount_cents"]!=receipt["amountCents"]
            or any(parse_date(fields[field])!=parse_date(receipt[key]) for field,key in
                (("p_period_start","periodStart"),("p_period_end","periodEnd"),("p_paid_at","paidAt")))):
            raise ValueError("receipt changed")
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        raise HTTPException(409,detail={"code":"ASAAS_ACTIVATION_RECEIPT_CHANGED"}) from None
    result=await _billing_rpc("orb_premium_v2_activate_receipt",{"p_payment_id":pid,"p_actor":actor})
    if not isinstance(result,dict) or not (result.get("applied") is True or result.get("duplicate") is True):
        raise HTTPException(503,detail={"code":"ASAAS_ACTIVATION_INVALID_RESPONSE"})
    return result

async def _asaas_activation_batch():
    if _asaas_activation_enabled():
        batch=await _billing_rpc("orb_premium_v2_claim_activation",{"p_limit":1})
    else:
        pilot=_asaas_pilot_owner()
        owners=_asaas_shared_pilot_owners()
        if not pilot and not owners:
            return {"claimed":0,"applied":0,"enabled":False}
        batch=[]
        if pilot:
            batch=await _billing_rpc("orb_premium_v2_claim_pilot_activation",{"p_limit":1,"p_actor":pilot})
        if batch==[]:
            for tier,owner in owners.items():
                batch=await _billing_rpc("orb_premium_v2_claim_scoped_activation",{"p_limit":1,"p_actor":owner,"p_tier":tier})
                if batch!=[]:
                    break
    if not isinstance(batch,list) or len(batch)>1:
        raise HTTPException(503,detail={"code":"ASAAS_ACTIVATION_INVALID_BATCH"})
    applied=0
    for receipt in batch:
        try:
            result=await _asaas_activate_claim(receipt)
            if result.get("applied") or result.get("duplicate"):
                applied+=1
        except HTTPException as exc:
            _billing_logger.warning("Asaas paid receipt activation deferred HTTP=%s",exc.status_code)
    return {"claimed":len(batch),"applied":applied,"enabled":True}

@router.get("/premium/payment-options")
async def premium_payment_options():
    return _premium_payment_policy()


@router.get("/subscription")
async def subscription(authorization: str | None = Header(default=None)):
    try:
        async with asyncio.timeout(STATUS_BUDGET_SECONDS):
            identity = await _verified_identity(authorization, allow_local=True)
            return await subscription_for_identity(identity, authorization)
    except TimeoutError as exc:
        raise HTTPException(503, detail={"code": "BILLING_STATUS_TIMEOUT"}) from exc


@router.post("/subscription/checkout")
async def subscription_checkout(body: SubscriptionCheckoutRequest, authorization: str | None = Header(default=None)):
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            identity = await _verified_identity(authorization)
            # Serialize pending-checkout creation within this single-worker service.
            # Values are weak references so idle account locks do not accumulate.
            lock = _checkout_locks.setdefault(identity["id"], asyncio.Lock())
            async with lock:
                return await _checkout_for_identity(body, identity, authorization)
    except TimeoutError as exc:
        raise HTTPException(503, detail={"code": "BILLING_CHECKOUT_TIMEOUT"}) from exc


async def _checkout_for_identity(body: SubscriptionCheckoutRequest, identity: dict[str, Any], authorization: str | None):
    if _asaas_cutover_active() or _asaas_pilot_identity(identity) or await _pilot_group_member(identity):
        raise HTTPException(409,detail={"code":"USE_ASAAS_CHECKOUT"})
    courtesy = await _verified_courtesy_entitlement(authorization)
    if courtesy["premium"] and not identity["developer"]:
        raise HTTPException(status_code=409, detail="Orb Premium is already active for this account")
    # Keep checkout responsive: account recovery via Mercado Pago search can
    # involve multiple provider requests (up to 25s each) and belongs on GET
    # /subscription, not the interactive button that opens the payment page.
    # The authenticated account already has its own checkout rows below.
    if any(r["status"] == "active" and r["provider"] == "mercadopago" for r in _account_rows(identity)):
        raise HTTPException(status_code=409, detail="Cancel the active subscription before subscribing again")
    # Reuse pending checkouts to avoid duplicate subscriptions on retry.
    pending_rows = [r for r in _account_rows(identity) if r["status"] == "pending" and r["provider"] == "mercadopago"]
    pending = next((r for r in pending_rows if r["plan"] == body.plan), None)
    if pending is None and pending_rows:
        raise HTTPException(409, detail={"code": "BILLING_PENDING_OTHER_PLAN"})
    if pending:
        # A previous request may have timed out after the provider was created
        # but before durable linkage completed. Persist it again before exposing a URL.
        if pending["provider"] == "mercadopago":
            await _persist_checkout_for_account(
                authorization, pending["checkout_ref"], pending["provider_subscription_id"], body.plan
            )
        return {"userId": identity["id"], "checkoutRef": pending["checkout_ref"],
                "amount": pending["amount"], "currency": "BRL", "status": "pending",
                "requiresConfirmation": pending["provider"] == "developer", "checkoutUrl": pending["checkout_url"]}
    # All other users keep the environment price and real provider checkout.
    checkout_ref = _orb_signed_checkout_ref(identity["id"])
    result = await create_mercado_pago_checkout(
        CheckoutRequest(customer_ref=identity["id"], email=identity["email"], plan=body.plan,
                        payer_email=body.payer_email),
        checkout_ref=checkout_ref,
    )
    saved = next(row for row in _account_rows(identity) if row["checkout_ref"] == result["checkoutRef"])
    await _persist_checkout_for_account(
        authorization, result["checkoutRef"], saved["provider_subscription_id"], body.plan
    )
    return {**result, "userId": identity["id"], "amount": saved["amount"],
            "currency": "BRL", "requiresConfirmation": False}


@router.post("/subscription/confirm")
async def subscription_confirm(body: SubscriptionConfirmRequest, authorization: str | None = Header(default=None)):
    identity = await _verified_identity(authorization)
    if not identity["developer"]:
        raise HTTPException(status_code=403, detail="Payment confirmation requires the provider webhook")
    with _db() as conn:
        row = conn.execute("SELECT * FROM billing_subscriptions WHERE checkout_ref=? AND customer_ref=?",
                           (body.checkout_ref, identity["id"])).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Checkout not found")
        if row["provider"] != "developer" or row["amount"] != 0.0 or row["status"] not in ("pending", "active"):
            raise HTTPException(status_code=409, detail="Checkout cannot be confirmed")
        conn.execute("UPDATE billing_subscriptions SET status='active', updated_at=? WHERE checkout_ref=? AND status='pending'",
                     (_now(), body.checkout_ref))
        conn.commit()
    return _subscription_state(identity)


async def _asaas_remove_recurrence(provider_id):
    # Only called with a provider ID retrieved from our owner-scoped,
    # service-only contract projection. Never accept an ID from Android.
    if not _asaas_provider_id(provider_id):
        raise HTTPException(409,detail={"code":"ASAAS_CANCELLATION_INVALID_LINK"})
    obj=await _asaas_verified_object("subscriptions",provider_id,allow_missing=True)
    if obj is None or obj.get("deleted") is True:
        return
    creds=_asaas_production_credentials()
    if not creds:
        raise HTTPException(503,detail={"code":"ASAAS_PRODUCTION_NOT_CONFIGURED"})
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            r=await client.delete(ASAAS_PRODUCTION_URL+"/subscriptions/"+provider_id,
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
        if r.status_code!=404:
            r.raise_for_status()
    except httpx.HTTPError:
        # A lost response may follow a successful deletion. Read once, never
        # replay DELETE automatically. Preserve paid access unless definitively gone.
        try:
            obj=await _asaas_verified_object("subscriptions",provider_id,allow_missing=True)
        except HTTPException:
            raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_REVIEW_REQUIRED"}) from None
        if obj is None or obj.get("deleted") is True:
            return
        raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_REVIEW_REQUIRED"}) from None
    # Confirm definitive deletion; INACTIVE is only a temporary suspension.
    obj=await _asaas_verified_object("subscriptions",provider_id,allow_missing=True)
    if obj is not None and obj.get("deleted") is not True:
        raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_NOT_CONFIRMED"})

async def _cancel_asaas_for_identity(identity):
    actor=str(uuid.UUID(identity["id"]))
    async with _checkout_locks.setdefault(actor,asyncio.Lock()):
        ctx=await _billing_rpc("orb_premium_v2_cancel_context",{"p_actor":actor})
        if ctx is None:
            return None
        if not isinstance(ctx,dict) or ctx.get("role") not in ("owner","member"):
            raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_INVALID_CONTEXT"})
        if ctx["role"]!="owner":
            raise HTTPException(403,detail={"code":"PREMIUM_GROUP_OWNER_ONLY"})
        try:
            gid=str(uuid.UUID(ctx["groupId"]))
            sid=_asaas_provider_id(ctx.get("providerId"))
            if not sid: raise ValueError("missing provider id")
        except (ValueError,TypeError,KeyError,AttributeError):
            raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_INVALID_CONTEXT"}) from None
        await _asaas_remove_recurrence(sid)
        result=await _billing_rpc("orb_premium_v2_confirm_cancel",{"p_actor":actor,"p_group":gid,"p_provider_id":sid})
        if not isinstance(result,dict) or result.get("cancelled") is not True or result.get("groupId")!=gid:
            raise HTTPException(503,detail={"code":"ASAAS_CANCELLATION_STORAGE_UNAVAILABLE"})
        state=await _verified_shared_entitlement(identity)
        if state is None:
            state={"userId":actor,"premium":False,"provider":"asaas","premiumSource":"billing",
                "premiumPlan":None,"currency":"BRL","checkoutRef":None,"developer":False,
                "amount":0.0,"premiumExpiresAt":None}
        # Existing Android clients expect "canceled" as the command result;
        # the separate GET /subscription still reports active paid access.
        return {**state,"status":"canceled","billingActive":False,"nextRenewalAt":None,
            "cancelAtPeriodEnd":state.get("premium") is True,
            "automaticRefund":False,"cancellationMode":"stop_renewal_keep_paid_period"}

# Mercado Pago cancellation: verified provider state, not cached checkout status.
async def _mp_cancel_rpc(name, fields):
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0)) as client:
            response = await client.post(SUPABASE_URL + '/rest/v1/rpc/' + name,
                headers=_group_service_headers(), json=fields)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError, TypeError, HTTPException):
        _billing_logger.warning('MP cancellation storage unavailable operation=%s', name)
        raise HTTPException(503, detail={'code': 'MP_CANCELLATION_STORAGE_UNAVAILABLE'}) from None


def _mp_date(value):
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt if dt.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _mp_period_end(anchor, months):
    from calendar import monthrange
    year, month = divmod(anchor.year * 12 + anchor.month - 1 + months, 12)
    return anchor.replace(year=year, month=month + 1,
        day=min(anchor.day, monthrange(year, month + 1)[1]))


def _mp_cancel_error(response, stage):
    import re
    try:
        body = response.json()
    except (ValueError, TypeError):
        body = {}
    values = []
    if isinstance(body, dict):
        causes = body.get('cause')
        if isinstance(causes, dict): causes = [causes]
        if isinstance(causes, list):
            values.extend(item.get('code') for item in causes[:5] if isinstance(item, dict))
        values.extend((body.get('error'), body.get('code')))
    allowed = {'bad_request', 'unauthorized', 'forbidden', 'not_found', 'invalid_status',
               'invalid_transition', 'internal_server_error', 'too_many_requests'}
    code = next((str(v) for v in values if str(v) in allowed or re.fullmatch(r'\d{1,6}', str(v))), 'unknown')
    _billing_logger.warning('MP cancellation stage=%s upstream_http=%s provider_code=%s', stage, response.status_code, code)
    if response.status_code in (401, 403): code = 'MP_CREDENTIALS_REJECTED'
    elif response.status_code == 429: code = 'MP_RATE_LIMITED'
    elif response.status_code == 404: code = 'MP_SUBSCRIPTION_NOT_FOUND'
    elif 400 <= response.status_code < 500: code = 'MP_CANCELLATION_REJECTED'
    else: code = 'MP_CANCELLATION_NOT_CONFIRMED'
    return HTTPException(502, detail={'code': code})


async def _mp_cancel_read(client, row, identity):
    import re
    pid, ref = row['provider_subscription_id'], row['checkout_ref']
    if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', pid):
        raise HTTPException(409, detail={'code': 'MP_INVALID_SUBSCRIPTION_LINK'})
    if row['customer_ref'] != identity['id'] or (ref.startswith('orb2_') and _orb_signed_ref_owner(ref) != identity['id']):
        raise HTTPException(409, detail={'code': 'MP_SUBSCRIPTION_OWNERSHIP_MISMATCH'})
    try:
        r = await client.get(f'{MP_API}/preapproval/{pid}', headers={'Authorization': f'Bearer {MP_ACCESS_TOKEN}'})
    except httpx.HTTPError:
        raise HTTPException(503, detail={'code': 'MP_CANCELLATION_UNAVAILABLE'}) from None
    if r.status_code != 200:
        raise _mp_cancel_error(r, 'verify')
    try:
        sub = r.json()
        terms = sub['auto_recurring']
        amount = float(terms['transaction_amount'])
        if (not isinstance(sub, dict) or sub.get('id') != pid or sub.get('external_reference') != ref
                or sub.get('reason') != 'Orb Premium' or row['plan'] not in ('monthly', 'yearly')
                or terms.get('currency_id') != 'BRL' or terms.get('frequency_type') != 'months'
                or terms.get('frequency') != (1 if row['plan'] == 'monthly' else 12)
                or not math.isfinite(amount) or amount <= 0):
            raise ValueError('identity/terms')
        status = str(sub.get('status') or '').lower()
        if status not in ('authorized', 'pending', 'paused', 'canceled', 'cancelled'):
            raise ValueError('status')
        return sub
    except (ValueError, KeyError, TypeError, AttributeError):
        _billing_logger.warning('MP cancellation refused: provider identity or terms mismatch')
        raise HTTPException(409, detail={'code': 'MP_SUBSCRIPTION_OWNERSHIP_MISMATCH'}) from None


async def _mp_paid_period(client, row, sub):
    """Only a verified accredited charge can support a paid period, never a pending contract."""
    import re
    now = datetime.now(timezone.utc)
    months = 1 if row['plan'] == 'monthly' else 12
    headers = {'Authorization': f'Bearer {MP_ACCESS_TOKEN}'}
    try:
        r = await client.get(MP_API + '/authorized_payments/search', headers=headers,
            params={'preapproval_id': row['provider_subscription_id'], 'limit': 50, 'offset': 0})
        r.raise_for_status()
        body = r.json()
        invoices = body['results']
        if not isinstance(invoices, list): raise ValueError('invoices')
        candidates = []
        for invoice in invoices:
            if not isinstance(invoice, dict) or invoice.get('preapproval_id') != row['provider_subscription_id']:
                continue
            if invoice.get('external_reference') not in (None, '', row['checkout_ref']):
                continue
            if invoice.get('currency_id') != 'BRL': continue
            payment = invoice.get('payment') or {}
            pid = str(payment.get('id') or '')
            anchor = _mp_date(invoice.get('debit_date'))
            if (not re.fullmatch(r'[0-9]{1,30}', pid) or payment.get('status') != 'approved'
                    or anchor is None or anchor > now): continue
            end = _mp_period_end(anchor, months)
            if end <= now: continue
            candidates.append((end, pid, invoice))
        for end, pid, invoice in sorted(candidates, key=lambda x: x[0], reverse=True)[:5]:
            p = await client.get(MP_API + '/v1/payments/' + pid, headers=headers)
            p.raise_for_status()
            payment = p.json()
            approved = _mp_date(payment.get('date_approved'))
            amount = float(payment['transaction_amount'])
            if (str(payment.get('id')) != pid or payment.get('status') != 'approved'
                    or payment.get('status_detail') != 'accredited' or payment.get('currency_id') != 'BRL'
                    or payment.get('external_reference') not in (None, '', row['checkout_ref'])
                    or approved is None or approved > now or not math.isfinite(amount) or amount <= 0
                    or round(amount, 2) != round(float(invoice['transaction_amount']), 2)):
                continue
            return end.astimezone(timezone.utc).isoformat(), pid, False
        paging = body.get('paging') or {}
        incomplete = int(paging.get('total', len(invoices))) > len(invoices) or len(candidates) > 5
        return None, None, incomplete
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        _billing_logger.warning('MP cancellation paid-period verification pending')
        return None, None, True


async def _mp_cancel_receipts(identity):
    data = await _mp_cancel_rpc('orb_mp_cancel_receipts', {'p_actor': identity['id']})
    if not isinstance(data, list):
        raise HTTPException(503, detail={'code': 'MP_CANCELLATION_STORAGE_UNAVAILABLE'})
    rows = [r for r in data if isinstance(r, dict) and r.get('actor') == identity['id']]
    with _db() as conn:
        for r in rows:
            conn.execute("UPDATE billing_subscriptions SET status='canceled', updated_at=? WHERE customer_ref=? AND provider='mercadopago' AND provider_subscription_id=? AND checkout_ref=? AND status!='canceled'",
                (_now(), identity['id'], r.get('provider_id'), r.get('checkout_ref')))
        conn.commit()
    return rows


def _mp_cancel_projection(identity, receipts, *, command=False):
    now = datetime.now(timezone.utc)
    valid = [(end, r) for r in receipts if not r.get('revoked_at') and r.get('payment_id')
             and (end := _mp_date(r.get('paid_until'))) is not None and end > now]
    chosen = max(valid, key=lambda x: x[0]) if valid else None
    state = _subscription_state(identity)
    if state.get('billingActive'):
        return state
    if chosen:
        end, r = chosen
        state.update(premium=True, status='active', premiumSource='billing', provider='mercadopago',
            premiumPlan=r['plan'], checkoutRef=r['checkout_ref'], amount=float(r['amount']),
            planTier='individual', planSeats=1, planRole='owner', contractedAmount=float(r['amount']),
            contractedInterval=r['plan'], premiumExpiresAt=end.astimezone(timezone.utc).isoformat())
    elif not state.get('premium') and receipts:
        state.update(status='canceled', provider='mercadopago', checkoutRef=receipts[0]['checkout_ref'])
    if receipts:
        state.update(billingActive=False, nextRenewalAt=None, cancelAtPeriodEnd=bool(chosen),
            periodVerificationPending=any(r.get('evidence_pending') for r in receipts),
            cancellationMode='stop_renewal_keep_paid_period', automaticRefund=False)
        if command: state['status'] = 'canceled'
    return state


async def _mp_cancel_one(client, identity, row, sub):
    until, payment_id, pending = await _mp_paid_period(client, row, sub)
    status = str(sub.get('status')).lower()
    if status not in ('canceled', 'cancelled'):
        response = None
        try:
            response = await client.put(f"{MP_API}/preapproval/{row['provider_subscription_id']}",
                headers={'Authorization': f'Bearer {MP_ACCESS_TOKEN}'}, json={'status': 'canceled'})
            if response.status_code >= 400:
                _mp_cancel_error(response, 'put')
        except httpx.HTTPError:
            _billing_logger.warning('MP cancellation PUT response lost; verifying provider state')
        confirmed = await _mp_cancel_read(client, row, identity)
        if str(confirmed.get('status')).lower() not in ('canceled', 'cancelled'):
            if response is not None and response.status_code >= 400:
                raise _mp_cancel_error(response, 'not_confirmed')
            raise HTTPException(502, detail={'code': 'MP_CANCELLATION_NOT_CONFIRMED'})
    saved = await _mp_cancel_rpc('orb_mp_cancel_receipt_save', {
        'p_actor': identity['id'], 'p_provider_id': row['provider_subscription_id'],
        'p_checkout_ref': row['checkout_ref'], 'p_plan': row['plan'],
        'p_amount': float(sub['auto_recurring']['transaction_amount']),
        'p_paid_until': until, 'p_payment_id': payment_id, 'p_evidence_pending': pending})
    if saved is not True:
        raise HTTPException(503, detail={'code': 'MP_CANCELLATION_CONFIRMED_STORAGE_PENDING'})
    _update_by_checkout_ref(row['checkout_ref'], status='canceled')
    _billing_logger.info('MP cancellation confirmed paid_period_verified=%s evidence_pending=%s', bool(until), pending)


async def _mp_cancel_account(identity, authorization):
    if not MP_ACCESS_TOKEN:
        raise HTTPException(503, detail={'code': 'MP_NOT_CONFIGURED'})
    rows = [dict(r) for r in _account_rows(identity) if r['provider'] == 'mercadopago']
    # The current recurrence must not be blocked by old pending checkout attempts.
    live = [r for r in rows if r['status'] == 'active'] or [r for r in rows if r['status'] in ('paused', 'past_due')]
    async with httpx.AsyncClient(timeout=httpx.Timeout(7.0, connect=3.0)) as client:
        candidates = []
        if live:
            failures = []
            for row in live:
                try:
                    sub = await _mp_cancel_read(client, row, identity)
                    await _mp_cancel_one(client, identity, row, sub)
                except HTTPException as exc:
                    failures.append(exc)
            if failures:
                raise failures[0]
        else:
            try:
                r = await client.get(SUPABASE_URL + '/rest/v1/orb_billing_checkout_links',
                    headers={'apikey': SUPABASE_KEY, 'Authorization': authorization},
                    params={'select': 'checkout_ref,provider_subscription_id,plan', 'user_id': 'eq.' + identity['id'],
                            'order': 'created_at.desc', 'limit': '20'})
                r.raise_for_status()
                links = r.json()
                if not isinstance(links, list): raise ValueError('links')
            except (httpx.HTTPError, ValueError, TypeError):
                raise HTTPException(503, detail={'code': 'MP_CANCELLATION_LINKS_UNAVAILABLE'}) from None
            seen = {r['provider_subscription_id'] for r in rows}
            for link in links:
                if not isinstance(link, dict) or _orb_signed_ref_owner(str(link.get('checkout_ref') or '')) != identity['id']:
                    continue
                if link.get('provider_subscription_id') in seen: continue
                seen.add(link.get('provider_subscription_id'))
                rows.append({**link, 'customer_ref': identity['id'], 'status': 'unknown'})
            verified = []
            last_error = None
            for row in rows[:20]:
                try:
                    verified.append((row, await _mp_cancel_read(client, row, identity)))
                except HTTPException as exc:
                    last_error = exc
            candidates = [x for x in verified if x[1]['status'] in ('authorized', 'paused')]
            if not candidates:
                canceled = [x for x in verified if x[1]['status'] in ('canceled', 'cancelled')]
                pending = [x for x in verified if x[1]['status'] == 'pending']
                candidates = (pending or canceled)[:1]
            if not candidates:
                if last_error: raise last_error
                receipts = await _mp_cancel_receipts(identity)
                if receipts: return _mp_cancel_projection(identity, receipts, command=True)
                raise HTTPException(404, detail={'code': 'MP_NO_SUBSCRIPTION'})
        for row, sub in candidates:
            await _mp_cancel_one(client, identity, row, sub)
    receipts = await _mp_cancel_receipts(identity)
    result = _mp_cancel_projection(identity, receipts, command=True)
    if result.get('billingActive') or result.get('status') != 'canceled':
        raise HTTPException(502, detail={'code': 'MP_CANCELLATION_NOT_CONFIRMED'})
    return result


async def _mp_cancel_status_receipts(identity):
    try:
        receipts = await _mp_cancel_receipts(identity)
    except HTTPException:
        return []
    pending = next((r for r in receipts if r.get('evidence_pending') and not r.get('revoked_at')), None)
    if pending is None or _subscription_state(identity).get('billingActive'):
        return receipts
    try:
        async with asyncio.timeout(4.0):
            row = {'provider_subscription_id': pending['provider_id'], 'checkout_ref': pending['checkout_ref'],
                   'customer_ref': identity['id'], 'plan': pending['plan']}
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.5)) as client:
                sub = await _mp_cancel_read(client, row, identity)
                if sub.get('status') not in ('canceled', 'cancelled'):
                    return receipts
                until, payment_id, still_pending = await _mp_paid_period(client, row, sub)
            if still_pending:
                return receipts
            saved = await _mp_cancel_rpc('orb_mp_cancel_receipt_save', {
                'p_actor': identity['id'], 'p_provider_id': row['provider_subscription_id'],
                'p_checkout_ref': row['checkout_ref'], 'p_plan': row['plan'],
                'p_amount': float(pending['amount']), 'p_paid_until': until,
                'p_payment_id': payment_id, 'p_evidence_pending': False})
            if saved is True:
                receipts = await _mp_cancel_receipts(identity)
    except (HTTPException, TimeoutError, KeyError, TypeError, ValueError):
        pass
    return receipts


@router.post("/subscription/cancel")
async def subscription_cancel(authorization: str | None = Header(default=None)):
    identity = await _verified_identity(authorization)
    if _mp_shared_management.enabled():
        try:
            async with _checkout_locks.setdefault(identity["id"],asyncio.Lock()):
                group_result=await _mp_shared_management.cancel(identity)
        except _MPSharedReview as exc:
            raise _mp_management_error(exc) from None
        except (httpx.HTTPError,TimeoutError):
            raise HTTPException(503,detail={"code":"MP_CANCELLATION_NOT_CONFIRMED"}) from None
        if group_result is not None:
            return group_result
    if _shared_entitlements_enabled() or _asaas_pilot_identity(identity) or await _pilot_group_member(identity):
        group_result=await _cancel_asaas_for_identity(identity)
        if group_result is not None:
            return group_result
    async with _checkout_locks.setdefault(identity["id"], asyncio.Lock()):
        rows = _account_rows(identity)
        if identity["developer"] and not any(r["provider"] == "mercadopago" and r["status"] in ("active", "pending", "paused", "past_due") for r in rows):
            for row in rows:
                if row["provider"] == "developer" and row["status"] in ("active", "pending", "paused", "past_due"):
                    _update_by_checkout_ref(row["checkout_ref"], status="canceled")
            _save_checkout(checkout_ref=str(uuid.uuid4()), customer_ref=identity["id"], provider="developer",
                           provider_subscription_id=None, checkout_id=None, email=identity["email"],
                           plan="monthly", amount=0.0, status="canceled", checkout_url=None)
            return _subscription_state(identity)
        if any(r["provider"] not in ("mercadopago", "developer") and r["status"] in ("active", "pending", "paused", "past_due") for r in rows):
            raise HTTPException(409, detail={"code": "PROVIDER_CANCELLATION_REQUIRED"})
        try:
            async with asyncio.timeout(40.0):
                return await _mp_cancel_account(identity, authorization)
        except TimeoutError:
            _billing_logger.warning("MP cancellation timed out; retry will verify provider state")
            raise HTTPException(503, detail={"code": "MP_CANCELLATION_NOT_CONFIRMED"}) from None


@router.get("/providers")
async def providers():
    monthly_price = _configured_price("monthly")
    # Annual sales discontinued; keep historical annual records unchanged.
    yearly_price = None

    return {
        "unifiedBilling": _mp_shared_management.enabled(),
        "externalCheckout": _checkout_chooser.enabled(),
        "mercadoPago": {
            "configured": bool(MP_ACCESS_TOKEN),
            "webhookConfigured": bool(MP_WEBHOOK_SECRET),
        },
        "asaas": {
            "configured": bool(ASAAS_API_KEY),
            "sandboxReady": _asaas_sandbox_ready(),
            "productionEnabled": _asaas_sales_enabled(),
            "webhookConfigured": bool(ASAAS_WEBHOOK_TOKEN),
            "pixAutomatic": False,
            "note": (
                "Pix Automático requires a separate Asaas "
                "authorization flow."
            ),
        },
        "plans": {
            "monthlyConfigured": monthly_price is not None,
            "yearlyConfigured": yearly_price is not None,
            "monthlyPrice": monthly_price,
            "yearlyPrice": yearly_price,
            "currency": "BRL",
            "source": "environment",
            "sandboxTiers": [
                {"id": key, "name": tier["name"], "seats": tier["seats"],
                 "price": tier["cents"] / 100, "interval": "MONTHLY"}
                for key, tier in SANDBOX_TIERS.items()
            ],
            "productionTiers": [
                {"id": key, "name": tier["name"], "seats": tier["seats"],
                 "price": tier["cents"] / 100, "interval": "MONTHLY"}
                for key, tier in SANDBOX_TIERS.items()
            ],
            "sharedProductionEnabled": _asaas_sales_enabled() and _asaas_shared_launch_reached(),
        },
        "paymentPolicy": _premium_payment_policy(),
        "runtime": {
            "gitCommit": os.getenv("RENDER_GIT_COMMIT", "").strip() or None,
        },
    }


def _orb_mp_failure(response: httpx.Response) -> HTTPException:
    """Return a safe, structured, client-readable failure without provider PII."""
    import logging
    import re

    http_status = int(response.status_code)
    try:
        data = response.json()
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    # Mercado Pago may return strings, arrays or numeric cause codes.
    # Never write raw provider responses, credentials, card data or email to logs.
    candidates = []
    causes = data.get("cause")
    if isinstance(causes, dict):
        causes = [causes]
    if isinstance(causes, list):
        for cause in causes[:5]:
            if isinstance(cause, dict):
                candidates.extend((cause.get("code"), cause.get("error")))
    # Prefer specific cause codes over a generic top-level 'bad_request'.
    candidates.extend((data.get("code"), data.get("error")))
    provider_code = next(
        (str(value) for value in candidates
         if value is not None and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(value))),
        "unknown",
    )
    if http_status in (401, 403):
        code = "MP_CREDENTIALS_REJECTED"
    elif http_status == 429:
        code = "MP_RATE_LIMITED"
    elif 400 <= http_status < 500:
        code = "MP_REQUEST_REJECTED"
    else:
        code = "MP_UNAVAILABLE"
    if provider_code == "guest_site_mismatch":
        code = "MP_PAYER_SITE_MISMATCH"
    def _safe_error_text(value: Any) -> str:
        """Keep provider field names readable; redact private data and identifiers."""
        if not isinstance(value, str):
            return ""
        text = value[:600]
        text = re.sub(r"https?://[^\s,;]+", "[url]", text, flags=re.I)
        text = re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "[email]", text)
        text = re.sub(r"(?i)\b(?:bearer\s+|APP_USR[-_]|TEST[-_])\S+", "[credential]", text)
        text = re.sub(r"(?i)\b(?:authorization|access[_-]?token|client[_-]?secret|password|api[_-]?key)\s*[:=]\s*\S+", "[secret]", text)
        text = re.sub(r"\b\d(?:[ -]?\d){11,18}\b", "[number]", text)
        text = re.sub(r"\b\d{4,}\b", "[number]", text)
        text = re.sub(r"\b[A-Za-z0-9_+\-/=]{24,}\b", "[identifier]", text)
        text = re.sub(r"[\r\n\t]+", " ", text)
        text = re.sub(r"[^\w .,:;()\[\]/?=+\-]", " ", text)
        return " ".join(text.split())[:220]

    # A 400 response can carry the useful reason only in 'message' or
    # in cause[].description, with no machine-readable provider code.
    cause_details = data.get("cause")
    if isinstance(cause_details, dict):
        cause_details = [cause_details]
    if not isinstance(cause_details, list):
        cause_details = []
    cause_details = [item for item in cause_details[:5] if isinstance(item, dict)]
    top_reason = (
        _safe_error_text(data.get("message"))
        or _safe_error_text(data.get("description"))
        or _safe_error_text(data.get("error_description"))
        or _safe_error_text(data.get("error"))
        or "none"
    )
    cause_reason = next(
        (
            text
            for item in cause_details
            for text in (
                _safe_error_text(item.get("description")),
                _safe_error_text(item.get("message")),
                _safe_error_text(item.get("error")),
            )
            if text
        ),
        _safe_error_text(data.get("cause")) or "none",
    )
    logging.getLogger("orb.billing").warning(
        "Mercado Pago preapproval failed: http_status=%d code=%s "
        "provider_code=%s provider_message=%s provider_cause=%s",
        http_status, code, provider_code, top_reason, cause_reason,
    )
    return HTTPException(status_code=502 if code != "MP_RATE_LIMITED" else 503, detail={
        "code": code,
        "providerStatus": http_status,
        "providerCode": provider_code,
    })


@router.post("/checkout/mercadopago")
async def create_mercado_pago_checkout(body: CheckoutRequest, checkout_ref: str | None = None):
    # Both the old public endpoint and the authenticated compatibility route
    # must stop selling Mercado Pago contracts when the Asaas cutover is active.
    # Existing renewals, webhooks and cancellation are unaffected.
    if _asaas_cutover_active():
        raise HTTPException(409,detail={"code":"USE_ASAAS_CHECKOUT"})
    if body.plan != "monthly":
        raise HTTPException(409, detail={"code": "BILLING_PLAN_RETIRED"})
    if not MP_ACCESS_TOKEN:
        raise HTTPException(status_code=503, detail="Mercado Pago is not configured")

    amount = _price(body.plan)
    checkout_ref = checkout_ref or str(uuid.uuid4())
    recurring = {
        "frequency": 1 if body.plan == "monthly" else 12,
        "frequency_type": "months",
        "transaction_amount": amount,
        "currency_id": "BRL",
    }
    payload = {
        "reason": "Orb Premium",
        "external_reference": checkout_ref,
        "payer_email": body.payer_email or str(body.email),
        "auto_recurring": recurring,
        "back_url": f"{PUBLIC_BASE_URL}/api/billing/return/mercadopago",
        "status": "pending",
    }

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{MP_API}/preapproval",
                headers={
                    "Authorization": f"Bearer {MP_ACCESS_TOKEN}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except (httpx.RequestError, TimeoutError) as exc:
        import logging
        logging.getLogger("orb.billing").warning(
            "Mercado Pago preapproval transport failure: exception_type=%s",
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail={"code": "MP_UNAVAILABLE"}) from exc

    if response.status_code >= 400:
        raise _orb_mp_failure(response)

    try:
        data = response.json()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=502, detail={"code": "MP_INVALID_RESPONSE"}) from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail={"code": "MP_INVALID_RESPONSE"})
    provider_id = str(data.get("id") or "")
    checkout_url = data.get("init_point")
    if (not provider_id or not isinstance(checkout_url, str)
            or not checkout_url.startswith("https://")):
        import logging
        logging.getLogger("orb.billing").warning(
            "Mercado Pago preapproval incomplete response: has_id=%s has_checkout_url=%s",
            bool(provider_id), isinstance(checkout_url, str) and checkout_url.startswith("https://"),
        )
        raise HTTPException(status_code=502, detail={"code": "MP_CHECKOUT_LINK_MISSING"})

    _save_checkout(
        checkout_ref=checkout_ref,
        customer_ref=body.customer_ref,
        provider="mercadopago",
        provider_subscription_id=provider_id,
        checkout_id=None,
        email=str(body.email),
        plan=body.plan,
        amount=amount,
        status=_normalize_mp_status(data.get("status")),
        checkout_url=checkout_url,
    )
    return {
        "checkoutRef": checkout_ref,
        "provider": "mercadopago",
        "checkoutUrl": checkout_url,
        "status": _normalize_mp_status(data.get("status")),
    }


@router.post("/checkout/asaas")
async def create_asaas_checkout(body: CheckoutRequest):
    raise HTTPException(403, detail={"code": "ASAAS_PRODUCTION_NOT_ENABLED"})


@router.get("/status")
async def checkout_status(checkout_ref: str = Query(..., min_length=32, max_length=64)):
    with _db() as conn:
        row = conn.execute(
            """
            SELECT checkout_ref, provider, plan, amount, currency, status, updated_at
            FROM billing_subscriptions
            WHERE checkout_ref=?
            """,
            (checkout_ref,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Checkout not found")
    data = dict(row)
    return {
        "checkoutRef": data["checkout_ref"],
        "provider": data["provider"],
        "plan": data["plan"],
        "amount": data["amount"],
        "currency": data["currency"],
        "status": data["status"],
        "premium": _premium(data["status"]),
        "updatedAt": data["updated_at"],
    }


# Staged MP shared reconciliation; public checkout remains disabled.
from mp_shared_runtime import Runtime as _MPSharedRuntime
from mp_shared_checkout import CheckoutReview as _MPSharedReview
_mp_shared_runtime = _MPSharedRuntime(
    rpc=_billing_rpc, owner_of=_orb_signed_ref_owner,
    activation_identity=_asaas_activation_identity, account_rows=_account_rows,
    token=MP_ACCESS_TOKEN, webhook_secret=MP_WEBHOOK_SECRET)

from mp_shared_management import Management as _MPSharedManagement, selected_provider as _mp_selected_provider
_mp_shared_management = _MPSharedManagement(
    runtime=_mp_shared_runtime,rpc=_billing_rpc,sign_reference=_orb_signed_checkout_ref,
    owner_of=_orb_signed_ref_owner,asaas_checkout=_create_production_checkout,
    asaas_ready=_asaas_sales_enabled,shared_released=_asaas_shared_launch_reached,
    paid_projection=_verified_shared_entitlement,
    back_url=PUBLIC_BASE_URL+"/api/billing/return/mercadopago")

def _mp_management_error(exc):
    code=str(exc)
    # Only constant internal codes are returned, not upstream bodies.
    if not code.isascii() or len(code)>80 or not all(c.isupper() or c.isdigit() or c=="_" for c in code):
        code="MP_MANAGEMENT_REVIEW_REQUIRED"
    status=403 if code in ("OWNER_ONLY","GROUP_OWNER_ONLY") else (503 if code.endswith("_DISABLED") or code.endswith("_UNAVAILABLE") else 409)
    return HTTPException(status,detail={"code":code})

class ProviderRoutingRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    revision:int=Field(ge=1,strict=True)
    individual:Literal["asaas","mercadopago"]
    duo:Literal["asaas","mercadopago"]
    family:Literal["asaas","mercadopago"]

class UnifiedCheckoutRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    plan:Literal["individual","duo","family"]

@router.get("/premium/providers/catalog")
async def premium_unified_catalog():
    try:
        return await _mp_shared_management.catalog()
    except _MPSharedReview as exc:
        raise _mp_management_error(exc) from None

@router.get("/premium/providers/routing")
async def premium_provider_routing(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:
        return await _mp_shared_management.get_routing(identity)
    except _MPSharedReview as exc:
        raise _mp_management_error(exc) from None

@router.put("/premium/providers/routing")
async def premium_set_provider_routing(body:ProviderRoutingRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:
        return await _mp_shared_management.set_routing(identity,body.revision,body.individual,body.duo,body.family)
    except _MPSharedReview as exc:
        raise _mp_management_error(exc) from None

async def _mp_pilot_close_previous_checkout(actor):
    # Fixed pilot account + exact prior checkout; never use a browser ID.
    if not _mp_shared_management.pilot(actor,"individual"):
        return
    intent=os.getenv("ORB_MP_PILOT_PRIOR_ASAAS_INTENT","")
    if not intent:
        raise HTTPException(503,detail={"code":"PILOT_REVIEW_REQUIRED"})
    await _choice_close_asaas(actor,intent)

async def _choice_close_asaas(actor,intent):
    fields={"p_actor":actor,"p_intent":str(uuid.UUID(intent))}
    value=await _billing_rpc("orb_mp_v2_close_unpaid_asaas",fields)
    if isinstance(value,dict) and value.get("closed") is True:
        return
    cid=_asaas_provider_id(value.get("checkoutId")) if isinstance(value,dict) else None
    creds=_asaas_production_credentials()
    if not cid or not creds:
        raise HTTPException(409,detail={"code":"PILOT_ASAAS_CHECKOUT_REVIEW"})
    # The provider refuses cancellation of an already paid checkout.
    # Never mark local state closed on transport success alone.
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0),follow_redirects=False) as client:
            r=await client.post(ASAAS_PRODUCTION_URL+"/checkouts/"+cid+"/cancel",
                headers={"access_token":creds[0],"User-Agent":"OrbMusic/2.0","Accept":"application/json"})
        if r.status_code not in (200,204):
            _billing_logger.warning("Pilot prior checkout cancellation review HTTP=%s",r.status_code)
    except httpx.HTTPError:
        _billing_logger.warning("Pilot prior checkout cancellation response unavailable")
    for _ in range(5):
        value=await _billing_rpc("orb_mp_v2_close_unpaid_asaas",fields)
        if isinstance(value,dict) and value.get("closed") is True:
            return
        await asyncio.sleep(.5)
    raise HTTPException(409,detail={"code":"PILOT_ASAAS_CANCEL_PENDING"})

@router.post("/premium/checkout")
async def premium_unified_checkout(body:UnifiedCheckoutRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            if _mp_shared_management.pilot(identity["id"],body.plan):
                await _mp_pilot_close_previous_checkout(identity["id"])
            if _checkout_chooser.enabled():
                options,_=await _checkout_chooser.options(identity["id"],body.plan)
                current=_mp_selected_provider(await _mp_shared_management.context(identity["id"]),body.plan)
                if current not in options:
                    raise HTTPException(409,detail={"code":"USE_EXTERNAL_CHECKOUT"})
            return await _mp_shared_management.checkout(identity,authorization,body.plan)
    except _MPSharedReview as exc:
        raise _mp_management_error(exc) from None
    except (httpx.HTTPError,TimeoutError):
        raise HTTPException(503,detail={"code":"MP_CHECKOUT_REVIEW_REQUIRED"}) from None

from checkout_choice import Chooser as _CheckoutChooser
from checkout_switch import Switcher as _CheckoutSwitcher
from fastapi.responses import HTMLResponse as _ChoiceHTMLResponse, JSONResponse as _ChoiceJSONResponse
from pathlib import Path as _ChoicePath
import base64 as _choice_base64
_choice_origin="https://orb-4mrh.onrender.com"
_checkout_switcher=_CheckoutSwitcher(_mp_shared_management,_billing_rpc,_choice_close_asaas)
_checkout_chooser=_CheckoutChooser(management=_mp_shared_management,rpc=_billing_rpc,
    verify=_verified_identity,origin=_choice_origin,switcher=_checkout_switcher)

class ChoicePolicyRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    revision:int=Field(ge=1,strict=True)
    individual:list[Literal["asaas","mercadopago"]]=Field(max_length=2)
    duo:list[Literal["asaas","mercadopago"]]=Field(max_length=2)
    family:list[Literal["asaas","mercadopago"]]=Field(max_length=2)

class ChoiceTokenRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    token:str=Field(min_length=43,max_length=43,pattern=r"^[A-Za-z0-9_-]{43}$")

class ChoiceSubmitRequest(ChoiceTokenRequest):
    provider:Literal["asaas","mercadopago"]

def _choice_json(value):
    return _ChoiceJSONResponse(value,headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff"})

def _choice_browser_origin(request):
    if request.headers.get("origin")!=_choice_origin or request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,detail={"code":"INVALID_SESSION"})

@router.get("/premium/choice/catalog")
async def premium_choice_catalog(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:return _choice_json(await _checkout_chooser.catalog(identity))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None

@router.get("/premium/choice/policy")
async def premium_choice_policy(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:return _choice_json(await _checkout_chooser.owner_settings(identity))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None

@router.put("/premium/choice/policy")
async def premium_choice_set_policy(body:ChoicePolicyRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:return _choice_json(await _checkout_chooser.save(identity,body.model_dump()))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None

@router.post("/premium/choice/session")
async def premium_choice_session(body:UnifiedCheckoutRequest,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            return _choice_json(await _checkout_chooser.create(identity,authorization,body.plan))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None
    except (httpx.HTTPError,TimeoutError):raise HTTPException(503,detail={"code":"CHOOSER_UNAVAILABLE"}) from None

@router.get("/premium/choose",response_class=_ChoiceHTMLResponse)
async def premium_choice_page(request:Request):
    if not _checkout_chooser.enabled():raise HTTPException(503,detail={"code":"CHOOSER_DISABLED"})
    page=_ChoicePath(__file__).with_name("checkout_choice.html").read_text(encoding="utf-8")
    script=page.split("<script>",1)[1].split("</script>",1)[0]
    digest=_choice_base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    return _ChoiceHTMLResponse(page,headers={"X-Orb-Direct-Card":"available" if _direct_card_ready(request) else "unavailable","Cache-Control":"no-store","Referrer-Policy":"no-referrer",
        "X-Content-Type-Options":"nosniff","X-Frame-Options":"DENY",
        "Content-Security-Policy":"default-src 'none'; script-src 'sha256-"+digest+"'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"})

def _native_checkout_auth(request, token):
    try:
        session=_checkout_chooser.get(token)
    except (_MPSharedReview,ValueError,TypeError):
        raise HTTPException(403,detail={"code":"INVALID_SESSION"}) from None
    auth=request.headers.get("authorization","")
    if "origin" in request.headers or not auth or not hmac.compare_digest(auth.encode(),session.authorization.encode()):
        raise HTTPException(403,detail={"code":"INVALID_SESSION"})

@router.post("/premium/native/details", include_in_schema=False)
@router.post("/premium/choose/details")
async def premium_choice_details(body:ChoiceTokenRequest,request:Request):
    if request.url.path.endswith("/premium/native/details"):
        _native_checkout_auth(request,body.token)
    else:
        _choice_browser_origin(request)
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            info=await _checkout_chooser.describe(body.token)
            info["directCard"]=not info["locked"] and "asaas" in info["providers"] and _direct_card_ready(request)
            return _choice_json(info)
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None
    except (httpx.HTTPError,TimeoutError):raise HTTPException(503,detail={"code":"CHOOSER_UNAVAILABLE"}) from None

@router.post("/premium/choose/submit")
async def premium_choice_submit(body:ChoiceSubmitRequest,request:Request):
    _choice_browser_origin(request)
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            return _choice_json(await _checkout_chooser.choose(body.token,body.provider))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None
    except (httpx.HTTPError,TimeoutError):raise HTTPException(503,detail={"code":"CHECKOUT_REVIEW_REQUIRED"}) from None

@router.post("/premium/choose/switch")
async def premium_choice_switch(body:ChoiceTokenRequest,request:Request):
    _choice_browser_origin(request)
    try:
        async with asyncio.timeout(CHECKOUT_BUDGET_SECONDS):
            return _choice_json(await _checkout_chooser.switch(body.token))
    except _MPSharedReview as exc:raise _mp_management_error(exc) from None
    except (httpx.HTTPError,TimeoutError):raise HTTPException(503,detail={"code":"SWITCH_REVIEW_REQUIRED"}) from None

@router.on_event("startup")
async def _close_authorized_pilot_checkout():
    # Explicitly authorized one-time closure of an exact old test intent,
    # never any later checkout. Repeat startup is idempotent.
    actor=os.getenv("ORB_MP_CLOSE_TEST_ACTOR","")
    intent=os.getenv("ORB_MP_CLOSE_TEST_INTENT","")
    if not actor or not intent or not _checkout_chooser.enabled():return
    try:
        async with asyncio.timeout(30):
            raw=await _billing_rpc("orb_mp_v2_switch_context",{"p_actor":str(uuid.UUID(actor)),"p_intent":str(uuid.UUID(intent))})
            if raw.get("verifiedClosed") is not True:await _checkout_switcher.close_mp(actor,intent)
        _billing_logger.info("Authorized test checkout closure verified")
    except Exception as exc:
        _billing_logger.warning("Authorized test checkout closure deferred type=%s",type(exc).__name__)

@router.on_event("startup")
async def _start_mp_shared_reconciliation():
    await _mp_shared_runtime.start()

@router.on_event("shutdown")
async def _stop_mp_shared_reconciliation():
    await _mp_shared_runtime.stop()

def _verify_mp_webhook(request: Request, data_id: str) -> None:
    if not MP_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Mercado Pago webhook secret is not configured")

    signature = request.headers.get("x-signature", "")
    request_id = request.headers.get("x-request-id", "")
    parts = {}
    for part in signature.split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            parts[key.strip()] = value.strip()

    ts = parts.get("ts")
    received = parts.get("v1")
    if not ts or not received or not request_id:
        raise HTTPException(status_code=401, detail="Invalid Mercado Pago webhook signature")

    candidates = [data_id, data_id.lower()]
    valid = False
    for candidate in candidates:
        manifest = f"id:{candidate};request-id:{request_id};ts:{ts};"
        expected = hmac.new(
            MP_WEBHOOK_SECRET.encode(),
            manifest.encode(),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected, received):
            valid = True
            break
    if not valid:
        raise HTTPException(status_code=401, detail="Invalid Mercado Pago webhook signature")


@router.post("/webhooks/mercadopago")
async def mercado_pago_webhook(request: Request):
    body = await request.json()
    data_id = str(
        request.query_params.get("data.id")
        or request.query_params.get("data_id")
        or ((body.get("data") or {}).get("id"))
        or ""
    )
    if not data_id:
        raise HTTPException(status_code=400, detail="Missing Mercado Pago data id")

    _verify_mp_webhook(request, data_id)

    # Persist before legacy dedup, otherwise an already seen resource could
    # lose a subsequent payment or refund update. Disabled by default.
    try:
        await _mp_shared_runtime.accept(request,body)
    except _MPSharedReview:
        raise HTTPException(401,detail={"code":"MP_SHARED_INVALID_EVENT"}) from None
    except (httpx.HTTPError,ValueError,TypeError):
        raise HTTPException(503,detail={"code":"MP_SHARED_QUEUE_UNAVAILABLE"}) from None

    event_id = str(body.get("id") or f"{body.get('type')}:{data_id}:{body.get('action')}")
    with _db() as conn:
        processed = conn.execute(
            "SELECT 1 FROM billing_events WHERE provider=? AND event_id=?",
            ("mercadopago", event_id),
        ).fetchone()
    if processed:
        return {"ok": True, "duplicate": True}

    event_type = str(body.get("type") or "")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            if event_type == "subscription_preapproval":
                response = await client.get(
                    f"{MP_API}/preapproval/{data_id}",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                )
                if response.status_code != 200:
                    raise HTTPException(503, detail={"code": "MP_WEBHOOK_VERIFY_UNAVAILABLE"})
                if response.status_code == 200:
                    sub = response.json()
                    checkout_ref = str(sub.get("external_reference") or "")
                    if checkout_ref:
                        _update_by_checkout_ref(
                            checkout_ref,
                            status=_normalize_mp_status(sub.get("status")),
                            provider_subscription_id=str(sub.get("id") or data_id),
                        )
            elif event_type == "payment":
                response = await client.get(
                    f"{MP_API}/v1/payments/{data_id}",
                    headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"},
                )
                if response.status_code != 200:
                    raise HTTPException(503, detail={"code": "MP_WEBHOOK_VERIFY_UNAVAILABLE"})
                if response.status_code == 200:
                    payment = response.json()
                    checkout_ref = str(payment.get("external_reference") or "")
                    payment_status = str(payment.get("status") or "").lower()
                    mapped = {
                        "approved": "active",
                        "in_process": "pending",
                        "pending": "pending",
                        "rejected": "past_due",
                        "cancelled": "canceled",
                        "canceled": "canceled",
                        "refunded": "inactive",
                        "charged_back": "inactive",
                    }.get(payment_status)
                    if payment_status in ("refunded", "charged_back") and str(payment.get("id") or "") == data_id:
                        await _mp_cancel_rpc("orb_mp_cancel_receipt_revoke", {"p_payment_id": data_id})
                    if checkout_ref and mapped:
                        _update_by_checkout_ref(checkout_ref, status=mapped)

    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(503, detail={"code": "MP_WEBHOOK_VERIFY_UNAVAILABLE"}) from exc

    _event_once("mercadopago", event_id)
    if event_type in ("subscription_preapproval", "payment"):
        # Reconcile the owner metrics after any verified payment/subscription
        # change, including resubscription after a cancellation.
        global _owner_count_reconcile_dirty
        _owner_count_reconcile_dirty = True
    return {"ok": True}


# Sandbox is deliberately isolated: no writes to billing_subscriptions,
# no Supabase entitlement RPCs, no production checkout or payment records.
ASAAS_SANDBOX_URL = "https://api-sandbox.asaas.com/v3"
_sandbox_lock = asyncio.Lock()

def _asaas_sandbox_ready() -> bool:
    return ASAAS_API == ASAAS_SANDBOX_URL and bool(ASAAS_API_KEY and ASAAS_WEBHOOK_TOKEN)

async def _asaas_account_probe():
    logger = logging.getLogger("uvicorn.error")
    if not _asaas_sandbox_ready():
        raise HTTPException(503, detail={"code": "ASAAS_SANDBOX_NOT_CONFIGURED"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
            response = await client.get(ASAAS_SANDBOX_URL + "/myAccount/status/",
                headers={"access_token": ASAAS_API_KEY, "User-Agent": "OrbMusic/1.9.0", "Accept": "application/json"})
    except httpx.HTTPError as exc:
        logger.warning("Asaas sandbox diagnostic transport=%s", type(exc).__name__)
        raise HTTPException(503, detail={"code":"ASAAS_SANDBOX_NETWORK"}) from exc
    logger.info("Asaas sandbox diagnostic upstream HTTP=%s", response.status_code)
    if response.status_code != 200:
        raise HTTPException(502, detail={"code":"ASAAS_SANDBOX_API_REJECTED", "providerStatus":response.status_code})
    try:
        general = response.json().get("general", "UNKNOWN")
    except (ValueError, AttributeError):
        general = "UNKNOWN"
    if general not in ("APPROVED","PENDING","AWAITING_APPROVAL","REJECTED"):
        general = "UNKNOWN"
    logger.info("Asaas sandbox diagnostic accountStatus=%s", general)
    return general

@router.on_event("startup")
async def _asaas_startup_probe():
    if _asaas_sandbox_ready():
        try:
            await _asaas_account_probe()
        except HTTPException:
            pass

@router.get("/sandbox/asaas/diagnostic")
async def asaas_sandbox_diagnostic(authorization: str | None = Header(default=None)):
    identity = await _sandbox_owner(authorization)
    return {"sandbox":True, "userId":identity["id"], "accountStatus":await _asaas_account_probe()}

@contextmanager
def _sandbox_db():
    path = Path(DB_PATH + ".asaas-sandbox.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS sandbox_checkout (
        ref TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan TEXT NOT NULL,
        amount REAL NOT NULL, checkout_id TEXT UNIQUE, subscription_id TEXT,
        status TEXT NOT NULL, created_at REAL NOT NULL)""")
    conn.execute("CREATE TABLE IF NOT EXISTS sandbox_events (id TEXT PRIMARY KEY)")
    try:
        with conn:
            yield conn
    finally:
        conn.close()

async def _sandbox_owner(authorization):
    identity = await _verified_identity(authorization, allow_local=True)
    if not identity["developer"]:
        raise HTTPException(403, detail={"code": "ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503, detail={"code": "ASAAS_SANDBOX_NOT_CONFIGURED"})
    return identity

def _sandbox_response(row, user_id):
    link = None
    if row["checkout_id"] and row["status"] == "pending":
        link = "https://sandbox.asaas.com/checkoutSession/show?id=" + quote(row["checkout_id"], safe="")
    return {"sandbox": True, "userId": user_id, "checkoutRef": row["ref"],
            "status": row["status"], "plan": row["plan"], "amount": row["amount"],
            "checkoutUrl": link,
            "seats": SANDBOX_TIERS.get("individual" if row["plan"] == "monthly" else row["plan"], {}).get("seats", 1)}

@router.post("/sandbox/asaas/checkout")
async def asaas_sandbox_checkout(body: SandboxCheckoutRequest, authorization: str | None = Header(default=None)):
    logger = logging.getLogger("uvicorn.error")
    logger.info("Asaas sandbox checkout requested plan=%s", body.plan)
    identity = await _sandbox_owner(authorization)
    logger.info("Asaas sandbox checkout owner verified")
    uid = identity["id"]
    plan = "individual" if body.plan == "monthly" else body.plan
    tier = _sandbox_tier(plan)
    amount = tier["cents"] / 100
    import time
    from datetime import timedelta
    async with _sandbox_lock:
        with _sandbox_db() as conn:
            conn.execute("UPDATE sandbox_checkout SET status='expired' WHERE user_id=? AND status IN ('pending','creating') AND created_at < ?", (uid,time.time()-3600))
            pending = conn.execute("SELECT * FROM sandbox_checkout WHERE user_id=? AND status IN ('pending','creating') AND (plan=? OR (?='individual' AND plan='monthly')) ORDER BY created_at DESC LIMIT 1", (uid,plan,plan)).fetchone()
            if pending:
                if pending["status"] == "creating":
                    logger.info("Asaas sandbox checkout pending reservation")
                    raise HTTPException(409, detail={"code": "ASAAS_SANDBOX_PENDING"})
                if round(float(pending["amount"]) * 100) != tier["cents"]:
                    raise HTTPException(409, detail={"code": "ASAAS_SANDBOX_OLD_PRICE_PENDING"})
                return _sandbox_response(pending, uid)
            ref = str(uuid.uuid4())
            conn.execute("INSERT INTO sandbox_checkout(ref,user_id,plan,amount,status,created_at) VALUES(?,?,?,?,?,?)", (ref,uid,plan,amount,"creating",time.time()))
        payload = {
            "billingTypes": ["CREDIT_CARD"], "chargeTypes": ["RECURRENT"],
            "minutesToExpire": 60, "externalReference": ref,
            "callback": {k: PUBLIC_BASE_URL + "/api/billing/return/asaas-sandbox?result=" + v for k,v in
                         (("successUrl","success"),("cancelUrl","cancel"),("expiredUrl","expired"))},
             "items": [_asaas_checkout_item("Orb "+tier["name"]+" - Sandbox","Teste sem Premium real",tier["cents"])],
            "subscription": {"cycle": "MONTHLY",
                             "nextDueDate": datetime.now(timezone(timedelta(hours=-3))).date().isoformat()},
        }
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                response = await client.post(ASAAS_SANDBOX_URL + "/checkouts", json=payload,
                    headers={"access_token": ASAAS_API_KEY, "User-Agent": "OrbMusic/1.9.0", "Accept": "application/json"})
        except httpx.HTTPError as exc:
            logger.warning("Asaas sandbox checkout transport=%s", type(exc).__name__)
            # Ambiguous transport failure: retain the reservation, do not duplicate.
            raise HTTPException(503, detail={"code": "ASAAS_SANDBOX_NETWORK"}) from exc
        logger.info("Asaas sandbox checkout upstream HTTP=%s", response.status_code)
        if response.status_code >= 400:
            summary=_sandbox_checkout_error_summary(response)
            logger.warning("Asaas sandbox checkout rejected HTTP=%s codes=%s fields=%s",summary["providerStatus"],summary["providerCodes"],summary["fields"])
            if response.status_code in (400,401,403,422):
                with _sandbox_db() as conn:
                    conn.execute("UPDATE sandbox_checkout SET status='failed' WHERE ref=? AND status='creating'", (ref,))
            raise HTTPException(502, detail={"code": "ASAAS_SANDBOX_CHECKOUT_FAILED", **summary,
                "providerCode":summary["providerCodes"][0] if summary["providerCodes"] else None})
        checkout_id = str(response.json().get("id") or "")
        if not checkout_id:
            raise HTTPException(502, detail={"code": "ASAAS_SANDBOX_INVALID_CHECKOUT"})
        with _sandbox_db() as conn:
            conn.execute("UPDATE sandbox_checkout SET checkout_id=?,status=CASE WHEN status='creating' THEN 'pending' ELSE status END WHERE ref=?", (checkout_id,ref))
            row = conn.execute("SELECT * FROM sandbox_checkout WHERE ref=?", (ref,)).fetchone()
        return _sandbox_response(row,uid)

# Isolated hosted-checkout experiment: determine whether a future first
# due date really avoids a charge today. Never touches production state.
class SandboxDeferredRenewalRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    plan: Literal["individual","duo","family"]

def _sandbox_deferred_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS sandbox_deferred_renewal (
        ref TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan TEXT NOT NULL,
        amount_cents INTEGER NOT NULL, first_due TEXT NOT NULL,
        checkout_id TEXT UNIQUE, state TEXT NOT NULL, created_at REAL NOT NULL)""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS sandbox_deferred_one_open
        ON sandbox_deferred_renewal(user_id) WHERE state IN ('creating','created','review')""")

def _sandbox_checkout_error_summary(response):
    import re
    try:
        errors=response.json().get("errors",[])
    except (ValueError,AttributeError):
        errors=[]
    codes=[]
    fields=set()
    for item in errors[:8] if isinstance(errors,list) else []:
        if not isinstance(item,dict): continue
        code=item.get("code")
        if isinstance(code,str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}",code):
            codes.append(code)
        desc=str(item.get("description") or "").casefold()
        # Never log raw provider messages: they may contain customer data.
        for field,patterns in {"due_date":("nextduedate","vencimento","due date"),
            "end_date":("enddate","data final","end date"),
            "callback":("callback","url"),"amount":("valor","amount","value"),
            "recurrence":("recorr","recurrent","subscription","assinatura"),
             "authentication":("api key","access_token","autentica"),
            "item_name":("nome","name","caracter","character"),
            "image":("imagebase64","imagem","image","base64"),
            "items":("items","itens","item"),
            "date_format":("formato","format","yyyy","yyyy-mm-dd")}.items():
            if any(pattern in desc for pattern in patterns): fields.add(field)
    return {"providerStatus":response.status_code,"providerCodes":sorted(set(codes)),"fields":sorted(fields)}

async def _sandbox_list_records(client,resource,params):
    r=await client.get(ASAAS_SANDBOX_URL+"/"+resource,
        headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"},
        params={**params,"limit":100})
    r.raise_for_status()
    data=r.json()
    rows=data.get("data")
    if not isinstance(rows,list) or data.get("hasMore") is not False or any(not isinstance(x,dict) for x in rows):
        raise ValueError("incomplete sandbox listing")
    return rows

async def _sandbox_unbound_recovery(row):
    # Only a sandbox reservation with no delivered checkout URL can be
    # abandoned. Check for any linked payment/subscription first.
    import time
    if row["state"]!="creating" or row["checkout_id"] is not None or time.time()-row["created_at"]<120:
        return False
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            payments=await _sandbox_list_records(client,"payments",{"externalReference":row["ref"]})
            subscriptions=await _sandbox_list_records(client,"subscriptions",{"externalReference":row["ref"],"includeDeleted":"true"})
        # Any result, even an unexpected one, blocks recovery.
        return not payments and not subscriptions
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        return False

async def _sandbox_conventional_evidence(uid):
    # Use ONLY locally linked conventional test checkouts for this owner.
    # No broad search of customer records or use of the production API.
    with _sandbox_db() as conn:
        rows=conn.execute("SELECT * FROM sandbox_checkout WHERE user_id=? AND checkout_id IS NOT NULL ORDER BY created_at DESC LIMIT 5",(uid,)).fetchall()
    results=[]
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        for row in rows:
            cid=_asaas_provider_id(row["checkout_id"])
            if not cid: continue
            payments=await _sandbox_list_records(client,"payments",{"checkoutSession":cid})
            for pay in payments:
                if pay.get("checkoutSession")!=cid: continue
                sid=_asaas_provider_id(pay.get("subscription"))
                pid=_asaas_provider_id(pay.get("id"))
                if not sid or not pid or pay.get("deleted") is True: continue
                r=await client.get(ASAAS_SANDBOX_URL+"/subscriptions/"+sid,
                    headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
                r.raise_for_status()
                sub=r.json()
                if (sub.get("id")!=sid or sub.get("customer")!=pay.get("customer")
                    or sub.get("billingType")!="CREDIT_CARD" or sub.get("cycle")!="MONTHLY"
                    or pay.get("billingType")!="CREDIT_CARD" or sub.get("deleted") is True): continue
                from decimal import Decimal
                try:
                    cents=int(Decimal(str(pay["value"]))*100)
                    if Decimal(str(pay["value"]))*100!=cents or Decimal(str(sub["value"]))*100!=cents or Decimal(str(row["amount"]))*100!=cents: continue
                except (ValueError,ArithmeticError,TypeError,KeyError): continue
                def safe_date(value):
                    from datetime import date
                    try: return date.fromisoformat(value).isoformat()
                    except (TypeError,ValueError): return None
                status=pay.get("status")
                if status not in {"PENDING","CONFIRMED","RECEIVED","AUTHORIZED","OVERDUE","REFUNDED","AWAITING_RISK_ANALYSIS","RECEIVED_IN_CASH","REFUND_REQUESTED","REFUND_IN_PROGRESS","CHARGEBACK_REQUESTED","CHARGEBACK_DISPUTE","AWAITING_CHARGEBACK_REVERSAL","DUNNING_REQUESTED","DUNNING_RECEIVED","PARTIALLY_REFUNDED"}: status="UNKNOWN"
                result={"plan":row["plan"],"amountCents":cents,"paymentStatus":status,
                    "subscriptionStatus":sub.get("status") if sub.get("status") in ("ACTIVE","INACTIVE","EXPIRED") else "UNKNOWN",
                    "dueDate":safe_date(pay.get("dueDate")),"nextDueDate":safe_date(sub.get("nextDueDate")),
                    "paymentDate":safe_date(pay.get("paymentDate") or pay.get("confirmedDate"))}
                if result not in results: results.append(result)
    return results

def _asaas_checkout_item(name,description,cents):
    import base64
    if not isinstance(name,str) or not 1<=len(name)<=30 or len(description)>150:
        raise ValueError("Asaas checkout item text outside API schema")
    image=Path(__file__).with_name("orb_checkout_icon.png").read_bytes()
    return {"name":name,"description":description,"quantity":1,"value":cents/100,
        "imageBase64":base64.b64encode(image).decode("ascii")}

def _sandbox_deferred_payload(ref, plan, first_due):
    tier=_sandbox_tier(plan)
    return {"billingTypes":["CREDIT_CARD"],"chargeTypes":["RECURRENT"],
        "minutesToExpire":60,"externalReference":ref,
        "callback":{k:PUBLIC_BASE_URL+"/api/billing/return/asaas-sandbox?result="+v for k,v in
            (("successUrl","success"),("cancelUrl","cancel"),("expiredUrl","expired"))},
         "items":[_asaas_checkout_item("Orb "+tier["name"]+" - Sandbox",
            "Teste de recorrencia futura; sem Premium real",tier["cents"])],
        "subscription":{"cycle":"MONTHLY","nextDueDate":first_due}}

def _sandbox_deferred_response(row):
    cid=row["checkout_id"]
    return {"sandbox":True,"userId":row["user_id"],"checkoutRef":row["ref"],"plan":row["plan"],
        "firstDueDate":row["first_due"],"renewalCents":row["amount_cents"],"expectedChargeNowCents":0,
         "state":row["state"],"checkoutUrl":"https://sandbox.asaas.com/checkoutSession/show?id="+quote(cid,safe="") if cid and row["state"]=="created" else None,
        "entitlementGranted":False,"productionEnabled":False}

async def _sandbox_store(action,uid,kind,**fields):
    result=await _billing_rpc("orb_sandbox_experiment",{"p_action":action,"p_user":uid,"p_kind":kind,
        **{"p_"+k:v for k,v in fields.items()}})
    if result is not None and not isinstance(result,dict):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_STORAGE_UNAVAILABLE"})
    return result

async def _sandbox_recovery_candidate():
    """One-time read-only recovery of the documented Dec 2 Family test.
    Never search production or accept an arbitrary provider ID from the client.
    """
    from decimal import Decimal,InvalidOperation
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        payments=await _sandbox_list_records(client,"payments",{"billingType":"CREDIT_CARD",
            "dateCreated[ge]":"2026-12-02","dateCreated[le]":"2026-12-02",
            "dueDate[ge]":"2026-12-16","dueDate[le]":"2026-12-16"})
    candidates=[]
    for pay in payments:
        try:
            if pay.get("dateCreated")!="2026-12-02" or pay.get("dueDate")!="2026-12-16" or Decimal(str(pay.get("value")))*100!=2897:
                continue
        except (InvalidOperation,ValueError,TypeError):
            continue
        if pay.get("billingType")!="CREDIT_CARD" or pay.get("deleted") is True:
            continue
        candidates.append(pay)
    if not candidates: return None
    if len(candidates)!=1:
        raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_RECOVERY_AMBIGUOUS"})
    pay=candidates[0]
    cid=_asaas_provider_id(pay.get("checkoutSession"))
    if not cid or not _asaas_provider_id(pay.get("subscription")) or not _asaas_provider_id(pay.get("id")):
        raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_RECOVERY_REFERENCE_REQUIRED"})
    try: ref=str(uuid.UUID(str(pay.get("externalReference"))))
    except (ValueError,TypeError,AttributeError): ref=str(uuid.uuid5(uuid.NAMESPACE_URL,"orb-asaas-sandbox:"+cid))
    row={"ref":ref,"plan":"family","amount_cents":2897,"first_due":"2026-12-16","checkout_id":cid,"state":"review"}
    evidence=await _sandbox_read_deferred_evidence(row)
    if evidence.get("pendingWithoutCaptureObserved") is not True:
        logging.getLogger("uvicorn.error").warning("Asaas sandbox recovery evidence=%s",evidence.get("evidence"))
        raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_FAMILY_EVIDENCE_REQUIRED"})
    return row

async def _sandbox_recover_family(uid):
    try:
        row=await _sandbox_recovery_candidate()
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_RECOVERY_UNAVAILABLE"}) from None
    if row is None: return None
    result=await _sandbox_store("adopt",uid,"renewal",ref=row["ref"],plan=row["plan"],
        cents=row["amount_cents"],due=row["first_due"],checkout=row["checkout_id"])
    recovered=result["row"]
    if recovered["checkout_id"]!=row["checkout_id"] or recovered["plan"]!="family":
        raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_RECOVERY_AMBIGUOUS"})
    logging.getLogger("uvicorn.error").info("Asaas sandbox Family reference recovered into durable storage")
    return recovered

async def _sandbox_create_durable_checkout(uid,kind,row,payload):
    ref=row["ref"]
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            r=await client.post(ASAAS_SANDBOX_URL+"/checkouts",json=payload,
                headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
        if r.status_code in (400,401,403,422):
            summary=_sandbox_checkout_error_summary(r)
            try: await _sandbox_store("update",uid,kind,ref=ref,state="rejected")
            except HTTPException: pass
            logging.getLogger("uvicorn.error").warning("Asaas sandbox %s rejected HTTP=%s codes=%s fields=%s",kind,
                summary["providerStatus"],summary["providerCodes"],summary["fields"])
            raise HTTPException(502,detail={"code":"ASAAS_SANDBOX_CHECKOUT_REJECTED",**summary,
                "providerCode":summary["providerCodes"][0] if summary["providerCodes"] else None})
        r.raise_for_status()
        cid=_asaas_provider_id(r.json().get("id"))
        if not cid: raise ValueError("missing checkout")
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        # Persisted before sending the POST. No retry after ambiguous response.
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_CHECKOUT_REVIEW_REQUIRED"}) from None
    try:
        return await _sandbox_store("update",uid,kind,ref=ref,checkout=cid,state="created")
    except HTTPException:
        # A signed callback may have completed this checkout before the POST returned.
        current=await _sandbox_store("read",uid,kind,ref=ref)
        if current and current["checkout_id"]==cid and current["state"] in ("review","confirmed","expired","canceled"):
            return current
        raise

@router.post("/sandbox/asaas/retirement/checkout/{slot}")
async def sandbox_retirement_checkout(slot:str,authorization:str|None=Header(default=None)):
    from datetime import timedelta
    identity=await _verified_identity(authorization)
    if identity.get("developer") is not True:
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if slot not in ("old","new"):
        raise HTTPException(400,detail={"code":"INVALID_SLOT"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    args={"p_owner":uid,"p_slot":slot}
    row=await _billing_rpc("orb_retirement_checkout",{**args,"p_action":"reserve"})
    ref=str(uuid.UUID(row["ref"]))
    cid=row.get("checkout")
    if row.get("reserved") is True:
        due=(datetime.now(timezone.utc).date()+timedelta(days=14)).isoformat()
        payload=_sandbox_deferred_payload("orb-retirement-fixture-"+ref,"duo" if slot=="old" else "family",due)
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                r=await client.post(ASAAS_SANDBOX_URL+"/checkouts",json=payload,headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0"})
                r.raise_for_status()
                cid=_asaas_provider_id(r.json().get("id"))
                if not cid: raise ValueError("missing checkout")
        except (httpx.HTTPError,ValueError,TypeError,AttributeError):
            raise HTTPException(503,detail={"code":"FIXTURE_CHECKOUT_REVIEW_REQUIRED"}) from None
        await _billing_rpc("orb_retirement_checkout",{**args,"p_action":"bind","p_ref":ref,"p_checkout":cid})
    if not cid:
        raise HTTPException(409,detail={"code":"FIXTURE_CHECKOUT_REVIEW_REQUIRED"})
    return {"sandbox":True,"slot":slot,"checkoutUrl":"https://sandbox.asaas.com/checkoutSession/show?id="+quote(cid,safe=""),"executionEnabled":False,"entitlementGranted":False}

async def _retirement_fixture_status(uid,slot):
    row=await _billing_rpc("orb_retirement_checkout",{"p_owner":uid,"p_slot":slot,"p_action":"read"})
    if not row or not row.get("checkout"):
        return {"slot":slot,"evidence":"missing_checkout"}
    cid=_asaas_provider_id(row["checkout"])
    ref="orb-retirement-fixture-"+str(uuid.UUID(row["ref"]))
    if not cid: raise ValueError("invalid checkout")
    headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"}
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        payments=await _sandbox_list_records(client,"payments",{"checkoutSession":cid})
        if not payments:
            candidates=await _sandbox_list_records(client,"payments",{"externalReference":ref})
            payments=[p for p in candidates if p.get("checkoutSession")==cid]
        if not payments:
            # Recover by the exact checkout ID, never by price/date alone.
            from datetime import timedelta
            today=datetime.now(timezone.utc).date()
            candidates=await _sandbox_list_records(client,"payments",{
                "billingType":"CREDIT_CARD",
                "dueDate[ge]":(today-timedelta(days=1)).isoformat(),
                "dueDate[le]":(today+timedelta(days=15)).isoformat()})
            payments=[p for p in candidates if p.get("checkoutSession")==cid]
        if not payments:
            return {"slot":slot,"evidence":"awaiting_provider_records"}
        if any(p.get("checkoutSession")!=cid for p in payments):
            raise ValueError("checkout mismatch")
        ids={_asaas_provider_id(p.get("subscription")) for p in payments}
        if len(ids)!=1 or None in ids: raise ValueError("subscription mismatch")
        sid=ids.pop()
        r=await client.get(ASAAS_SANDBOX_URL+"/subscriptions/"+sid,headers=headers)
        r.raise_for_status()
        sub=r.json()
        if sub.get("id")!=sid or sub.get("externalReference")!=ref:
            # Diagnose propagation without exposing provider identifiers.
            return {"slot":slot,"evidence":"fixture_reference_mismatch",
                "subscriptionIdMatches":sub.get("id")==sid,
                "subscriptionReferencePresent":bool(sub.get("externalReference")),
                "subscriptionReferenceMatches":sub.get("externalReference")==ref,
                "paymentReferenceMatches":all(p.get("externalReference")==ref for p in payments),
                "paymentReferencePresent":all(bool(p.get("externalReference")) for p in payments),
                "customerMatches":bool(sub.get("customer")) and all(p.get("customer")==sub.get("customer") for p in payments),
                "linkedPaymentCount":len(payments)}
        due=min(p["dueDate"] for p in payments)
        all_payments=await _sandbox_list_records(client,"subscriptions/"+sid+"/payments",{})
        plan="duo" if slot=="old" else "family"
        assessment=_sandbox_renewal_assessment({"checkout_id":cid,"first_due":due,"plan":plan,"amount_cents":_sandbox_tier(plan)["cents"]},payments,sub,all_payments)
        return {"slot":slot,"evidence":assessment["evidence"],"firstDueDate":due,
            "pendingWithoutCaptureObserved":assessment.get("pendingWithoutCaptureObserved",False),
            "authorizationVerified":False}

@router.post("/sandbox/asaas/reprice/restore-duo")
async def sandbox_reprice_restore_duo(authorization:str|None=Header(default=None)):
    from datetime import date,timedelta
    from sandbox_reprice_adapter import SandboxRepriceJournal,SandboxRepriceProvider
    from premium_reprice_executor import execute_reprice
    identity=await _verified_identity(authorization)
    if identity.get("developer") is not True:
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    row=await _billing_rpc("orb_retirement_checkout",{"p_owner":uid,"p_slot":"old","p_action":"read"})
    if not row or row.get("checkout")!=SandboxRepriceProvider.checkout:
        raise HTTPException(409,detail={"code":"DISPOSABLE_FIXTURE_REQUIRED"})
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            provider=SandboxRepriceProvider(client,ASAAS_API_KEY,row["checkout"])
            contract,customer=await provider.resolve()
            journal=SandboxRepriceJournal(_billing_rpc,uid,row["checkout"],contract,customer)
            await journal.reserve()
            # Isolated fixture: the pending invoice substitutes for a paid period
            # solely in this test. No real receipt, entitlement or proration exists.
            context={"operation":journal.operation,"owner":uid,"contract":contract,"customer":customer,
                "current":"family","target":"duo","renewal":date.fromisoformat(provider.due),
                "accepted":True,"receiptVerified":True,"chargeCents":0}
            result=await execute_reprice(context,journal,provider,datetime.now(timezone(timedelta(hours=-3))).date())
    except (httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        raise HTTPException(409,detail={"code":"FIXTURE_REPRICE_REVIEW_REQUIRED"}) from None
    return {"sandbox":True,"simulation":True,"executionEnabled":False,"futureCaptureVerified":False,**result}

@router.get("/sandbox/asaas/retirement/status")
async def sandbox_retirement_status(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if identity.get("developer") is not True:
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    try:
        fixtures=[await _retirement_fixture_status(uid,slot) for slot in ("old","new")]
    except (httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError):
        raise HTTPException(503,detail={"code":"FIXTURE_STATUS_REVIEW_REQUIRED"}) from None
    logging.getLogger("uvicorn.error").info("Asaas retirement fixture assessment=%s",fixtures)
    return {"sandbox":True,"executionEnabled":False,"fixtures":fixtures,"authorizationVerified":False}

@router.get("/sandbox/asaas/retirement/readiness")
async def sandbox_retirement_readiness(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if identity.get("developer") is not True:
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            r=await client.get(ASAAS_SANDBOX_URL+"/subscriptions",params={"limit":1},
                headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"})
            r.raise_for_status()
            if not isinstance(r.json().get("data"),list):
                raise ValueError("invalid provider response")
    except (httpx.HTTPError,ValueError,AttributeError,TypeError):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_RETIREMENT_PROBE_FAILED"}) from None
    uid=str(uuid.UUID(identity["id"]))
    try:
        fixtures=[await _retirement_fixture_status(uid,slot) for slot in ("old","new")]
    except (httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError):
        fixtures=[{"evidence":"fixture_status_review_required"}]
    logging.getLogger("uvicorn.error").info("Asaas retirement fixture assessment=%s",fixtures)
    return {"sandbox":True,"providerReachable":True,"fixtures":fixtures,"fixtureProvisioned":False,
        "executionEnabled":False,"authorizationVerified":False,
        "reason":"DISPOSABLE_FIXTURE_REQUIRED"}

@router.post("/sandbox/asaas/deferred-renewal")
async def sandbox_deferred_renewal(body:SandboxDeferredRenewalRequest,authorization:str|None=Header(default=None)):
    from datetime import timedelta
    import time
    identity=await _verified_identity(authorization)
    if not identity.get("developer"):
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    due=(datetime.now(timezone(timedelta(hours=-3))).date()+timedelta(days=14)).isoformat()
    async with _sandbox_lock:
        existing=await _sandbox_store("read",uid,"renewal")
        if existing is None:
            existing=await _sandbox_recover_family(uid)
        if existing and existing["state"] in ("creating","created","review","confirmed"):
            if existing["plan"]==body.plan and existing["state"]=="created" and time.time()-existing["created_at"]<3300:
                return _sandbox_deferred_response(existing)
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_DEFERRED_REVIEW_REQUIRED"})
        ref=str(uuid.uuid4())
        reservation=await _sandbox_store("reserve",uid,"renewal",ref=ref,plan=body.plan,
            cents=_sandbox_tier(body.plan)["cents"],due=due)
        if not reservation["reserved"]:
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_DEFERRED_REVIEW_REQUIRED"})
        row=await _sandbox_create_durable_checkout(uid,"renewal",reservation["row"],_sandbox_deferred_payload(ref,body.plan,due))
        return _sandbox_deferred_response(row)

def _sandbox_deferred_evidence(row,payments,subscription):
    from datetime import date
    from decimal import Decimal,InvalidOperation
    def cents(value):
        try:
            n=Decimal(str(value))*100
            return int(n) if n.is_finite() and n==n.to_integral_value() else None
        except (InvalidOperation,ValueError,TypeError,OverflowError):
            return None
    due=date.fromisoformat(row["first_due"])
    if not payments:
        return {"evidence":"awaiting_provider_records","prematureCharge":False,"recurrenceObserved":False}
    try:
        sid=subscription.get("id")
        customer=subscription.get("customer")
        if (not _asaas_provider_id(sid) or not _asaas_provider_id(customer)
            or subscription.get("status")!="ACTIVE" or subscription.get("deleted") is True
            or subscription.get("billingType")!="CREDIT_CARD" or subscription.get("cycle")!="MONTHLY"
            or cents(subscription.get("value"))!=row["amount_cents"]):
            raise ValueError("subscription")
        early=False
        first=False
        allowed={"PENDING","CONFIRMED","RECEIVED","AUTHORIZED","AWAITING_RISK_ANALYSIS"}
        for pay in payments:
            if (pay.get("checkoutSession")!=row["checkout_id"] or pay.get("subscription")!=sid
                or pay.get("customer")!=customer or pay.get("billingType")!="CREDIT_CARD"
                or cents(pay.get("value"))!=row["amount_cents"] or pay.get("status") not in allowed
                or pay.get("deleted") is True):
                raise ValueError("payment")
            pd=date.fromisoformat(pay["dueDate"])
            first=first or pd==due
            if pd<due: early=True
            if pay.get("status") in ("CONFIRMED","RECEIVED","AUTHORIZED"):
                paid=pay.get("paymentDate") or pay.get("confirmedDate")
                if not paid or date.fromisoformat(paid)<due: early=True
        if early: return {"evidence":"premature_charge_or_authorization_review","prematureCharge":True,"recurrenceObserved":True}
        if not first: raise ValueError("first due date missing")
        return {"evidence":"future_recurrence_observed","prematureCharge":False,"recurrenceObserved":True}
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
        return {"evidence":"provider_mismatch_review","prematureCharge":None,"recurrenceObserved":False}

def _sandbox_renewal_assessment(row,payments,subscription,all_payments):
    """Read-only evidence: pending first charge is not a guaranteed future capture."""
    from datetime import date
    from decimal import Decimal
    import calendar
    base=_sandbox_deferred_evidence(row,payments,subscription)
    result={**base,"firstPaymentStatus":None,"nextDueDate":None,
        "pendingWithoutCaptureObserved":False,"authorizationVerified":False}
    if base["evidence"]!="future_recurrence_observed":
        return result
    try:
        first=date.fromisoformat(row["first_due"])
        sid=subscription["id"]
        customer=subscription["customer"]
        next_month=first.month%12+1
        next_year=first.year+int(first.month==12)
        expected_next=date(next_year,next_month,min(first.day,calendar.monthrange(next_year,next_month)[1]))
        next_due=date.fromisoformat(subscription["nextDueDate"])
        result["nextDueDate"]=next_due.isoformat()
        if next_due!=expected_next:
            return {**result,"evidence":"provider_mismatch_review"}
        linked=[p for p in payments if p.get("dueDate")==first.isoformat()]
        if len(linked)!=1 or not _asaas_provider_id(linked[0].get("id")):
            return {**result,"evidence":"provider_mismatch_review"}
        pid=linked[0]["id"]
        if not all_payments or len({p.get("id") for p in all_payments})!=len(all_payments):
            return {**result,"evidence":"provider_mismatch_review"}
        matched=[p for p in all_payments if p.get("id")==pid]
        if len(matched)!=1 or matched[0].get("status")!=linked[0].get("status") or matched[0].get("dueDate")!=first.isoformat():
            return {**result,"evidence":"provider_mismatch_review"}
        for pay in all_payments:
            if (pay.get("subscription")!=sid or pay.get("customer")!=customer
                or pay.get("billingType")!="CREDIT_CARD" or pay.get("deleted") is True
                or Decimal(str(pay["value"]))*100!=row["amount_cents"]):
                return {**result,"evidence":"provider_mismatch_review"}
            due=date.fromisoformat(pay["dueDate"])
            if due<first or pay.get("status")!="PENDING" or any(pay.get(k) for k in
                ("paymentDate","confirmedDate","clientPaymentDate","creditDate","transactionReceiptUrl")):
                return {**result,"evidence":"premature_charge_or_authorization_review",
                    "prematureCharge":None}
        result["firstPaymentStatus"]="PENDING"
        result["pendingWithoutCaptureObserved"]=True
        return result
    except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        return {**result,"evidence":"provider_mismatch_review"}

async def _sandbox_read_deferred_evidence(item):
    cid=_asaas_provider_id(item["checkout_id"])
    if not cid:
        return {"evidence":"checkout_creation_review","authorizationVerified":False}
    headers={"access_token":ASAAS_API_KEY,"User-Agent":"OrbMusic/1.9.0","Accept":"application/json"}
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        payments=await _sandbox_list_records(client,"payments",{"checkoutSession":cid})
        if not payments:
            # Some sandbox recurring charges are visible by due date before
            # the checkout-session filter indexes them. Never match by amount
            # or date alone: require the exact same provider checkout ID.
            first_due=item["first_due"]
            candidates=await _sandbox_list_records(client,"payments",{
                "billingType":"CREDIT_CARD","dueDate[ge]":first_due,"dueDate[le]":first_due})
            payments=[p for p in candidates if p.get("checkoutSession")==cid]
            if payments:
                logging.getLogger("uvicorn.error").info("Asaas sandbox recurrence recovered by exact checkout match in due-date listing")
        if not payments:
            return {**_sandbox_deferred_evidence(item,[],{}),"authorizationVerified":False}
        ids={_asaas_provider_id(p.get("subscription")) for p in payments}
        if len(ids)!=1 or None in ids:
            raise ValueError("multiple or missing subscriptions")
        sid=ids.pop()
        r=await client.get(ASAAS_SANDBOX_URL+"/subscriptions/"+sid,headers=headers)
        r.raise_for_status()
        sub=r.json()
        if not isinstance(sub,dict) or sub.get("id")!=sid:
            raise ValueError("wrong subscription")
        all_payments=await _sandbox_list_records(client,"payments",{"subscription":sid})
        if not all_payments:
            all_payments=await _sandbox_list_records(client,"subscriptions/"+sid+"/payments",{})
        assessment=_sandbox_renewal_assessment(item,payments,sub,all_payments)
        logging.getLogger("uvicorn.error").info("Asaas sandbox recurrence API assessment=%s linkedCount=%s subscriptionCount=%s pending=%s firstStatus=%s nextDue=%s",
            assessment["evidence"],len(payments),len(all_payments),assessment.get("pendingWithoutCaptureObserved",False),
            assessment.get("firstPaymentStatus"),assessment.get("nextDueDate"))
        return assessment

def _sandbox_switch_preflight(item,evidence,conventional):
    # Test fixtures are not necessarily a coherent migration pair. A
    # replacement must begin exactly at the paid-through date, not merely
    # have a future first charge.
    from datetime import date
    paid=[r for r in conventional if r.get("paymentStatus") in ("CONFIRMED","RECEIVED")
        and r.get("subscriptionStatus")=="ACTIVE" and r.get("nextDueDate")
        and r.get("plan")!=item["plan"]]
    result={"executionEnabled":False,"oldRecurrencePreserved":True,
        "newPendingObserved":evidence.get("pendingWithoutCaptureObserved") is True,
        "alignedPaidPeriod":False,"reason":"OLD_CONTRACT_NOT_VERIFIED"}
    if not result["newPendingObserved"]:
        return {**result,"reason":"NEW_RECURRENCE_NOT_VERIFIED"}
    if len(paid)!=1:
        return result
    old=paid[0]
    # nextDueDate is provider scheduling evidence, not proof of paid-through
    # period; actual production switch also needs the applied receipt.
    result["oldNextDueDate"]=old["nextDueDate"]
    result["newFirstDueDate"]=item["first_due"]
    if old["nextDueDate"]!=item["first_due"]:
        return {**result,"reason":"BILLING_DATE_MISMATCH"}
    return {**result,"alignedPaidPeriod":True,"reason":"RECEIPT_AND_AUTHORIZATION_REVIEW_REQUIRED"}

def _sandbox_log_evidence(item,evidence,preflight):
    logging.getLogger("uvicorn.error").info("Asaas sandbox recurrence evidence plan=%s cents=%s firstDue=%s result=%s paymentStatus=%s nextDue=%s pendingWithoutCapture=%s switchReview=%s oldNextDue=%s",
        item["plan"],item["amount_cents"],item["first_due"],evidence.get("evidence"),
        evidence.get("firstPaymentStatus"),evidence.get("nextDueDate"),
        evidence.get("pendingWithoutCaptureObserved",False),preflight["reason"],preflight.get("oldNextDueDate"))

@router.on_event("startup")
async def _sandbox_completed_recurrence_probe():
    # One read-only audit of the latest completed sandbox test on deploy.
    # No card/customer identifiers or raw provider bodies in logs.
    if not _asaas_sandbox_ready(): return
    try:
        with _sandbox_db() as conn:
            _sandbox_deferred_table(conn)
            item=conn.execute("SELECT * FROM sandbox_deferred_renewal WHERE state='review' AND checkout_id IS NOT NULL ORDER BY created_at DESC LIMIT 1").fetchone()
        if item is None:
            candidate=await _sandbox_recovery_candidate()
            logging.getLogger("uvicorn.error").info("Asaas sandbox recurrence audit recovered candidate=%s; adoption requires verified owner",bool(candidate))
            return
        evidence=await _sandbox_read_deferred_evidence(item)
        conventional=await _sandbox_conventional_evidence(item["user_id"])
        for entry in conventional:
            _billing_logger.info("Asaas sandbox conventional evidence plan=%s cents=%s payment=%s recurrence=%s due=%s next=%s",
                entry["plan"],entry["amountCents"],entry["paymentStatus"],entry["subscriptionStatus"],entry["dueDate"],entry["nextDueDate"])
        _sandbox_log_evidence(item,evidence,_sandbox_switch_preflight(item,evidence,conventional))
    except Exception as exc:
        logging.getLogger("uvicorn.error").warning("Asaas sandbox recurrence audit unavailable type=%s",type(exc).__name__)

@router.get("/sandbox/asaas/deferred-renewal/status")
async def sandbox_deferred_renewal_status(checkout_ref:uuid.UUID|None=None,authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if not identity.get("developer"):
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    item=await _sandbox_store("read",uid,"renewal",ref=str(checkout_ref) if checkout_ref else None)
    if item is None and checkout_ref is None:
        item=await _sandbox_recover_family(uid)
    if item is None:
        raise HTTPException(404,detail={"code":"ASAAS_SANDBOX_NOT_FOUND"})
    result=_sandbox_deferred_response(item)
    cid=_asaas_provider_id(item["checkout_id"])
    try:
        conventional=await _sandbox_conventional_evidence(uid)
        for entry in conventional:
            _billing_logger.info("Asaas sandbox conventional evidence plan=%s cents=%s payment=%s recurrence=%s due=%s next=%s",
                entry["plan"],entry["amountCents"],entry["paymentStatus"],entry["subscriptionStatus"],entry["dueDate"],entry["nextDueDate"])
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        conventional=[]
        _billing_logger.warning("Asaas sandbox conventional evidence unavailable")
    result["conventionalEvidence"]=conventional
    if not cid:
        return {**result,"evidence":"checkout_creation_review","authorizationVerified":False}
    try:
        evidence=await _sandbox_read_deferred_evidence(item)
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_DEFERRED_STATUS_UNAVAILABLE"}) from None
    if evidence.get("pendingWithoutCaptureObserved") is True and item["state"]=="created":
        item=await _sandbox_store("update",uid,"renewal",ref=item["ref"],checkout=cid,state="review")
        result=_sandbox_deferred_response(item)
    preflight=_sandbox_switch_preflight(item,evidence,conventional)
    _sandbox_log_evidence(item,evidence,preflight)
    return {**result,**evidence,"switchPreflight":preflight,"authorizationVerified":False}


def _sandbox_proration_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS sandbox_proration (
        ref TEXT PRIMARY KEY, user_id TEXT NOT NULL, renewal_ref TEXT NOT NULL,
        amount_cents INTEGER NOT NULL, checkout_id TEXT UNIQUE,
        state TEXT NOT NULL, created_at REAL NOT NULL)""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS sandbox_proration_open
        ON sandbox_proration(renewal_ref) WHERE state IN ('creating','created','review','confirmed')""")

def _sandbox_proration_fixture():
    # Fixed experiment only. Real quotes MUST use the actual applied receipt,
    # paid period, remaining time, and signed user acceptance.
    from decimal import Decimal,ROUND_HALF_UP
    old=_sandbox_tier("duo")["cents"]
    new=_sandbox_tier("family")["cents"]
    amount=int((Decimal(new-old)*14/30).quantize(Decimal("1"),rounding=ROUND_HALF_UP))
    return {"fromPlan":"duo","toPlan":"family","paidCents":old,"targetCents":new,
        "remainingDays":14,"periodDays":30,"chargeCents":amount,"simulated":True}

def _sandbox_proration_payload(ref,amount):
    return {"billingTypes":["CREDIT_CARD"],"chargeTypes":["DETACHED"],
        "minutesToExpire":60,"externalReference":ref,
        "callback":{k:PUBLIC_BASE_URL+"/api/billing/return/asaas-sandbox?result="+v for k,v in
            (("successUrl","success"),("cancelUrl","cancel"),("expiredUrl","expired"))},
        "items":[_asaas_checkout_item("Orb Upgrade - Sandbox",
            "Teste avulso proporcional simulado; sem Premium real",amount)]}

def _sandbox_proration_response(row):
    return {"sandbox":True,"userId":row["user_id"],"checkoutRef":row["ref"],
        "renewalRef":row["renewal_ref"],"state":row["state"],"chargeCents":row["amount_cents"],
        "fixture":_sandbox_proration_fixture(),
        "checkoutUrl":"https://sandbox.asaas.com/checkoutSession/show?id="+quote(row["checkout_id"],safe="") if row["checkout_id"] and row["state"]=="created" else None,
        "productionEnabled":False,"entitlementGranted":False,"executionEnabled":False}

@router.post("/sandbox/asaas/proration")
async def sandbox_proration_start(authorization:str|None=Header(default=None)):
    import time
    identity=await _verified_identity(authorization)
    if not identity.get("developer"):
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    async with _sandbox_lock:
        renewal=await _sandbox_store("read",uid,"renewal")
        if renewal is None:
            renewal=await _sandbox_recover_family(uid)
        if not renewal or renewal["plan"]!="family" or renewal["state"] not in ("review","created") or not renewal["checkout_id"]:
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_FAMILY_RENEWAL_REQUIRED"})
        existing=await _sandbox_store("read",uid,"proration")
        if existing and existing["state"] in ("creating","created","review","confirmed"):
            if existing["state"]=="created" and time.time()-existing["created_at"]<3300:
                return _sandbox_proration_response(existing)
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_PRORATION_REVIEW_REQUIRED"})
        try:
            evidence=await _sandbox_read_deferred_evidence(renewal)
        except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
            raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_DEFERRED_STATUS_UNAVAILABLE"}) from None
        if evidence.get("pendingWithoutCaptureObserved") is not True:
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_FAMILY_EVIDENCE_REQUIRED"})
        if renewal["state"]=="created":
            renewal=await _sandbox_store("update",uid,"renewal",ref=renewal["ref"],checkout=renewal["checkout_id"],state="review")
        ref=str(uuid.uuid4())
        cents=_sandbox_proration_fixture()["chargeCents"]
        reservation=await _sandbox_store("reserve",uid,"proration",ref=ref,plan="family",cents=cents,parent=renewal["ref"])
        if not reservation["reserved"]:
            raise HTTPException(409,detail={"code":"ASAAS_SANDBOX_PRORATION_REVIEW_REQUIRED"})
        row=await _sandbox_create_durable_checkout(uid,"proration",reservation["row"],_sandbox_proration_payload(ref,cents))
        return _sandbox_proration_response(row)

def _sandbox_proration_evidence(row,payments):
    from decimal import Decimal
    from datetime import date
    base={"paymentVerified":False,"paymentStatus":None}
    if not payments: return {**base,"evidence":"awaiting_provider_records"}
    if len(payments)!=1: return {**base,"evidence":"provider_mismatch_review"}
    pay=payments[0]
    try:
        if (not _asaas_provider_id(pay.get("id")) or not _asaas_provider_id(pay.get("customer"))
            or pay.get("checkoutSession")!=row["checkout_id"] or pay.get("subscription")
            or pay.get("installment") or pay.get("deleted") is True or pay.get("billingType")!="CREDIT_CARD"
            or Decimal(str(pay["value"]))*100!=row["amount_cents"]):
            return {**base,"evidence":"provider_mismatch_review"}
        status=pay.get("status")
        if status in ("CONFIRMED","RECEIVED"):
            paid=date.fromisoformat(pay.get("paymentDate") or pay.get("confirmedDate"))
            return {"paymentVerified":True,"paymentStatus":status,"paymentDate":paid.isoformat(),"evidence":"detached_payment_observed"}
        if status in ("PENDING","AUTHORIZED","AWAITING_RISK_ANALYSIS","OVERDUE","REFUNDED","REFUND_IN_PROGRESS","CHARGEBACK_REQUESTED","CHARGEBACK_DISPUTE","PARTIALLY_REFUNDED"):
            return {**base,"paymentStatus":status,"evidence":"payment_not_confirmed"}
        return {**base,"evidence":"provider_mismatch_review"}
    except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        return {**base,"evidence":"provider_mismatch_review"}

@router.get("/sandbox/asaas/proration/status")
async def sandbox_proration_status(authorization:str|None=Header(default=None)):
    identity=await _verified_identity(authorization)
    if not identity.get("developer"):
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    row=await _sandbox_store("read",uid,"proration")
    if row is None: raise HTTPException(404,detail={"code":"ASAAS_SANDBOX_NOT_FOUND"})
    result=_sandbox_proration_response(row)
    if not row["checkout_id"]:
        return {**result,"paymentVerified":False,"evidence":"checkout_creation_review"}
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            payments=await _sandbox_list_records(client,"payments",{"checkoutSession":row["checkout_id"]})
        evidence=_sandbox_proration_evidence(row,payments)
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_PRORATION_STATUS_UNAVAILABLE"}) from None
    if evidence["paymentVerified"] and row["state"] in ("created","review","confirmed"):
        row=await _sandbox_store("update",uid,"proration",ref=row["ref"],checkout=row["checkout_id"],state="confirmed")
    logging.getLogger("uvicorn.error").info("Asaas sandbox detached evidence cents=%s result=%s status=%s",
        row["amount_cents"],evidence["evidence"],evidence["paymentStatus"])
    return {**_sandbox_proration_response(row),**evidence}

@router.get("/sandbox/asaas/switch-preflight")
async def sandbox_switch_preflight(authorization:str|None=Header(default=None)):
    """Read-only, owner-only diagnostic. No checkout, adoption or entitlement writes."""
    identity=await _verified_identity(authorization)
    if identity.get("developer") is not True:
        raise HTTPException(403,detail={"code":"ASAAS_SANDBOX_OWNER_ONLY"})
    if not _asaas_sandbox_ready():
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_NOT_CONFIGURED"})
    uid=str(uuid.UUID(identity["id"]))
    renewal=await _sandbox_store("read",uid,"renewal")
    pror=await _sandbox_store("read",uid,"proration")
    base={"sandbox":True,"executionEnabled":False,"oldRecurrencePreserved":True,
        "authorizationVerified":False,"entitlementGranted":False}
    if not renewal or not renewal.get("checkout_id"):
        return {**base,"reason":"NEW_RECURRENCE_NOT_VERIFIED","prorationVerified":False}
    try:
        evidence=await _sandbox_read_deferred_evidence(renewal)
        conventional=await _sandbox_conventional_evidence(uid)
        payment={"paymentVerified":False,"evidence":"missing_or_unbound"}
        if (pror and pror.get("renewal_ref")==renewal["ref"] and pror.get("checkout_id")
            and pror.get("state")=="confirmed" and pror.get("amount_cents")==_sandbox_proration_fixture()["chargeCents"]):
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                records=await _sandbox_list_records(client,"payments",{"checkoutSession":pror["checkout_id"]})
            payment=_sandbox_proration_evidence(pror,records)
    except (httpx.HTTPError,ValueError,TypeError,AttributeError,KeyError):
        raise HTTPException(503,detail={"code":"ASAAS_SANDBOX_SWITCH_STATUS_UNAVAILABLE"}) from None
    preflight=_sandbox_switch_preflight(renewal,evidence,conventional)
    blockers=[]
    if not preflight["newPendingObserved"]:
        blockers.append("NEW_RECURRENCE_NOT_VERIFIED")
    if not preflight["alignedPaidPeriod"]:
        blockers.append(preflight["reason"] if preflight["reason"]!="NEW_RECURRENCE_NOT_VERIFIED" else "OLD_CONTRACT_NOT_VERIFIED")
    if not payment["paymentVerified"]:
        blockers.append("PRORATION_NOT_VERIFIED")
    # Pending Sandbox recurrence cannot certify a reusable card authorization.
    blockers.append("NEW_AUTHORIZATION_NOT_VERIFIED")
    result={**preflight,**base,"newFirstDueDate":renewal["first_due"],
        "prorationVerified":payment["paymentVerified"],"prorationEvidence":payment["evidence"],
        "prorationSimulated":True,"blockers":blockers,
        "reason":blockers[0]}
    logging.getLogger("uvicorn.error").info("Asaas sandbox switch diagnostic blockers=%s prorationVerified=%s",
        blockers,payment["paymentVerified"])
    return result

def _sandbox_proration_event(conn,body,event):
    if event not in ("CHECKOUT_CREATED","CHECKOUT_PAID","CHECKOUT_CANCELED","CHECKOUT_EXPIRED"): return
    checkout=body.get("checkout")
    if not isinstance(checkout,dict): return
    cid=_asaas_provider_id(checkout.get("id"))
    if not cid: return
    ref=checkout.get("externalReference")
    _sandbox_proration_table(conn)
    row=conn.execute("SELECT * FROM sandbox_proration WHERE checkout_id=?",(cid,)).fetchone()
    if row is None and isinstance(ref,str):
        row=conn.execute("SELECT * FROM sandbox_proration WHERE ref=?",(ref,)).fetchone()
    if row is None: return
    if ref not in (None,"",row["ref"]) or row["checkout_id"] not in (None,cid):
        raise HTTPException(409,detail="Sandbox proration checkout mismatch")
    expected={"CHECKOUT_CREATED":"ACTIVE","CHECKOUT_PAID":"PAID","CHECKOUT_CANCELED":"CANCELED","CHECKOUT_EXPIRED":"EXPIRED"}[event]
    if checkout.get("status") not in (None,expected):
        raise HTTPException(409,detail="Sandbox proration status mismatch")
    state=row["state"]
    if state=="creating" and event=="CHECKOUT_CREATED": state="created"
    elif state in ("creating","created","review") and event=="CHECKOUT_PAID": state="review"
    elif state in ("creating","created") and event in ("CHECKOUT_CANCELED","CHECKOUT_EXPIRED"):
        state="canceled" if event=="CHECKOUT_CANCELED" else "expired"
    conn.execute("UPDATE sandbox_proration SET checkout_id=COALESCE(checkout_id,?),state=? WHERE ref=?",(cid,state,row["ref"]))

@router.get("/sandbox/asaas/status")
async def asaas_sandbox_status(checkout_ref: str = Query(..., min_length=36, max_length=36), authorization: str | None = Header(default=None)):
    identity = await _sandbox_owner(authorization)
    with _sandbox_db() as conn:
        row = conn.execute("SELECT * FROM sandbox_checkout WHERE ref=? AND user_id=?", (checkout_ref,identity["id"])).fetchone()
    if row is None:
        raise HTTPException(404, detail={"code":"ASAAS_SANDBOX_NOT_FOUND"})
    return _sandbox_response(row, identity["id"])

def _sandbox_deferred_event(conn,body,event):
    if event not in {"CHECKOUT_CREATED","CHECKOUT_PAID","CHECKOUT_CANCELED","CHECKOUT_EXPIRED"}:
        return
    checkout=body.get("checkout")
    if not isinstance(checkout,dict):
        return
    cid=_asaas_provider_id(checkout.get("id"))
    ref=checkout.get("externalReference")
    if not cid:
        return
    expected={"CHECKOUT_CREATED":"ACTIVE","CHECKOUT_PAID":"PAID",
        "CHECKOUT_CANCELED":"CANCELED","CHECKOUT_EXPIRED":"EXPIRED"}[event]
    if checkout.get("status") not in (None,expected):
        raise HTTPException(409,detail="Deferred checkout event status mismatch")
    _sandbox_deferred_table(conn)
    row=conn.execute("SELECT * FROM sandbox_deferred_renewal WHERE checkout_id=?",(cid,)).fetchone()
    if row is None and isinstance(ref,str):
        row=conn.execute("SELECT * FROM sandbox_deferred_renewal WHERE ref=?",(ref,)).fetchone()
    if row is None:
        return
    if (ref not in (None,"",row["ref"]) or row["checkout_id"] not in (None,cid)):
        raise HTTPException(409,detail="Deferred checkout mismatch")
    state=row["state"]
    if state in ("abandoned","rejected"):
        conn.execute("UPDATE sandbox_deferred_renewal SET checkout_id=COALESCE(checkout_id,?) WHERE ref=?",(cid,row["ref"]))
        _billing_logger.warning("Late Asaas sandbox event for closed unbound attempt; event=%s",event)
        return
    if event=="CHECKOUT_CREATED" and state=="creating":
        state="created"
    elif event=="CHECKOUT_PAID":
        # A checkout completion is not proof of a paid receipt nor of a
        # card authorization valid for future renewals. Keep it reserved.
        state="review"
    elif event in ("CHECKOUT_CANCELED","CHECKOUT_EXPIRED") and state in ("creating","created"):
        state="canceled" if event=="CHECKOUT_CANCELED" else "expired"
    conn.execute("UPDATE sandbox_deferred_renewal SET checkout_id=COALESCE(checkout_id,?),state=? WHERE ref=?",(cid,state,row["ref"]))

def _sandbox_event(body: dict):
    event = str(body.get("event") or "")
    eid = str(body.get("id") or "")
    if not eid:
        raise HTTPException(400, detail="Missing event id")
    checkout = body.get("checkout") or {}
    payment = body.get("payment") or {}
    subscription = body.get("subscription") or {}
    cid = str(checkout.get("id") or payment.get("checkoutSession") or "")
    sid = str(subscription.get("id") or payment.get("subscription") or "")
    ref = str(checkout.get("externalReference") or subscription.get("externalReference") or payment.get("externalReference") or "")
    with _sandbox_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sandbox_events WHERE id=?", (eid,)).fetchone():
            return {"ok": True, "sandbox": True, "duplicate": True}
        _sandbox_deferred_event(conn,body,event)
        _sandbox_proration_event(conn,body,event)
        row = conn.execute("""SELECT * FROM sandbox_checkout WHERE
            (?<>'' AND checkout_id=?) OR (?<>'' AND subscription_id=?) OR (?<>'' AND ref=?)""",
            (cid,cid,sid,sid,ref,ref)).fetchone()
        if row is not None:
            if cid and row["checkout_id"] and cid != row["checkout_id"]:
                raise HTTPException(409, detail="Checkout mismatch")
            if sid and row["subscription_id"] and sid != row["subscription_id"]:
                raise HTTPException(409, detail="Subscription mismatch")
            status = {
                "CHECKOUT_PAID":"paid", "CHECKOUT_CANCELED":"canceled", "CHECKOUT_EXPIRED":"expired",
                "PAYMENT_CONFIRMED":"paid", "PAYMENT_RECEIVED":"paid", "PAYMENT_OVERDUE":"past_due",
                "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED":"payment_refused", "PAYMENT_REPROVED_BY_RISK_ANALYSIS":"payment_refused",
                "PAYMENT_REFUNDED":"refunded", "PAYMENT_PARTIALLY_REFUNDED":"partially_refunded",
                "PAYMENT_REFUND_IN_PROGRESS":"refund_in_progress", "PAYMENT_CHARGEBACK_REQUESTED":"chargeback",
                "PAYMENT_CHARGEBACK_DISPUTE":"chargeback", "SUBSCRIPTION_DELETED":"canceled",
            }.get(event)
            if event == "CHECKOUT_CREATED" and row["status"] == "creating":
                status = "pending"
            conn.execute("UPDATE sandbox_checkout SET checkout_id=COALESCE(checkout_id,?), subscription_id=COALESCE(subscription_id,?), status=COALESCE(?,status) WHERE ref=?",
                         (cid or None,sid or None,status,row["ref"]))
        conn.execute("INSERT INTO sandbox_events(id) VALUES(?)",(eid,))
    return {"ok":True,"sandbox":True}

@router.post("/webhooks/asaas")
async def asaas_webhook(request: Request, asaas_access_token: str | None = Header(default=None, alias="asaas-access-token")):
    if not _asaas_sandbox_ready():
        raise HTTPException(503, detail="Asaas sandbox not configured")
    if not asaas_access_token or not hmac.compare_digest(asaas_access_token, ASAAS_WEBHOOK_TOKEN):
        raise HTTPException(401, detail="Invalid Asaas webhook token")
    body = await request.json()
    event=body.get("event")
    if event in ("CHECKOUT_CREATED","CHECKOUT_PAID","CHECKOUT_CANCELED","CHECKOUT_EXPIRED"):
        checkout=body.get("checkout")
        if isinstance(checkout,dict) and _asaas_provider_id(checkout.get("id")):
            expected={"CHECKOUT_CREATED":"ACTIVE","CHECKOUT_PAID":"PAID","CHECKOUT_CANCELED":"CANCELED","CHECKOUT_EXPIRED":"EXPIRED"}[event]
            if checkout.get("status") not in (None,expected):
                observed=checkout.get("status")
                observed=observed if observed in ("ACTIVE","PAID","CANCELED","EXPIRED") else "UNKNOWN"
                logging.getLogger("uvicorn.error").warning("Asaas sandbox callback review event=%s expected=%s observed=%s",
                    event,expected,observed)
                raise HTTPException(409,detail="Sandbox checkout event status mismatch")
            try: ref=str(uuid.UUID(str(checkout.get("externalReference"))))
            except (ValueError,TypeError,AttributeError): ref=None
            eid=_asaas_provider_id(body.get("id"))
            if not eid: raise HTTPException(400,detail="Invalid sandbox event id")
            try:
                durable=await _billing_rpc("orb_sandbox_experiment_event",{"p_event_id":eid,"p_event":event,
                    "p_checkout":checkout["id"],"p_ref":ref})
            except HTTPException as exc:
                logging.getLogger("uvicorn.error").warning("Asaas sandbox durable callback review event=%s HTTP=%s",
                    event,exc.status_code)
                raise
            if durable.get("latePaymentReview"):
                logging.getLogger("uvicorn.error").warning("Late payment for closed durable sandbox checkout; manual review")
    result = _sandbox_event(body)
    event = str(body.get("event") or "")
    if event.isascii() and event.replace("_","").isalpha() and len(event) <= 64:
        logging.getLogger("uvicorn.error").info("Asaas sandbox webhook event=%s duplicate=%s", event, bool(result.get("duplicate")))
    return result


@router.get("/return/{provider}")
async def billing_return(provider: str, result: str | None = None):
    if provider == "asaas-sandbox":
        return {"sandbox": True, "message": "Retorne ao Orb e consulte o estado do teste. O redirecionamento nao confirma pagamento."}
    if provider == "asaas-production":
        return {"ok":True,"provider":"asaas","result":result or "returned",
            "message":"Retorne ao Orb e consulte o status da assinatura. O retorno nao confirma pagamento."}
    return {
        "ok": True,
        "provider": provider,
        "result": result or "returned",
        "message": "Pagamento processado. Você já pode voltar ao Orb.",
    }

import orb_token

def _direct_card_ready(request):
    if os.getenv("ORB_DISABLE_TOKENIZED_CARD")=="1" or not _asaas_sales_enabled() or not _asaas_production_credentials():
        return False
    try:
        orb_token.client_ip(request)
        return True
    except orb_token.PaymentError:
        return False

@router.post("/premium/native/card", include_in_schema=False)
@router.post("/premium/choose/card", include_in_schema=False)
async def premium_choice_card(request:Request):
    # No Pydantic validation of payment fields: never reflect cardholder input in a 422.
    native=request.url.path.endswith("/premium/native/card")
    if not native:
        _choice_browser_origin(request)
    if not _direct_card_ready(request):
        raise HTTPException(503,detail={"code":"CARD_UNAVAILABLE"})
    if request.headers.get("content-type","").split(";")[0].lower()!="application/json":
        raise HTTPException(415)
    raw=bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk)>4096: raise HTTPException(413)
        raw.extend(chunk)
    try:
        import json
        payload=json.loads(raw)
        raw.clear()
        if not isinstance(payload,dict) or payload.get("confirm") is not True:
            raise ValueError()
        if native:
            _native_checkout_auth(request,payload.get("token"))
        session=_checkout_chooser.get(payload.get("token"))
    except (ValueError,TypeError,_MPSharedReview):
        raise HTTPException(400,detail={"code":"INVALID_SESSION"}) from None
    async with session.lock:
        actor=session.actor
        tier=session.tier
        cents=_sandbox_tier(tier)["cents"]
        if (session.chosen is not None or payload.get("tier")!=tier or payload.get("cents")!=cents
            or not _asaas_public_plan_enabled(tier) or not _mp_shared_management.enabled()):
            raise HTTPException(409,detail={"code":"CARD_UNAVAILABLE"})
        try:
            identity=await _checkout_chooser.identity(session)
            providers,locked=await _checkout_chooser.options(actor,tier)
            if locked or "asaas" not in providers or identity.get("developer") is not False:
                raise HTTPException(409,detail={"code":"CARD_UNAVAILABLE"})
            ip=orb_token.client_ip(request)
            async with _checkout_locks.setdefault(actor,asyncio.Lock()):
                await _require_pilot_readiness()
                pre=await _asaas_checkout_preflight(identity,session.authorization)
                if pre.get("openIntent") is not None:
                    raise HTTPException(409,detail={"code":"CHECKOUT_ALREADY_OPEN"})
                if await _billing_rpc("orb_card_attempt_v1",{"p_actor":actor,"p_address":hashlib.sha256(ip.encode()).hexdigest()}) is not True:
                    raise HTTPException(429,detail={"code":"CARD_LIMIT"})
                intent=None
                async def reserve():
                    nonlocal intent
                    await _checkout_chooser.identity(session)
                    if not _asaas_public_plan_enabled(tier):
                        raise orb_token.PaymentError("CARD_UNAVAILABLE")
                    session.chosen="asaas"
                    record=await _billing_rpc("orb_premium_v2_reserve_checkout",
                        {"p_actor":actor,"p_tier":tier,"p_environment":"production"})
                    if not isinstance(record,dict) or record.get("created") is not True or record.get("amountCents")!=cents:
                        raise orb_token.PaymentError("SUBSCRIPTION_REVIEW_REQUIRED")
                    intent=str(uuid.UUID(record["id"]))
                    return intent
                sid=await orb_token.subscribe(sandbox=False,key=_asaas_production_credentials()[0],
                    details=payload.get("details"),ip=ip,cents=cents,tier=tier,reference=session.id,reserve=reserve)
                bound=await _billing_rpc("orb_bind_token_subscription",{"p_actor":actor,"p_intent":intent,"p_sid":sid})
                if bound is not True: raise orb_token.PaymentError("SUBSCRIPTION_REVIEW_REQUIRED")
                return _choice_json({"status":"awaiting_payment_confirmation"})
        except orb_token.PaymentError as error:
            raise HTTPException(409,detail={"code":str(error)}) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503,detail={"code":"SUBSCRIPTION_REVIEW_REQUIRED"}) from None
