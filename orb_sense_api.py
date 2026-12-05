"""Experimental Orb Sense ACRCloud proxy. Mount in the CURRENT Orb FastAPI app.
No credentials in the Android application; no raw sample persisted by this module.
"""
import asyncio
import logging
import base64
import hashlib
import hmac
import io
import os
import re
import time
import uuid
import wave

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api/sense", tags=["orb-sense"])
MAX_BYTES = 44 + 16000 * 2 * 8
_logger = logging.getLogger("uvicorn.error.orb_sense")


def acr_credentials():
    host = os.getenv("ACRCLOUD_HOST", "").strip().lower()
    key = os.getenv("ACRCLOUD_ACCESS_KEY", "").strip()
    secret = os.getenv("ACRCLOUD_ACCESS_SECRET", "").strip()
    # Prevent misconfigured host URLs, userinfo, redirects, or non-ACR domains.
    if not re.fullmatch(r"identify-[a-z0-9-]+\.acrcloud\.com", host) or not key or not secret:
        return None
    return host, key, secret


def audio_enabled():
    return os.getenv("ORB_SENSE_ENABLE_AUDIO_BETA", "").lower() == "true"


def owner_only():
    # Fail closed: only an explicit false opens this experimental pilot to other Premium accounts.
    return os.getenv("ORB_SENSE_BETA_OWNER_ONLY", "true").lower() != "false"


def configuration():
    return acr_credentials() if audio_enabled() else None


# SHA-256 of the confirmed developer account's immutable UUID. No secret key.
_OWNER_SUB_HASH = "255dd8ade57c59161eb7e7fb4d4597f674fa819bd6b88bbc80ea81ddeb89ecc0"
_PROJECT_ISSUER = "https://twhmhdqmbvogezofvfqg.supabase.co/auth/v1"
_JWKS_TTL = 600.0  # hard limit from last successful HTTPS refresh
_jwks = {}
_jwks_until = 0.0
_jwks_next_attempt = 0.0
_jwks_last_attempt = -30.0
_jwks_lock = asyncio.Lock()


def is_pilot_owner(account: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(account.encode()).hexdigest(), _OWNER_SUB_HASH)


