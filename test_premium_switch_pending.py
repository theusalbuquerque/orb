import unittest
from datetime import date
from unittest.mock import AsyncMock
from premium_switch_pending import inspect_pending_charges

class PendingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row={"id":"p1","subscription":"s1","customer":"c1","dueDate":"2026-12-01","status":"CONFIRMED"}
        self.read=AsyncMock(return_value={"data":[self.row],"hasMore":False})
    async def inspect(self):
        return await inspect_pending_charges(self.read,"s1","c1",date(2027,1,1))
    async def test_paid_history(self):
        self.assertTrue((await self.inspect())["verified"])
    async def test_pending_and_future_paid(self):
        for row in [{**self.row,"status":"PENDING"},{**self.row,"dueDate":"2027-01-01"}]:
            self.read.return_value={"data":[row],"hasMore":False}
            self.assertFalse((await self.inspect())["verified"])
    async def test_pagination(self):
        self.read.side_effect=[{"data":[self.row],"hasMore":True},{"data":[{**self.row,"id":"p2","status":"OVERDUE"}],"hasMore":False}]
        self.assertFalse((await self.inspect())["verified"])
        self.read.assert_awaited_with("s1",1,100)
    async def test_wrong_link(self):
        self.row["customer"]="other"
        self.assertEqual((await self.inspect())["reason"],"PAYMENT_LINK_MISMATCH")
    async def test_duplicate(self):
        self.read.return_value={"data":[self.row,self.row],"hasMore":False}
        self.assertFalse((await self.inspect())["verified"])
    async def test_unknown_page(self):
        self.read.return_value={"data":[]}
        self.assertFalse((await self.inspect())["verified"])
