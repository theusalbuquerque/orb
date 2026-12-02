import asyncio,unittest,uuid
from datetime import datetime,timezone
from unittest.mock import AsyncMock,patch
import httpx
from fastapi import HTTPException
import billing_api as b

class ProductionCheckout(unittest.TestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.intent=str(uuid.uuid4())
        self.identity={"id":self.actor,"email":"test@example.invalid","developer":False}
    def test_all_catalogs_and_callback(self):
        for plan,cents in (("individual",697),("duo",1197),("family",2897)):
            p=b._asaas_checkout_payload(self.intent,plan)
            self.assertEqual(round(p["items"][0]["value"]*100),cents)
            self.assertEqual(p["externalReference"],self.intent)
            self.assertEqual(p["subscription"]["cycle"],"MONTHLY")
            self.assertEqual(p["chargeTypes"],["RECURRENT"])
            self.assertIn("/return/asaas-production",p["callback"]["successUrl"])
    def test_gate(self):
        with patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(b._create_production_checkout(self.identity,"Bearer test","duo"))
            self.assertEqual(ctx.exception.detail["code"],"ASAAS_SALES_DISABLED")
            rpc.assert_not_awaited()
    def test_conflict_blocks(self):
        raw={"hasMembership":False,"hasCourtesy":False,"legacyLinks":[{"providerId":"legacy"}]}
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=raw)),patch.object(b,"_verified_courtesy_entitlement",AsyncMock(return_value={"premium":False})),patch.object(b,"MP_ACCESS_TOKEN","test"):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(b._asaas_checkout_preflight(self.identity,"Bearer test"))
            self.assertEqual(ctx.exception.detail["code"],"LEGACY_CONTRACT_REVIEW_REQUIRED")
    def test_created_only_after_persistent_link(self):
        reservation={"id":self.intent,"amountCents":1197,"created":True}
        bound={"id":self.intent,"checkoutId":"chk_1","state":"created"}
        rpc=AsyncMock(side_effect=[reservation,bound])
        client=AsyncMock();client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={"id":"chk_1"},request=httpx.Request("POST","https://api.asaas.com/v3/checkouts"))
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_checkout_preflight",AsyncMock()),patch.object(b,"_billing_rpc",rpc),patch.object(b.httpx,"AsyncClient",return_value=client):
            r=asyncio.run(b._create_production_checkout(self.identity,"Bearer test","duo"))
        self.assertEqual(r["checkoutUrl"],"https://asaas.com/checkoutSession/show?id=chk_1")
        self.assertEqual(r["checkoutRef"],self.intent)
        self.assertEqual(rpc.call_args.args[0],"orb_premium_v2_bind_checkout")
        self.assertEqual(client.post.await_count,1)
    def test_reserved_retry_never_posts(self):
        rpc=AsyncMock(return_value={"id":self.intent,"amountCents":1197,"created":False,"state":"reserved"})
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_checkout_preflight",AsyncMock()),patch.object(b,"_billing_rpc",rpc),patch.object(b.httpx,"AsyncClient") as client:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(b._create_production_checkout(self.identity,"Bearer test","duo"))
            self.assertEqual(ctx.exception.detail["code"],"ASAAS_CHECKOUT_REVIEW_REQUIRED")
            client.assert_not_called()
    def test_bound_retry_reuses(self):
        rpc=AsyncMock(return_value={"id":self.intent,"amountCents":1197,"created":False,"state":"created","checkoutId":"chk_1","createdAt":datetime.now(timezone.utc).isoformat()})
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_checkout_preflight",AsyncMock()),patch.object(b,"_billing_rpc",rpc),patch.object(b.httpx,"AsyncClient") as client:
            r=asyncio.run(b._create_production_checkout(self.identity,"Bearer test","duo"))
            client.assert_not_called()
            self.assertEqual(r["checkoutRef"],self.intent)
