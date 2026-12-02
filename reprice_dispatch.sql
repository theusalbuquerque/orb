alter table orb_premium_v2.reprice_terms add column dispatch_snapshot jsonb, add column dispatch_revision bigint not null default 0 check(dispatch_revision>=0);
create function public.orb_reprice_dispatch(p_actor uuid,p_id uuid,p_action text,p_revision bigint default null,p_snapshot jsonb default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare t orb_premium_v2.reprice_terms%rowtype; s orb_premium_v2.subscriptions%rowtype; won boolean:=false;
begin
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_actor::text||':production',0));
 select * into t from orb_premium_v2.reprice_terms where id=p_id and owner_user_id=p_actor for update;
 if not found or t.accepted_at is null or t.charge_cents is null then raise exception 'OPERATION_NOT_FOUND' using errcode='22023'; end if;
 if p_action not in ('read','claim','confirm') or p_action is null then raise exception 'INVALID_ACTION' using errcode='22023'; end if;
 if p_action<>'read' then
  select * into s from orb_premium_v2.subscriptions where id=t.subscription_id for update;
  if not found or s.provider<>'asaas' or s.status<>'active' or s.provider_subscription_id is distinct from t.provider_subscription_id or s.plan_id<>t.from_plan or s.period_end<>t.effective_at or s.price_paid_cents<>t.paid_cents or t.effective_at<=now()
  or not exists(select 1 from orb_premium_v2.members m where m.subscription_id=s.id and m.slot=1 and m.user_id=p_actor)
  or not exists(select 1 from orb_premium_v2.payment_receipts r join orb_premium_v2.applied_receipts a on a.environment=r.environment and a.provider_payment_id=r.provider_payment_id where r.environment='production' and a.subscription_id=s.id and r.provider_payment_id=t.receipt_payment_id and r.provider_subscription_id=t.provider_subscription_id and r.amount_cents=t.paid_cents and r.period_start=t.period_start and r.period_end=t.effective_at and not exists(select 1 from orb_premium_v2.receipt_holds h where h.environment=r.environment and h.provider_payment_id=r.provider_payment_id))
  then raise exception 'DISPATCH_CONTEXT_CHANGED' using errcode='22023'; end if;
  if t.charge_cents>0 and (t.proration_state<>'verified' or t.proration_payment_id is null or t.proration_customer is null or t.proration_verified_at is null) then raise exception 'PRORATION_REQUIRED' using errcode='22023'; end if;
  if exists(select 1 from orb_premium_v2.asaas_event_inbox e where (e.provider_payment_id in (t.receipt_payment_id,t.proration_payment_id) and e.event_type in ('PAYMENT_REFUNDED','PAYMENT_PARTIALLY_REFUNDED','PAYMENT_REFUND_IN_PROGRESS','PAYMENT_CHARGEBACK_REQUESTED','PAYMENT_CHARGEBACK_DISPUTE','PAYMENT_DELETED','PAYMENT_REPROVED_BY_RISK_ANALYSIS')) or (e.provider_subscription_id=t.provider_subscription_id and e.event_type in ('SUBSCRIPTION_DELETED','SUBSCRIPTION_INACTIVATED'))) then raise exception 'REVERSAL_REVIEW' using errcode='22023'; end if;
 end if;
 if p_action='claim' then
  if t.state<>'prepared' or t.dispatch_revision is distinct from p_revision then return jsonb_build_object('won',false); end if;
  if p_snapshot is null or jsonb_typeof(p_snapshot)<>'object' or p_snapshot->>'contract' is distinct from t.provider_subscription_id or p_snapshot->>'target_cents' is distinct from t.renewal_cents::text or (t.charge_cents>0 and p_snapshot->>'customer' is distinct from t.proration_customer) or octet_length(p_snapshot::text)>64000 then raise exception 'INVALID_SNAPSHOT' using errcode='22023'; end if;
  update orb_premium_v2.reprice_terms set state='requested',dispatch_revision=dispatch_revision+1,dispatch_snapshot=p_snapshot where id=t.id returning * into t; won:=true;
 elsif p_action='confirm' then
  if t.state<>'requested' or t.dispatch_revision is distinct from p_revision or t.dispatch_snapshot is distinct from p_snapshot then return jsonb_build_object('won',false); end if;
  update orb_premium_v2.reprice_terms set state='verified',dispatch_revision=dispatch_revision+1 where id=t.id returning * into t; won:=true;
 end if;
 return jsonb_build_object('operation',t.id,'owner',t.owner_user_id,'contract',t.provider_subscription_id,'state',t.state,'revision',t.dispatch_revision,'snapshot',t.dispatch_snapshot,'won',won,'current',t.from_plan,'target',t.to_plan,'renewal',t.effective_at,'receipt',t.receipt_payment_id,'paidCents',t.paid_cents,'chargeCents',t.charge_cents,'renewalCents',t.renewal_cents,'prorationState',t.proration_state,'prorationPayment',t.proration_payment_id,'prorationCheckout',t.proration_checkout_id,'prorationCustomer',t.proration_customer,'upgradeApplied',t.upgrade_applied_at is not null,'executionEnabled',false);
end $$;
revoke all on function public.orb_reprice_dispatch(uuid,uuid,text,bigint,jsonb) from public,anon,authenticated;
grant execute on function public.orb_reprice_dispatch(uuid,uuid,text,bigint,jsonb) to service_role;