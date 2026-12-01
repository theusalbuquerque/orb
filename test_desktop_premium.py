"""Paired desktop Premium tests; no production accounts or payment calls."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import server_control as control
from fastapi import HTTPException

UID = "123e4567-e89b-12d3-a456-426614174000"

def context(override=None, developer=False, links=None):
    return {"userId": UID, "developer": developer, "override": override, "links": links or []}

class DesktopPremiumTest(unittest.IsolatedAsyncioTestCase):
    async def test_courtesy_and_revocation(self):
        for status in (True, False):
            result = await control._desktop_entitlement(context({"premium_override": status, "premium_source": "courtesy", "premium_expires_at": "2099-01-01T00:00:00Z"}))
            self.assertIs(result["premium"], status)

    async def test_expired_courtesy_does_not_revoke_paid(self):
        with patch.object(control.billing_api, "_subscription_state", return_value={"premium": True, "premiumPlan": "monthly"}):
            result = await control._desktop_entitlement(context({"premium_override": True, "premium_expires_at": "2000-01-01T00:00:00Z"}))
        self.assertTrue(result["premium"])

    async def test_free_and_linked_paid(self):
        for plan in (None, "yearly"):
            with patch.object(control.billing_api, "_subscription_state", return_value={"premium": False}), patch.object(control.billing_api, "_reconcile_mp_account", new_callable=AsyncMock), patch.object(control, "_desktop_verified_paid_plan", new_callable=AsyncMock, return_value=plan):
                result = await control._desktop_entitlement(context())
            self.assertIs(result["premium"], plan is not None)

    async def test_developer_uses_account_state(self):
        with patch.object(control.billing_api, "_subscription_state", return_value={"premium": True}) as state:
            self.assertTrue((await control._desktop_entitlement(context(developer=True)))["premium"])
            self.assertTrue(state.call_args.args[0]["developer"])

    async def test_invalid_pair_token(self):
        with self.assertRaises(HTTPException) as error:
            await control._desktop_context("bad-token")
        self.assertEqual(error.exception.status_code, 401)

if __name__ == "__main__":
    unittest.main()
