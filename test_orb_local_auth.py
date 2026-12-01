from pathlib import Path
import asyncio, hashlib, time, unittest, uuid
from unittest.mock import AsyncMock, patch
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
import jwt
import billing_api as b
import orb_sense_api as a

class LocalAuth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key=ec.generate_private_key(ec.SECP256R1())
        self.uid=str(uuid.uuid4())
        self.email="owner@example.test"
        self.claims=dict(exp=int(time.time())+300,iat=int(time.time())-1,iss=a._PROJECT_ISSUER,
                         aud="authenticated",sub=self.uid,role="authenticated",session_id=str(uuid.uuid4()),
                         is_anonymous=False,email=self.email)
        self.ctx=patch.multiple(a,_jwks={"test":self.key.public_key()},_jwks_until=time.monotonic()+600,
                                _jwks_next_attempt=time.monotonic()+120,_jwks_last_attempt=time.monotonic())
        self.ctx.start(); self.addCleanup(self.ctx.stop)
        self.ctx2=patch.multiple(b,SUPABASE_URL=a._PROJECT_ISSUER.removesuffix("/auth/v1"),_identity_cache={},
                                 DEVELOPER_EMAIL_HASH=hashlib.sha256(self.email.encode()).hexdigest())
        self.ctx2.start();self.addCleanup(self.ctx2.stop)
        owner=patch.object(a,"_OWNER_SUB_HASH",hashlib.sha256(self.uid.encode()).hexdigest())
        owner.start();self.addCleanup(owner.stop)
    def token(self, **kwargs):
        return "Bearer "+jwt.encode({**self.claims,**kwargs},self.key,algorithm="ES256",headers={"kid":"test"})
    async def test_owner_local_no_remote(self):
        with patch.object(b,"_remote_verified_identity",AsyncMock(side_effect=AssertionError("remote called"))):
            self.assertTrue((await b._verified_identity(self.token(),allow_local=True))["developer"])
    async def test_bad_claims_rejected_without_remote(self):
        with patch.object(b,"_remote_verified_identity",AsyncMock(side_effect=AssertionError("remote called"))):
            for change in (dict(exp=int(time.time())-10),dict(iss="https://invalid.example/auth/v1"),dict(aud="anon"),dict(role="service_role"),dict(is_anonymous=True),dict(session_id="invalid")):
                with self.subTest(change=change):
                    with self.assertRaises(HTTPException) as e: await b._verified_identity(self.token(**change),allow_local=True)
                    self.assertIn(e.exception.status_code,(401,403))
    async def test_bad_signature_rejected(self):
        forged="Bearer "+jwt.encode(self.claims,ec.generate_private_key(ec.SECP256R1()),algorithm="ES256",headers={"kid":"test"})
        with patch.object(b,"_remote_verified_identity",AsyncMock(side_effect=AssertionError("remote called"))):
            with self.assertRaises(HTTPException) as e: await b._verified_identity(forged,allow_local=True)
            self.assertEqual(e.exception.status_code,401)
    async def test_owner_email_without_owner_uuid_not_authorized(self):
        remote=AsyncMock(return_value={"id":str(uuid.uuid4()),"email":self.email,"developer":False})
        with patch.object(b,"_remote_verified_identity",remote):
            identity=await b._verified_identity(self.token(sub=remote.return_value["id"]),allow_local=True)
            self.assertFalse(identity["developer"]);remote.assert_awaited_once()
    async def test_production_always_remote(self):
        remote=AsyncMock(return_value={"id":self.uid,"email":self.email,"developer":True})
        with patch.object(b,"_remote_verified_identity",remote):
            await b._verified_identity(self.token())
            remote.assert_awaited_once()
    async def test_cache_requires_valid_signed_token_and_previous_remote_confirmation(self):
        uid=str(uuid.uuid4())
        token=self.token(sub=uid,email="user@example.test")
        remote=AsyncMock(return_value={"id":uid,"email":"user@example.test","developer":False})
        with patch.object(b,"_remote_verified_identity",remote):
            await b._verified_identity(token,allow_local=True)
            await b._verified_identity(token,allow_local=True)
            remote.assert_awaited_once()
    async def test_expired_jwks_requires_remote(self):
        with patch.object(a,"_jwks_until",0),patch.object(a,"_refresh_signing_keys",AsyncMock()),patch.object(b,"_remote_verified_identity",AsyncMock(side_effect=HTTPException(503))):
            with self.assertRaises(HTTPException) as e: await b._verified_identity(self.token(),allow_local=True)
            self.assertEqual(e.exception.status_code,503)
    async def test_hs256_remote(self):
        token="Bearer "+jwt.encode(self.claims,"test-secret-that-is-not-a-real-key",algorithm="HS256")
        with patch.object(b,"_remote_verified_identity",AsyncMock(return_value={"id":self.uid,"email":self.email,"developer":True})) as r:
            await b._verified_identity(token,allow_local=True);r.assert_awaited_once()
if __name__=="__main__": unittest.main()
