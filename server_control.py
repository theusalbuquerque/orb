from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException

import billing_api
from billing_api import _verified_identity, subscription_for_identity

router = APIRouter(prefix="/api/control", tags=["server-control"])

SUPABASE_URL = billing_api.SUPABASE_URL
SUPABASE_KEY = billing_api.SUPABASE_KEY

TIMEOUT = httpx.Timeout(15.0, connect=8.0)

DEFAULT_CONFIG: dict[str, Any] = {
    "automix25Enabled": True,
    "orbSwitchEnabled": True,
    "premiumCardEnabled": True,
    "roomsEnabled": True,
    "losslessMobileEnabled": True,
    "refreshIntervalSeconds": 60,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_supabase() -> None:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise HTTPException(
            status_code=503,
            detail="Server control requires Supabase URL and publishable key",
        )


def _rpc_headers(authorization: str | None = None) -> dict[str, str]:
    _require_supabase()
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": authorization or f"Bearer {SUPABASE_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


async def _rpc(
    name: str,
    payload: dict[str, Any] | None = None,
    *,
    authorization: str | None = None,
) -> Any:
    _require_supabase()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.post(
            f"{SUPABASE_URL}/rest/v1/rpc/{name}",
            headers=_rpc_headers(authorization),
            json=payload or {},
        )
    if response.status_code >= 400:
        raise HTTPException(
            status_code=503,
            detail="Server control storage unavailable",
        )
    if not response.content:
        return None
    return response.json()


def _parse_expiry(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _resolve_entitlement(
    billing: dict[str, Any],
    override: dict[str, Any] | None,
) -> dict[str, Any]:
    base = {
        "premium": bool(billing.get("premium", False)),
        "plan": billing.get("plan"),
        "source": billing.get("source") or "billing",
        "expiresAt": billing.get("expiresAt"),
        "renewsAt": billing.get("renewsAt"),
        "updatedAt": billing.get("updatedAt"),
    }
    if override is None or override.get("premium_override") is None:
        return base

    premium = bool(override.get("premium_override"))
    expiry = _parse_expiry(override.get("premium_expires_at"))
    if premium and expiry is not None and expiry <= datetime.now(timezone.utc):
        # Expired complimentary access must not revoke an independently paid plan.
        return base

    return {
        "premium": premium,
        "plan": override.get("premium_plan") or billing.get("plan"),
        "source": override.get("premium_source") or "manual",
        "expiresAt": override.get("premium_expires_at"),
        "renewsAt": None,
        "updatedAt": override.get("updated_at"),
    }


async def _remote_config() -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    remote = await _rpc("orb_remote_config")
    if isinstance(remote, dict):
        for key in DEFAULT_CONFIG:
            if key in remote:
                config[key] = remote[key]

    try:
        config["refreshIntervalSeconds"] = max(
            30,
            min(900, int(config.get("refreshIntervalSeconds", 60))),
        )
    except (TypeError, ValueError):
        config["refreshIntervalSeconds"] = 60

    for key in (
        "automix25Enabled",
        "orbSwitchEnabled",
        "premiumCardEnabled",
        "roomsEnabled",
        "losslessMobileEnabled",
    ):
        config[key] = bool(config.get(key, DEFAULT_CONFIG[key]))

    return config


@router.get("/health")
async def server_control_health():
    return {
        "ok": True,
        "supabaseConfigured": bool(SUPABASE_URL and SUPABASE_KEY),
        "schemaVersion": 1,
    }


BOOTSTRAP_BUDGET_SECONDS = 18.0


@router.get("/bootstrap")
async def bootstrap(authorization: str | None = Header(default=None)):
    try:
        async with asyncio.timeout(BOOTSTRAP_BUDGET_SECONDS):
            identity = await _verified_identity(authorization, allow_local=True)
            # Each RPC derives its account from this same verified JWT. Parallel
            # reads avoid stacking several 15-second timeouts before showing the sheet.
            results = await asyncio.gather(
                _rpc("orb_sync_account_hash", {
                    "p_account_hash": hashlib.sha256(identity["email"].encode("utf-8")).hexdigest(),
                }, authorization=authorization),
                _rpc("orb_my_entitlement", authorization=authorization),
                _remote_config(),
                # Known account links still receive provider verification. A broad
                # legacy payer-email search cannot block every app bootstrap.
                subscription_for_identity(identity, authorization, allow_legacy_recovery=False),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            _, override, config, subscription = results
            if override is not None and not isinstance(override, dict):
                raise HTTPException(503, detail="Invalid entitlement response")
            billing = {
                "premium": subscription["premium"],
                "plan": subscription.get("premiumPlan"),
                "updatedAt": subscription.get("updatedAt"),
                "renewsAt": subscription.get("nextRenewalAt"),
                "source": "courtesy" if subscription.get("premiumSource")=="courtesy" else "billing",
                "expiresAt": subscription.get("premiumExpiresAt") if subscription.get("provider")=="asaas" or subscription.get("premiumSource")=="courtesy" else None,
            }
            return {
                "schemaVersion": 1,
                "userId": identity["id"],
                "entitlement": _resolve_entitlement(billing, override),
                "config": config,
                "serverTime": _now(),
            }
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(503, detail={"code": "CONTROL_BOOTSTRAP_UNAVAILABLE"}) from exc


# Paired Windows clients have opaque device tokens rather than Android JWTs.
# Validate the token through orb-web, then reuse the account-owned billing state
# and the same override resolver as Android. Never accept a client user ID.
async def _desktop_context(token: str) -> dict[str, Any]:
    import re
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(401, detail="Invalid Orb device session")
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.get(
            f"{SUPABASE_URL}/functions/v1/orb-web/premium-context",
            headers={"X-Orb-Session": token, "Accept": "application/json"},
        )
    if response.status_code == 401:
        raise HTTPException(401, detail="Orb device session expired")
    if response.status_code != 200:
        raise HTTPException(503, detail="Desktop entitlement context unavailable")
    data = response.json()
    import uuid
    try:
        uuid.UUID(data["userId"])
        if type(data["developer"]) is not bool or not isinstance(data["links"], list):
            raise ValueError("invalid context")
        if data["override"] is not None and not isinstance(data["override"], dict):
            raise ValueError("invalid override")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(503, detail="Invalid desktop entitlement context") from exc
    return data


async def _desktop_verified_paid_plan(user_id: str, links: list[dict[str, Any]]) -> str | None:
    """Recover paid access from immutable account links without writing billing rows.

    The provider must independently confirm the signed Orb reference, product,
    subscription status and recurring plan. No browser-reported status is trusted.
    """
    import math
    if not links:
        return None
    if not billing_api.MP_ACCESS_TOKEN:
        raise HTTPException(503, detail="Billing verification unavailable")
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for link in links[:10]:
            if not isinstance(link, dict):
                continue
            ref = str(link.get("checkout_ref") or "")
            provider_id = str(link.get("provider_subscription_id") or "")
            plan = link.get("plan")
            if billing_api._orb_signed_ref_owner(ref) != user_id or not provider_id or plan not in ("monthly", "yearly"):
                continue
            response = await client.get(
                f"{billing_api.MP_API}/preapproval/{provider_id}",
                headers={"Authorization": f"Bearer {billing_api.MP_ACCESS_TOKEN}"},
            )
            if response.status_code != 200:
                raise HTTPException(503, detail="Billing verification unavailable")
            payment = response.json()
            if not isinstance(payment, dict):
                continue
            if (str(payment.get("id") or "") != provider_id
                    or str(payment.get("external_reference") or "") != ref
                    or str(payment.get("reason") or "").strip() != "Orb Premium"
                    or payment.get("status") != "authorized"):
                continue
            terms = payment.get("auto_recurring") or {}
            if not isinstance(terms, dict):
                continue
            if (terms.get("currency_id") != "BRL" or terms.get("frequency_type") != "months"
                    or terms.get("frequency") != (1 if plan == "monthly" else 12)):
                continue
            try:
                amount = float(terms.get("transaction_amount"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(amount) and amount > 0:
                return plan
    return None


async def _desktop_entitlement(context: dict[str, Any]) -> dict[str, Any]:
    uid = context["userId"]
    override = context["override"]
    # Explicit unexpired grants (including complimentary) and revocations take
    # precedence exactly as in the Android resolver; expired grants do not
    # revoke a separately paid subscription.
    if override is not None and override.get("premium_override") is not None:
        expiry = _parse_expiry(override.get("premium_expires_at"))
        if override["premium_override"] is False or expiry is None or expiry > datetime.now(timezone.utc):
            return _resolve_entitlement({"premium": False}, override)
    identity = {"id": uid, "developer": context["developer"], "email": ""}
    subscription = billing_api._subscription_state(identity)
    if not subscription["premium"]:
        await billing_api._reconcile_mp_account(identity)
        subscription = billing_api._subscription_state(identity)
    if not subscription["premium"]:
        plan = await _desktop_verified_paid_plan(uid, context["links"])
        if plan:
            subscription = {"premium": True, "premiumPlan": plan}
    return _resolve_entitlement({
        "premium": subscription["premium"],
        "plan": subscription.get("premiumPlan"),
        "updatedAt": subscription.get("updatedAt"),
        "renewsAt": subscription.get("nextRenewalAt"),
    }, override)


@router.get("/desktop-entitlement")
async def desktop_entitlement(x_orb_session: str | None = Header(default=None)):
    try:
        async with asyncio.timeout(BOOTSTRAP_BUDGET_SECONDS):
            context = await _desktop_context(x_orb_session or "")
            entitlement = await _desktop_entitlement(context)
            return {"userId": context["userId"], "entitlement": entitlement, "serverTime": _now()}
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(503, detail={"code": "DESKTOP_ENTITLEMENT_UNAVAILABLE"}) from exc
