import unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class LegacyCutoverGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_legacy_checkout_blocked(self):
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b.httpx,"AsyncClient") as client:
            with self.assertRaises(HTTPException) as exc:
                await b.create_mercado_pago_checkout(None)
            self.assertEqual(exc.exception.status_code,409)
            self.assertEqual(exc.exception.detail["code"],"USE_ASAAS_CHECKOUT")
            client.assert_not_called()

    async def test_authenticated_legacy_checkout_blocked(self):
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b,"_verified_courtesy_entitlement",AsyncMock()) as courtesy:
            with self.assertRaises(HTTPException) as exc:
                await b._checkout_for_identity(None,{},None)
            self.assertEqual(exc.exception.status_code,409)
            self.assertEqual(exc.exception.detail["code"],"USE_ASAAS_CHECKOUT")
            courtesy.assert_not_awaited()

    async def test_cutover_remains_disabled(self):
        self.assertFalse(b._asaas_sales_enabled())
