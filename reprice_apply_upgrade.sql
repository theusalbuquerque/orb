create function public.orb_reprice_apply_upgrade(p_actor uuid,p_id uuid)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare t orb_premium_v2.reprice_terms%rowtype; s orb_premium_v2.subscriptions%rowtype; seats smallint;
begin
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_actor::text||':production',0));
 select * into t from orb_premium_v2.reprice_terms where id=p_id and owner_user_id=p_actor for update;
 if not found or t.accepted_at is null or t.state<>'verified' or t.charge_cents is null then raise exception 'UPGRADE_NOT_VERIFIED' using errcode='22023'; end if;
 if t.upgrade_applied_at is not null then return jsonb_build_object('applied',false,'duplicate',true,'planId',t.to_plan); end if;
 if now()>=t.effective_at or t.period_start>now() then raise exception 'UPGRADE_PERIOD_CHANGED' using errcode='22023'; end if;
 select * into s from orb_premium_v2.subscriptions where id=t.subscription_id and provider='asaas' and provider_subscription_id=t.provider_subscription_id for update;
 if not found or s.status<>'active' or s.plan_id<>t.from_plan or s.period_end<>t.effective_at or s.price_paid_cents<>t.paid_cents or not exists(select 1 from orb_premium_v2.members where subscription_id=s.id and slot=1 and user_id=p_actor) then raise exception 'UPGRADE_CONTEXT_CHANGED' using errcode='22023'; end if;
 select max_members into seats from orb_premium_v2.plans where id=t.to_plan and price_cents=t.renewal_cents;
 if not found or seats<=s.max_members then raise exception 'UPGRADE_ONLY' using errcode='22023'; end if;
 if not exists(select 1 from orb_premium_v2.payment_receipts r join orb_premium_v2.applied_receipts a on a.environment=r.environment and a.provider_payment_id=r.provider_payment_id where r.environment='production' and a.subscription_id=s.id and r.provider_payment_id=t.receipt_payment_id and r.provider_subscription_id=t.provider_subscription_id and r.period_start=t.period_start and r.period_end=t.effective_at and r.amount_cents=t.paid_cents and not exists(select 1 from orb_premium_v2.receipt_holds h where h.environment=r.environment and h.provider_payment_id=r.provider_payment_id)) then raise exception 'PAID_RECEIPT_CHANGED' using errcode='22023'; end if;
 if t.charge_cents>0 and (t.proration_state<>'verified' or t.proration_payment_id is null or t.proration_checkout_id is null or t.proration_verified_at is null) then raise exception 'PRORATION_NOT_VERIFIED' using errcode='22023'; end if;
 if exists(select 1 from orb_premium_v2.asaas_event_inbox e where (e.provider_payment_id in (t.receipt_payment_id,t.proration_payment_id) and e.event_type in ('PAYMENT_REFUNDED','PAYMENT_PARTIALLY_REFUNDED','PAYMENT_REFUND_IN_PROGRESS','PAYMENT_CHARGEBACK_REQUESTED','PAYMENT_CHARGEBACK_DISPUTE','PAYMENT_DELETED','PAYMENT_REPROVED_BY_RISK_ANALYSIS')) or (e.provider_subscription_id=t.provider_subscription_id and e.event_type in ('SUBSCRIPTION_DELETED','SUBSCRIPTION_INACTIVATED'))) then raise exception 'REVERSAL_REVIEW' using errcode='22023'; end if;
 update orb_premium_v2.subscriptions set plan_id=t.to_plan,max_members=seats where id=s.id;
 update orb_premium_v2.reprice_terms set upgrade_applied_at=now() where id=t.id;
 return jsonb_build_object('applied',true,'duplicate',false,'planId',t.to_plan,'subscriptionId',s.id,'validUntil',s.period_end,'paidCents',s.price_paid_cents);
end $$;
revoke all on function public.orb_reprice_apply_upgrade(uuid,uuid) from public,anon,authenticated;
grant execute on function public.orb_reprice_apply_upgrade(uuid,uuid) to service_role;