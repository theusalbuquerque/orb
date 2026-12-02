"""In-memory stand-in for the durable RPC contract; SQL transitions are verified separately."""
import time
from fastapi import HTTPException

OPEN={"creating","created","review","confirmed"}

class FakeSandboxStore:
    def __init__(self):
        self.rows={}
        self.events={}
    def seed(self,kind,uid,ref,plan,cents,due=None,parent=None,cid=None,state="creating",created_at=None):
        row=dict(kind=kind,user_id=uid,ref=ref,plan=plan,amount_cents=cents,first_due=due,
            renewal_ref=parent,checkout_id=cid,state=state,created_at=created_at or time.time())
        self.rows[ref]=row
        return row
    async def __call__(self,name,p):
        if name=="orb_sandbox_experiment_event":
            ref=p.get("p_ref"); cid=p["p_checkout"]; eid=p["p_event_id"]; event=p["p_event"]
            row=next((r for r in self.rows.values() if r["checkout_id"]==cid),None) or self.rows.get(ref)
            if row is None: return {"matched":False}
            if (ref and ref!=row["ref"]) or row["checkout_id"] not in (None,cid): raise HTTPException(409)
            if eid in self.events:
                if self.events[eid]!=row["ref"]: raise HTTPException(409)
                return {"matched":True,"duplicate":True,"state":row["state"]}
            self.events[eid]=row["ref"]
            state=row["state"]
            if state=="creating" and event=="CHECKOUT_CREATED": state="created"
            elif state in ("creating","created","review") and event=="CHECKOUT_PAID": state="review"
            elif state in ("creating","created") and event in ("CHECKOUT_EXPIRED","CHECKOUT_CANCELED"):
                state="expired" if event=="CHECKOUT_EXPIRED" else "canceled"
            row.update(checkout_id=cid,state=state)
            return {"matched":True,"duplicate":False,"state":state}
        assert name=="orb_sandbox_experiment",name
        action=p["p_action"];uid=p["p_user"];kind=p["p_kind"];ref=p.get("p_ref")
        rows=[r for r in self.rows.values() if r["user_id"]==uid and r["kind"]==kind]
        rows.sort(key=lambda r:(r["state"] in OPEN,r["created_at"]),reverse=True)
        if action=="read":
            return next((dict(r) for r in rows if ref is None or r["ref"]==ref),None)
        if action in ("reserve","adopt"):
            existing=next((r for r in rows if r["state"] in OPEN),None)
            if existing: return {"reserved":False,"row":dict(existing)}
            if kind=="proration":
                parent=self.rows.get(p.get("p_parent"),{})
                if parent.get("user_id")!=uid or parent.get("state")!="review" or parent.get("plan")!="family":
                    raise HTTPException(409)
            row=self.seed(kind,uid,ref,p["p_plan"],p["p_cents"],p.get("p_due"),p.get("p_parent"),
                p.get("p_checkout"),"review" if action=="adopt" else "creating")
            return {"reserved":True,"row":dict(row)}
        if action=="update":
            row=next((r for r in rows if r["ref"]==ref),None)
            state=p["p_state"];cid=p.get("p_checkout")
            allowed={"creating":{"created","rejected","review"},"created":{"created","review","expired","canceled","confirmed"},
                "review":{"review","confirmed"},"confirmed":{"confirmed"}}
            if not row or (cid and row["checkout_id"] not in (None,cid)) or state not in allowed.get(row["state"],set()):
                raise HTTPException(409)
            row.update(state=state,checkout_id=row["checkout_id"] or cid)
            return dict(row)
        raise AssertionError(action)