async def _refresh_signing_keys(*, unknown_kid: bool = False):
    """Refresh proactively; retain the last successful set only within its hard TTL."""
    global _jwks, _jwks_until, _jwks_next_attempt, _jwks_last_attempt
    async with _jwks_lock:
        now = time.monotonic()
        if now < _jwks_next_attempt and (not unknown_kid or now - _jwks_last_attempt < 30.0):
            return
        _jwks_last_attempt = now
        _jwks_next_attempt = now + 30.0
        try:
            async with asyncio.timeout(10.0):
                async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=5.0), follow_redirects=False) as client:
                    response = await client.get(_PROJECT_ISSUER + "/.well-known/jwks.json")
                    response.raise_for_status()
                    keys = response.json()["keys"]
                if not isinstance(keys, list) or len(keys) > 32:
                    raise ValueError("Invalid JWKS")
                fresh = {}
                for k in keys:
                    if not isinstance(k, dict):
                        raise ValueError("Invalid JWK")
                    if k.get("alg") != "ES256" or k.get("kty") != "EC" or k.get("crv") != "P-256":
                        continue
                    kid = k.get("kid")
                    if not isinstance(kid, str) or not kid or kid in fresh or "verify" not in k.get("key_ops", []):
                        raise ValueError("Invalid signing key")
                    fresh[kid] = jwt.PyJWK.from_dict(k, algorithm="ES256").key
            # Replace, never merge: keys removed by Supabase are no longer trusted.
            _jwks = fresh
            _jwks_until = time.monotonic() + _JWKS_TTL
            _jwks_next_attempt = time.monotonic() + 120.0
            _logger.info("Orb shared JWKS refreshed: keys=%d", len(fresh))
        except (TimeoutError, httpx.HTTPError, jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
            _logger.warning("Orb shared JWKS refresh failed: type=%s cache_valid=%s",
                            type(exc).__name__, time.monotonic() < _jwks_until)


async def _signing_key(kid: str):
    if time.monotonic() < _jwks_until:
        key = _jwks.get(kid)
        if key is not None:
            return key
        # Unknown kids can trigger a rate-limited rotation refresh.
        await _refresh_signing_keys(unknown_kid=True)
    else:
        await _refresh_signing_keys()
    if time.monotonic() >= _jwks_until:
        raise HTTPException(503, "Recognition signing keys unavailable")
    key = _jwks.get(kid)
    if key is None:
        raise HTTPException(401, "Unknown signing key; refresh session")
    return key


async def _refresh_jwks_loop():
    while True:
        # Billing and account reads also use this single trusted cache.
        await _refresh_signing_keys()
        await asyncio.sleep(30.0)


_jwks_task = None


@router.on_event("startup")
async def start_jwks_refresh():
    global _jwks_task
    _jwks_task = asyncio.create_task(_refresh_jwks_loop())


@router.on_event("shutdown")
async def stop_jwks_refresh():
    global _jwks_task
    if _jwks_task is not None:
        _jwks_task.cancel()
        try:
            await _jwks_task
        except asyncio.CancelledError:
            pass
        _jwks_task = None


async def verified_session_claims(bearer: str) -> dict | None:
    """Verify asymmetric Supabase access JWTs; legacy HS256 needs remote Auth.
    Never accept an unverified identity or a key after the cache hard expiry.
    """
    if not isinstance(bearer, str) or not re.fullmatch(r"(?i:Bearer) [A-Za-z0-9._-]{20,8192}", bearer):
        raise HTTPException(401, detail={"code": "BILLING_AUTH_INVALID_TOKEN"})
    token = bearer.split(" ", 1)[1]
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") == "HS256":
            return None
        kid = header.get("kid")
        if header.get("alg") != "ES256" or not isinstance(kid, str) or not kid or len(kid) > 128:
            raise HTTPException(401, detail={"code": "BILLING_AUTH_INVALID_TOKEN"})
        key = await _signing_key(kid)
        claims = jwt.decode(token, key, algorithms=["ES256"], audience="authenticated", issuer=_PROJECT_ISSUER,
                            options={"require": ["exp", "iat", "iss", "aud", "sub", "role", "session_id", "is_anonymous"]})
        if claims["role"] != "authenticated" or claims["is_anonymous"] is not False:
            raise HTTPException(403, detail={"code": "BILLING_AUTH_ACCOUNT_REQUIRED"})
        if type(claims["exp"]) is not int or type(claims["iat"]) is not int or claims["exp"] <= claims["iat"]:
            raise ValueError("Invalid token timestamps")
        claims["sub"] = str(uuid.UUID(claims["sub"]))
        uuid.UUID(claims["session_id"])
        return claims
    except (jwt.InvalidTokenError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(401, detail={"code": "BILLING_AUTH_INVALID_TOKEN"}) from None


async def verify_pilot_identity(bearer: str) -> str:
    claims = await verified_session_claims(bearer)
    if claims is None:
        from billing_api import _verified_identity
        identity = await _verified_identity(bearer)
        account = str(uuid.UUID(identity["id"]))
        if identity.get("developer") is not True:
            raise HTTPException(403, "Recognition pilot is restricted")
    else:
        account = claims["sub"]
    if not is_pilot_owner(account):
        raise HTTPException(403, "Recognition pilot is restricted")
    return account


async def premium_account(request: Request) -> str:
    # The app already gates Orb Lock. The paid proxy must independently
    # authenticate its caller; it must not run the whole app bootstrap.
    from billing_api import _verified_identity
    bearer = request.headers.get("Authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9._-]{20,8192}", bearer):
        raise HTTPException(401, "Authentication required")
    stage = "identity"
    try:
        async with asyncio.timeout(25.0):
            if owner_only():
                stage = "pilot_token"
                return await verify_pilot_identity(bearer)
            identity = await _verified_identity(bearer)
            account = str(uuid.UUID(identity["id"]))

            # Future public Premium mode still enforces the server entitlement.
            from billing_api import subscription_for_identity
            from server_control import _rpc, _resolve_entitlement
            stage = "entitlement"
            override = await _rpc("orb_my_entitlement", authorization=bearer)
            if override is not None and not isinstance(override, dict):
                raise ValueError("Invalid entitlement response")
            stage = "billing"
            subscription = await subscription_for_identity(
                identity, bearer, allow_legacy_recovery=False
            )
            billing = {
                "premium": subscription["premium"],
                "plan": subscription.get("premiumPlan"),
                "updatedAt": subscription.get("updatedAt"),
                "renewsAt": subscription.get("nextRenewalAt"),
            }
            if _resolve_entitlement(billing, override)["premium"] is not True:
                raise HTTPException(403, "Premium required")
            return account
    except HTTPException as exc:
        _logger.info("Orb Sense authorization: stage=%s status=%s", stage, exc.status_code)
        raise
    except (TimeoutError, httpx.HTTPError, jwt.PyJWTError, ValueError, TypeError, AttributeError, KeyError) as exc:
        _logger.warning("Orb Sense authorization unavailable: stage=%s type=%s", stage, type(exc).__name__)
        raise HTTPException(503, "Recognition authorization unavailable") from None


def validate_wav(sample: bytes):
    if not 44 < len(sample) <= MAX_BYTES:
        raise HTTPException(400, "Invalid sample size")
    try:
        with wave.open(io.BytesIO(sample), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, 16000, "NONE"):
                raise ValueError()
            frames = wav.getnframes()
            if not 16000 * 6 <= frames <= 16000 * 8 or len(wav.readframes(frames)) != frames * 2:
                raise ValueError()
    except (ValueError, wave.Error, EOFError):
        raise HTTPException(400, "Invalid PCM WAV") from None


async def read_sample(request: Request) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "audio/wav":
        raise HTTPException(415, "Expected audio/wav")
    result = bytearray()
    async for chunk in request.stream():
        if len(result) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "Sample too large")
        result.extend(chunk)
    sample = bytes(result)
    validate_wav(sample)
    return sample


def quota_credentials():
    key = (os.getenv("ORB_SENSE_SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_SECRET_KEY") or "").strip()
    if not key:
        return None
    url = (os.getenv("ORB_SUPABASE_URL") or os.getenv("SUPABASE_URL") or "https://twhmhdqmbvogezofvfqg.supabase.co").rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co", url):
        return None
    headers = {"apikey": key, "Accept": "application/json"}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return url, headers


async def quota_rpc(client, function, payload):
    credentials = quota_credentials()
    if not credentials:
        raise HTTPException(503, "Quota storage not configured")
    url, headers = credentials
    try:
        result = await client.post(f"{url}/rest/v1/rpc/{function}", headers=headers, json=payload)
        result.raise_for_status()
        value = result.json()
        if type(value) is not bool:
            raise ValueError("Invalid quota response")
        return value
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        _logger.warning("Orb Sense quota unavailable: rpc=%s type=%s", function, type(exc).__name__)
        raise HTTPException(503, "Recognition quota unavailable") from None


async def reserve_quota(client, account):
    try:
        per_user = min(200, max(1, int(os.getenv("ORB_SENSE_DAILY_PER_USER", "30"))))
        global_limit = min(10000, max(1, int(os.getenv("ORB_SENSE_DAILY_GLOBAL", "300"))))
    except ValueError:
        raise HTTPException(503, "Invalid recognition quota limits") from None
    if not await quota_rpc(client, "orb_sense_reserve_quota", {
        "p_account_id": account, "p_user_limit": per_user, "p_global_limit": global_limit,
    }):
        raise HTTPException(429, "Recognition quota reached")


def signature(key: str, secret: str, timestamp: str) -> str:
    payload = "\n".join(("POST", "/v1/identify", key, "audio", "1", timestamp))
    return base64.b64encode(hmac.new(secret.encode(), payload.encode(), hashlib.sha1).digest()).decode()


def _sense_timing(item, sample_duration_ms):
    # Optional provider metadata; align the match to the start of the sample.
    def millis(key):
        value = item.get(key)
        if type(value) is int:
            return value
        if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
            return int(value)
        return None

    duration = millis("duration_ms")
    if duration is None or not 0 < duration <= 86_400_000:
        return {}
    result = {"durationMs": duration}
    for db_key, sample_key in (("db_begin_time_offset_ms", "sample_begin_time_offset_ms"),
                               ("db_end_time_offset_ms", "sample_end_time_offset_ms")):
        db, pos = millis(db_key), millis(sample_key)
        if db is not None and pos is not None and 0 <= db <= duration and 0 <= pos <= sample_duration_ms:
            result["sampleStartPositionMs"] = db - pos
            return result
    offset = millis("play_offset_ms")
    if offset is not None and 0 <= offset <= duration:
        result["sampleStartPositionMs"] = offset - sample_duration_ms
    return result


def parse_match(data: dict, sample_duration_ms: int = 8000):
    code = data.get("status", {}).get("code")
    if type(code) is not int:
        raise ValueError("Invalid recognition status")
    if code == 1001:
        return None
    if code != 0:
        _logger.warning("Orb Sense ACRCloud rejected: provider_code=%d", code)
        if code in (3003, 3015):
            raise HTTPException(429, {"code": "ACR_LIMIT", "providerCode": code})
        raise HTTPException(502, {"code": "ACR_PROVIDER_ERROR", "providerCode": code})
    # Compare all candidates; the first provider entry is not necessarily the
    # exact recording. Different vocal versions can share instrumental landmarks.
    candidates = []
    for item in data.get("metadata", {}).get("music", []):
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        artists = item.get("artists") or []
        artist = ", ".join(a["name"].strip() for a in artists if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip())
        score = item.get("score")
        if type(score) not in (int, float) or not 0 <= score <= 100:
            continue
        if not isinstance(title, str) or not title.strip() or not artist:
            continue
        acrid = str(item.get("acrid") or "")[:128]
        external = item.get("external_ids")
        isrc = str(external.get("isrc") or "").strip().upper() if isinstance(external, dict) else ""
        identity = (title.strip().casefold(), artist.casefold(), isrc or acrid)
        track = {"title": title.strip()[:240], "artist": artist[:240], "acrId": acrid, "confidence": int(score), "source": "acrcloud", **_sense_timing(item, sample_duration_ms)}
        if isrc:
            track["isrc"] = isrc[:32]
        album = item.get("album")
        if isinstance(album, dict) and isinstance(album.get("name"), str):
            track["album"] = album["name"][:240]
        candidates.append((float(score), identity, track))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    if not candidates or candidates[0][0] < 90:
        return None
    best_score, best_identity, best_track = candidates[0]
    # A near tie between distinct recording identities must not seed a cache.
    if any(best_score - score < 10 and identity != best_identity
           for score, identity, _ in candidates[1:]):
        return None
    return best_track


_quota_startup_ok = False


@router.on_event("startup")
async def check_quota_on_startup():
    global _quota_startup_ok
    _quota_startup_ok = False
    if quota_credentials() is None:
        return
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False) as client:
            _quota_startup_ok = await quota_rpc(client, "orb_sense_quota_health", {})
    except HTTPException:
        # The rest of Orb must still start. Recognition itself fails closed.
        return


