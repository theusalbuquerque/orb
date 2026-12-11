import unittest, os, hmac, hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from mp_shared_checkout import CheckoutReview
from mp_shared_runtime import Runtime, ENABLE_KEY, ENABLE_VALUE
from test_mp_shared_checkout import ACTOR, SID, REF, owner_of, receipt

class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rpc=AsyncMock(return_value={"hasCourtesy":False,"legacyLinks":[]})
        self.identity=AsyncMock(return_value={"id":ACTOR,"email":"fixture@example.com","developer":False})
        self.rows=[]
        self.runtime=Runtime(rpc=self.rpc,owner_of=owner_of,activation_identity=self.identity,
            account_rows=lambda _:self.rows,token="fixture-only",webhook_secret="fixture-only")
        self.item=receipt()[0]
        self.runtime.mp_get=AsyncMock(return_value={"results":[{"id":SID,"external_reference":REF,
            "reason":"Orb Premium Duo"}],"paging":{"total":1}})
    async def test_disabled_does_not_read_or_enqueue(self):
        with patch.dict(os.environ,{ENABLE_KEY:""},clear=False):
            self.assertFalse(await self.runtime.accept(None,{"type":"payment"}))
            await self.runtime.start()
            self.assertIsNone(self.runtime.task)
            self.rpc.assert_not_awaited()
    async def test_enabled_canonical_notification_is_queued(self):
        rid="fixture-request";ts="1796930000";pid="123"
        sig=hmac.new(b"fixture-only",f"id:{pid};request-id:{rid};ts:{ts};".encode(),hashlib.sha256).hexdigest()
        request=SimpleNamespace(query_params={"data.id":pid},headers={"x-signature":f"ts={ts},v1={sig}","x-request-id":rid})
        with patch.dict(os.environ,{ENABLE_KEY:ENABLE_VALUE}):
            self.rpc.return_value=True
            self.assertTrue(await self.runtime.accept(request,{"type":"payment","data":{"id":pid}}))
            self.rpc.assert_awaited_once_with("orb_mp_v2_enqueue",{"p_topic":"payment","p_resource":pid})
    async def test_legacy_notification_without_canonical_id_preserved(self):
        with patch.dict(os.environ,{ENABLE_KEY:ENABLE_VALUE}):
            self.assertFalse(await self.runtime.accept(SimpleNamespace(query_params={}),{"type":"payment"}))
            self.rpc.assert_not_awaited()
    async def test_own_exact_contract_exempt_from_conflict(self):
        self.rpc.side_effect=lambda name,args: [] if name=="orb_mp_v2_unpaid_switch_history" else {"hasCourtesy":False,"legacyLinks":[]}
        await self.runtime.legacy_preflight(self.item)
        self.runtime.mp_get.assert_awaited_once()
    async def test_other_orb_contract_blocks_activation(self):
        self.rpc.side_effect=lambda name,args: [] if name=="orb_mp_v2_unpaid_switch_history" else {"hasCourtesy":False,"legacyLinks":[]}
        self.runtime.mp_get.return_value={"results":[{"id":"other_contract","reason":"Orb Premium Individual"}],"paging":{"total":1}}
        with self.assertRaises(CheckoutReview):await self.runtime.legacy_preflight(self.item)
    async def test_own_contract_wrong_reference_blocks(self):
        self.rpc.side_effect=lambda name,args: [] if name=="orb_mp_v2_unpaid_switch_history" else {"hasCourtesy":False,"legacyLinks":[]}
        self.runtime.mp_get.return_value={"results":[{"id":SID,"external_reference":"wrong","reason":"Orb Premium Duo"}],"paging":{"total":1}}
        with self.assertRaises(CheckoutReview):await self.runtime.legacy_preflight(self.item)
    async def test_courtesy_or_legacy_links_block(self):
        for snapshot in ({"hasCourtesy":True,"legacyLinks":[]},{"hasCourtesy":False,"legacyLinks":[{}]}):
            self.rpc.return_value=snapshot
            with self.assertRaises(CheckoutReview):await self.runtime.legacy_preflight(self.item)
        self.runtime.mp_get.assert_not_awaited()
    async def test_incomplete_legacy_scan_blocks(self):
        self.rpc.side_effect=lambda name,args: [] if name=="orb_mp_v2_unpaid_switch_history" else {"hasCourtesy":False,"legacyLinks":[]}
        self.runtime.mp_get.return_value={"results":[],"paging":{"total":1}}
        with self.assertRaises(CheckoutReview):await self.runtime.legacy_preflight(self.item)
if __name__=="__main__":unittest.main()
