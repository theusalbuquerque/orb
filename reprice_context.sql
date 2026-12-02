create or replace function public.orb_reprice_context(p_actor uuid,p_quote uuid)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare q orb_premium_v2.plan_change_quotes%rowtype; s orb_premium_v2.subscriptions%rowtype; r orb_premium_v2.payment_receipts%rowtype; members uuid[];
begin
 select * into q from orb_premium_v2.plan_change_quotes where id=p_quote and owner_user_id=p_actor;
 if not found or q.expires_at<=now() then raise exception 'QUOTE_NOT_AVAILABLE' using errcode='22023'; end if;
 select s0.* into s from orb_premium_v2.subscriptions s0 join orb_premium_v2.members m on m.subscription_id=s0.id where s0.id=q.subscription_id and m.user_id=p_actor and m.slot=1;
 if not found or s.provider<>'asaas' or s.status<>'active' or s.plan_id<>q.from_plan or s.period_end<>q.period_end or s.period_end<=now() or s.price_paid_cents<>q.paid_cents or s.provider_subscription_id is null then raise exception 'SUBSCRIPTION_CHANGED' using errcode='22023'; end if;
 select r0.* into r from orb_premium_v2.payment_receipts r0 join orb_premium_v2.applied_receipts a on a.environment=r0.environment and a.provider_payment_id=r0.provider_payment_id where a.subscription_id=s.id and r0.environment='production' and r0.provider_payment_id=q.receipt_payment_id and r0.provider_subscription_id=s.provider_subscription_id and r0.amount_cents=q.paid_cents and r0.period_start=q.period_start and r0.period_end=q.period_end and r0.period_start<=now() and r0.period_end>now() and not exists(select 1 from orb_premium_v2.receipt_holds h where h.environment=r0.environment and h.provider_payment_id=r0.provider_payment_id);
 if not found then raise exception 'RECEIPT_CHANGED' using errcode='22023'; end if;
 select coalesce(array_agg(user_id order by slot),'{}'::uuid[]) into members from orb_premium_v2.members where subscription_id=s.id and slot>1;
 if q.retained_members is null or not q.retained_members<@members then raise exception 'MEMBERS_CHANGED' using errcode='22023'; end if;
 if q.to_plan='family' or (q.from_plan='individual' and q.to_plan='duo') then
  if not members<@q.retained_members then raise exception 'MEMBERS_CHANGED' using errcode='22023'; end if;
 end if;
 return jsonb_build_object('contract',s.provider_subscription_id,'receipt',r.provider_payment_id,'current',q.from_plan,'target',q.to_plan,'renewal',q.period_end,'paidCents',q.paid_cents,'chargeCents',q.charge_now_cents,'renewalCents',q.renewal_cents,'executionEnabled',false);
end $$;
revoke all on function public.orb_reprice_context(uuid,uuid) from public,anon,authenticated;
grant execute on function public.orb_reprice_context(uuid,uuid) to service_role;