@router.get("/health")
async def sense_health():
    return {
        "ok": True,
        "audioBetaEnabled": audio_enabled(),
        "ownerOnly": owner_only(),
        "authorizationMode": "signed_token_owner_pilot" if owner_only() else "scoped_premium",
        "statusMode": "configuration_only",
        "bootstrapRequired": False,
        "recognitionRevision": "jwks-proactive-v1",
        "signingKeysReady": bool(_jwks) and time.monotonic() < _jwks_until,
        "acrCredentialsConfigured": acr_credentials() is not None,
        "quotaBackend": "supabase",
        "quotaCredentialsConfigured": quota_credentials() is not None,
        "quotaStartupVerified": _quota_startup_ok,
    }


@router.get("/status")
async def sense_status():
    # Public configuration readiness, equivalent to the existing public health
    # endpoint. Does not authorize uploads, consume quotas or call ACRCloud.
    # Every identify request must still authenticate and reserve quota.
    configured = configuration() is not None and quota_credentials() is not None
    return {"configured": configured, "mode": "audio_beta"}


@router.post("/identify")
async def identify(request: Request):
    config = configuration()
    if not config:
        raise HTTPException(503, "Recognition not configured")
    host, key, secret = config
    async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
        account = await premium_account(request)
        sample = await read_sample(request)
        await reserve_quota(client, account)
        ts = str(int(time.time()))
        try:
            started = time.monotonic()
            res = await client.post(f"https://{host}/v1/identify", timeout=httpx.Timeout(20.0, connect=8.0, write=10.0, pool=5.0), data={
                "access_key": key, "sample_bytes": str(len(sample)), "timestamp": ts,
                "signature": signature(key, secret, ts), "data_type": "audio", "signature_version": "1",
            }, files={"sample": ("sense.wav", sample, "audio/wav")})
            res.raise_for_status()
            payload = res.json()
            with wave.open(io.BytesIO(sample), "rb") as timing_wav:
                sample_duration_ms = timing_wav.getnframes() * 1000 // timing_wav.getframerate()
            track = parse_match(payload, sample_duration_ms)
            provider_code = payload["status"]["code"]
            outcome = "match" if track is not None else ("no_match" if provider_code == 1001 else "below_confidence")
            _logger.info("Orb Sense ACRCloud result: outcome=%s provider_code=%d elapsed_ms=%d",
                         outcome, provider_code, int((time.monotonic() - started) * 1000))
        except HTTPException:
            raise
        except httpx.HTTPStatusError as exc:
            _logger.warning("Orb Sense ACRCloud HTTP failure: status=%d", exc.response.status_code)
            if exc.response.status_code == 429:
                raise HTTPException(429, {"code": "ACR_LIMIT"}) from None
            raise HTTPException(502, {"code": "ACR_HTTP_ERROR"}) from None
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError) as exc:
            _logger.warning("Orb Sense ACRCloud failure: type=%s", type(exc).__name__)
            raise HTTPException(502, {"code": "ACR_UNAVAILABLE"}) from None
        # Old clients and non-participants keep the previous behavior.
        if track is not None and global_enabled() and request.headers.get("X-Orb-Sense-Global") == "1":
            try:
                await _global_remember_acr(client, account, track, sample)
            except Exception as exc:
                # Learning is best effort; do not break ordinary recognition.
                _logger.warning("Orb Sense candidate unavailable: type=%s", type(exc).__name__)
        return {"track": track, "outcome": outcome}

