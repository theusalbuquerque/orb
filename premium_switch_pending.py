"""Conservative assessment of old subscription charges; no mutations."""
from datetime import date

async def inspect_pending_charges(read_page, contract_id, customer_id, cutoff):
    if not contract_id or not customer_id or type(cutoff) is not date:
        raise ValueError("invalid trusted contract context")
    seen=set()
    blockers=[]
    offset=0
    for _ in range(100):
        page=await read_page(contract_id,offset,100)
        if not isinstance(page,dict) or type(page.get("hasMore")) is not bool or not isinstance(page.get("data"),list):
            return {"verified":False,"reason":"INVALID_PAGE"}
        rows=page["data"]
        if len(rows)>100 or (page["hasMore"] and not rows):
            return {"verified":False,"reason":"INVALID_PAGINATION"}
        for p in rows:
            if not isinstance(p,dict) or p.get("subscription")!=contract_id or p.get("customer")!=customer_id:
                return {"verified":False,"reason":"PAYMENT_LINK_MISMATCH"}
            pid=p.get("id")
            if not isinstance(pid,str) or not pid or pid in seen:
                return {"verified":False,"reason":"PAYMENT_ID_CONFLICT"}
            seen.add(pid)
            try:
                due=date.fromisoformat(p["dueDate"])
            except (KeyError,TypeError,ValueError):
                return {"verified":False,"reason":"INVALID_DUE_DATE"}
            if p.get("deleted") is True:
                continue
            status=p.get("status")
            if status not in ("CONFIRMED","RECEIVED","REFUNDED","RECEIVED_IN_CASH") or (due>=cutoff and status!="REFUNDED"):
                blockers.append(pid)
        if not page["hasMore"]:
            return {"verified":not blockers,"reason":"CLEAR" if not blockers else "CHARGES_REQUIRE_REVIEW","blockerCount":len(blockers),"checkedCount":len(seen)}
        offset+=len(rows)
    return {"verified":False,"reason":"PAGE_LIMIT"}
