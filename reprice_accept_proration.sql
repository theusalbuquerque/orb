alter table orb_premium_v2.reprice_terms
 add column accepted_at timestamptz,
 add column receipt_payment_id text,
 add column period_start timestamptz,
 add column paid_cents integer check(paid_cents>0),
 add column charge_cents integer check(charge_cents>=0),
 add column proration_state text not null default 'none' check(proration_state in ('none','requested','bound','verified')),
 add column proration_checkout_id text unique,
 add column proration_payment_id text unique,
 add column proration_customer text,
 add column proration_verified_at timestamptz,
 add column upgrade_applied_at timestamptz;
-- Only the trusted billing service can reserve and bind operations. No client access.
grant insert,update on orb_premium_v2.reprice_terms to service_role;
create function public.orb_reprice_accept(p_actor uuid,p_quote uuid)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare q orb_premium_v2.plan_change_quotes%rowtype; t orb_premium_v2.reprice_terms%rowtype; ctx jsonb;
begin
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_actor::text||':production',0));
 select * into t from orb_premium_v2.reprice_terms where quote_id=p_quote;
 if found then
   if t.owner_user_id is distinct from p_actor or t.accepted_at is null then raise exception 'QUOTE_OWNER_MISMATCH' using errcode='22023'; end if;
   return jsonb_build_object('id',t.id,'state',t.state,'chargeCents',t.charge_cents,'executionEnabled',false);
 end if;
 ctx:=public.orb_reprice_context(p_actor,p_quote);
 select * into q from orb_premium_v2.plan_change_quotes where id=p_quote and owner_user_id=p_actor for update;
 if not found or q.expires_at<=now() or q.period_end<=now() or ctx->>'executionEnabled' is distinct from 'false' then raise exception 'QUOTE_UNAVAILABLE' using errcode='22023'; end if;
 if exists(select 1 from orb_premium_v2.reprice_terms x where x.subscription_id=q.subscription_id and x.effective_at>=now() and x.state<>'abandoned') then raise exception 'CHANGE_ALREADY_PENDING' using errcode='22023'; end if;
 insert into orb_premium_v2.reprice_terms(quote_id,subscription_id,owner_user_id,provider_subscription_id,from_plan,to_plan,effective_at,previous_cents,renewal_cents,retained_members,accepted_at,receipt_payment_id,period_start,paid_cents,charge_cents)
 values(q.id,q.subscription_id,p_actor,ctx->>'contract',q.from_plan,q.to_plan,q.period_end,
 (select price_cents from orb_premium_v2.plans where id=q.from_plan),q.renewal_cents,q.retained_members,now(),q.receipt_payment_id,q.period_start,q.paid_cents,q.charge_now_cents)
 returning * into t;
 return jsonb_build_object('id',t.id,'state',t.state,'chargeCents',t.charge_cents,'executionEnabled',false);
end $$;
revoke all on function public.orb_reprice_accept(uuid,uuid) from public,anon,authenticated;
grant execute on function public.orb_reprice_accept(uuid,uuid) to service_role;
create function public.orb_reprice_proration(p_actor uuid,p_id uuid,p_action text,p_checkout text default null,p_payment text default null,p_customer text default null,p_amount integer default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare t orb_premium_v2.reprice_terms%rowtype; won boolean:=false;
begin
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_actor::text||':production',0));
 select * into t from orb_premium_v2.reprice_terms where id=p_id and owner_user_id=p_actor for update;
 if not found or t.accepted_at is null or t.charge_cents is null or t.charge_cents<=0 then raise exception 'PRORATION_NOT_REQUIRED' using errcode='22023'; end if;
 if p_action<>'read' and (t.state<>'prepared' or now()>=t.effective_at) then raise exception 'PRORATION_PERIOD_REVIEW' using errcode='22023'; end if;
 if p_action='claim' then
  if t.proration_state='none' then
   if p_customer is null or p_customer !~ '^cus_[A-Za-z0-9]+$' then raise exception 'CUSTOMER_REQUIRED' using errcode='22023'; end if;
   update orb_premium_v2.reprice_terms set proration_state='requested',proration_customer=p_customer where id=t.id returning * into t; won:=true;
  end if;
 elsif p_action='bind' then
  if t.proration_state not in ('requested','bound') or p_checkout is null or p_checkout !~ '^[A-Za-z0-9_-]+$' or (t.proration_checkout_id is not null and t.proration_checkout_id<>p_checkout) then raise exception 'PRORATION_CHECKOUT_MISMATCH' using errcode='22023'; end if;
  update orb_premium_v2.reprice_terms set proration_state='bound',proration_checkout_id=p_checkout where id=t.id returning * into t;
 elsif p_action='verify' then
  if t.proration_state not in ('bound','verified') or t.proration_checkout_id is distinct from p_checkout or p_customer is distinct from t.proration_customer or p_amount is distinct from t.charge_cents or p_payment is null or p_payment !~ '^pay_[A-Za-z0-9]+$' or (t.proration_payment_id is not null and t.proration_payment_id<>p_payment) or exists(select 1 from orb_premium_v2.payment_receipts r where r.environment='production' and r.provider_payment_id=p_payment) then raise exception 'PRORATION_RECEIPT_MISMATCH' using errcode='22023'; end if;
  if exists(select 1 from orb_premium_v2.asaas_event_inbox e where e.provider_payment_id=p_payment and e.event_type in ('PAYMENT_REFUNDED','PAYMENT_PARTIALLY_REFUNDED','PAYMENT_REFUND_IN_PROGRESS','PAYMENT_CHARGEBACK_REQUESTED','PAYMENT_CHARGEBACK_DISPUTE','PAYMENT_DELETED','PAYMENT_REPROVED_BY_RISK_ANALYSIS')) then raise exception 'PRORATION_REVERSAL_REVIEW' using errcode='22023'; end if;
  update orb_premium_v2.reprice_terms set proration_state='verified',proration_payment_id=p_payment,proration_verified_at=coalesce(proration_verified_at,now()) where id=t.id returning * into t;
 elsif p_action is distinct from 'read' then raise exception 'INVALID_ACTION' using errcode='22023';
 end if;
 return jsonb_build_object('id',t.id,'state',t.proration_state,'chargeCents',t.charge_cents,'checkoutId',t.proration_checkout_id,'paymentId',t.proration_payment_id,'won',won,'executionEnabled',false);
end $$;
revoke all on function public.orb_reprice_proration(uuid,uuid,text,text,text,text,integer) from public,anon,authenticated;
grant execute on function public.orb_reprice_proration(uuid,uuid,text,text,text,text,integer) to service_role;