# Orb Sense Global v1: only independently computed landmarks, never PCM at rest.
GLOBAL_POINTS_MAX = 20_000
GLOBAL_BODY_MAX = 400_000
GLOBAL_REVISION = "sense-global-v1"

def global_enabled():
    return os.getenv("ORB_SENSE_GLOBAL_ENABLED", "true").lower() == "true"

def global_learning_enabled():
    # The candidate review queue may retain independently computed hashes;
    # publication requires a separate explicit database-owner decision.
    return os.getenv("ORB_SENSE_GLOBAL_CANDIDATES", "true").lower() == "true"

def _global_points(value):
    if not isinstance(value, list) or len(value) > GLOBAL_POINTS_MAX:
        raise HTTPException(400, "Invalid fingerprint points")
    points = []
    for pair in value:
        if (not isinstance(pair, list) or len(pair) != 2
                or type(pair[0]) is not int or type(pair[1]) is not int
                or not 0 <= pair[0] <= 0xFFFFF or not 0 <= pair[1] <= 255
                or pair[0] & 15 not in (4, 8, 12)):
            raise HTTPException(400, "Invalid fingerprint point")
        points.append(pair)
    return points

def _capture_fingerprint(wav_bytes):
    # Same version-1 FFT, Hann window, five bands and temporal pairs as Android.
    # Recompute from the actual provider-identified sample; client metadata
    # alone is never accepted as evidence for a global reference.
    import numpy as np
    with wave.open(io.BytesIO(wav_bytes), "rb") as src:
        pcm = np.frombuffer(src.readframes(src.getnframes()), dtype="<i2").astype(np.float64)
    n, hop = 1024, 512
    if pcm.size < n * 4:
        return []
    windows = np.lib.stride_tricks.sliding_window_view(pcm, n)[::hop]
    spectrum = np.abs(np.fft.rfft(windows * np.hanning(n), axis=1)) ** 2
    bins = (8, 20, 42, 85, 170, 321)
    peaks = []
    for row in spectrum:
        maximum = float(np.max(row[8:321]))
        peak = []
        for a, b in zip(bins, bins[1:]):
            k = a + int(np.argmax(row[a:b]))
            if maximum > 1e6 and row[k] >= maximum * .008 and row[k] > row[k-1] and row[k] >= row[k+1]:
                peak.append(k // 2)
        peaks.append(peak)
    return [[(a << 12) | (b << 4) | dt, t]
            for t, left in enumerate(peaks) for dt in (4, 8, 12)
            if t + dt < len(peaks) for a in left for b in peaks[t+dt]]

async def _global_rpc(client, function, payload):
    credentials = quota_credentials()
    if not credentials:
        raise HTTPException(503, "Global recognition storage not configured")
    url, headers = credentials
    try:
        response = await client.post(f"{url}/rest/v1/rpc/{function}", headers=headers,
                                     json=payload, timeout=httpx.Timeout(9, connect=4))
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        _logger.warning("Orb Sense Global unavailable: rpc=%s type=%s", function, type(exc).__name__)
        raise HTTPException(503, "Global recognition storage unavailable") from None

async def _global_json(request, limit=GLOBAL_BODY_MAX):
    import json
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected application/json")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Request too large")
        data.extend(chunk)
    try:
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "Invalid JSON") from None

def _global_feedback_fields(value):
    verdict = value.get("correct")
    reason = value.get("reason")
    correction = value.get("correction")
    if (type(verdict) is not bool or (verdict and reason is not None)
            or (not verdict and reason not in ("song", "artist", "version", "metadata", "noise"))
            or (correction is not None and (not isinstance(correction, str) or len(correction) > 300))):
        raise HTTPException(400, "Invalid feedback")
    return verdict, reason, correction

async def _global_remember_acr(client, account, track, sample):
    points = None
    if global_learning_enabled():
        points = await asyncio.to_thread(_capture_fingerprint, sample)
        if len(points) > GLOBAL_POINTS_MAX:
            points = None
    event = await _global_rpc(client, "orb_sense_global_record", {
        "p_account": account, "p_track": track, "p_points": points, "p_source": "acrcloud",
    })
    if event:
        track["recognitionId"] = str(uuid.UUID(event))

@router.get("/global/health")
async def global_health():
    if not global_enabled():
        return {"ready": False, "revision": GLOBAL_REVISION}
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        result = await _global_rpc(client, "orb_sense_global_health", {})
    return {**result, "revision": GLOBAL_REVISION, "candidatesEnabled": global_learning_enabled(),
            "ownerOnly": owner_only()}

@router.post("/global/lookup")
async def global_lookup(request: Request):
    if not global_enabled():
        raise HTTPException(503, "Global recognition disabled")
    account = await premium_account(request)
    payload = await _global_json(request)
    if type(payload.get("format")) is not int or payload["format"] != 1:
        raise HTTPException(400, "Unsupported fingerprint version")
    points = _global_points(payload.get("points"))
    if len({p[0] for p in points}) < 80:
        return {"track": None}
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        return await _global_rpc(client, "orb_sense_global_lookup", {"p_account": account, "p_points": points})

@router.post("/global/feedback")
async def global_feedback(request: Request):
    if not global_enabled():
        raise HTTPException(503, "Global recognition disabled")
    account = await premium_account(request)
    payload = await _global_json(request, 4096)
    verdict, reason, correction = _global_feedback_fields(payload)
    try:
        event = str(uuid.UUID(payload["recognitionId"]))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(400, "Invalid recognition ID") from None
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        return await _global_rpc(client, "orb_sense_global_feedback", {
            "p_account": account, "p_event": event, "p_verdict": verdict,
            "p_reason": reason, "p_correction": correction,
        })

@router.post("/global/local-feedback")
async def global_local_feedback(request: Request):
    # Explicit user feedback from a local-only result. No acoustic data and
    # no promotion eligibility: the server cannot attest that local match.
    if not global_enabled():
        raise HTTPException(503, "Global recognition disabled")
    account = await premium_account(request)
    payload = await _global_json(request, 4096)
    verdict, reason, correction = _global_feedback_fields(payload)
    track = payload.get("track")
    if not isinstance(track, dict):
        raise HTTPException(400, "Invalid track")
    title, artist = track.get("title"), track.get("artist")
    if not isinstance(title, str) or not isinstance(artist, str) or not 0 < len(title.strip()) <= 240 or not 0 < len(artist.strip()) <= 240:
        raise HTTPException(400, "Invalid track")
    metadata = {"title": title.strip(), "artist": artist.strip()}
    client_event = track.get("clientEventId")
    if client_event is not None:
        try:
            metadata["clientEventId"] = str(uuid.UUID(client_event))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid client recognition ID") from None
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        event = await _global_rpc(client, "orb_sense_global_record", {
            "p_account": account, "p_track": metadata,
            "p_points": None, "p_source": "local",
        })
        if not event:
            raise HTTPException(429, "Feedback quota reached")
        result = await _global_rpc(client, "orb_sense_global_feedback", {
            "p_account": account, "p_event": event, "p_verdict": verdict,
            "p_reason": reason, "p_correction": correction,
        })
        return {**result, "recognitionId": event}

@router.post("/global/forget")
async def global_forget(request: Request):
    # Allow account data deletion even if the global feature is disabled.
    # Authenticated identity only; never accept a user ID from the body.
    bearer = request.headers.get("Authorization", "")
    from billing_api import _verified_identity
    identity = await _verified_identity(bearer)
    account = str(uuid.UUID(identity["id"]))
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        return {"deleted": await _global_rpc(client, "orb_sense_global_forget", {"p_account": account}) is True}
