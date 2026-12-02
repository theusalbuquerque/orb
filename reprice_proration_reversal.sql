alter table orb_premium_v2.reprice_terms add column proration_reversed_at timestamptz, add column proration_reversal_status text;
create function public.orb_reprice_reverse_proration(p_event_id text,p_payment text,p_checkout text,p_customer text,p_amount integer,p_status text)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare e orb_premium_v2.asaas_event_inbox%rowtype; t orb_premium_v2.reprice_terms%rowtype; s orb_premium_v2.subscriptions%rowtype; seats smallint; keep uuid[]; m record; next_slot smallint:=2; action text:='hold_proration';
begin
 if p_status is null or p_status not in ('REFUNDED','PARTIALLY_REFUNDED','REFUND_REQUESTED','REFUND_IN_PROGRESS','CHARGEBACK_REQUESTED','CHARGEBACK_DISPUTE','AWAITING_CHARGEBACK_REVERSAL','DELETED','REPROVED_BY_RISK_ANALYSIS') then raise exception 'REVERSAL_STATUS_MISMATCH' using errcode='22023'; end if;
 select * into e from orb_premium_v2.asaas_event_inbox where event_id=p_event_id for update;
 if not found or e.event_type not in ('PAYMENT_REFUNDED','PAYMENT_PARTIALLY_REFUNDED','PAYMENT_REFUND_IN_PROGRESS','PAYMENT_CHARGEBACK_REQUESTED','PAYMENT_CHARGEBACK_DISPUTE','PAYMENT_DELETED','PAYMENT_REPROVED_BY_RISK_ANALYSIS') or e.provider_payment_id is distinct from p_payment or e.provider_subscription_id is not null or (e.provider_checkout_id is not null and e.provider_checkout_id is distinct from p_checkout) then raise exception 'REVERSAL_EVENT_MISMATCH' using errcode='22023'; end if;
 if e.processed_at is not null then return jsonb_build_object('duplicate',true); end if;
 select * into t from orb_premium_v2.reprice_terms where proration_checkout_id=p_checkout and accepted_at is not null;
 if not found then return jsonb_build_object('pending',true,'reason','UNLINKED_PRORATION'); end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(t.owner_user_id::text||':production',0));
 select * into t from orb_premium_v2.reprice_terms where id=t.id for update;
 if t.proration_payment_id is distinct from p_payment or t.proration_customer is distinct from p_customer or t.charge_cents is distinct from p_amount or t.proration_state<>'verified' then raise exception 'REVERSAL_LINK_MISMATCH' using errcode='22023'; end if;
 select * into s from orb_premium_v2.subscriptions where id=t.subscription_id for update;
 if not found or s.provider<>'asaas' or s.provider_subscription_id is distinct from t.provider_subscription_id then raise exception 'REVERSAL_CONTRACT_MISMATCH' using errcode='22023'; end if;
 if t.proration_reversed_at is null and t.upgrade_applied_at is not null and now()<t.effective_at then
   if s.period_end<>t.effective_at or s.plan_id<>t.to_plan or s.price_paid_cents<>t.paid_cents or not exists(select 1 from orb_premium_v2.members where subscription_id=s.id and user_id=t.owner_user_id and slot=1) then raise exception 'REVERSAL_PLAN_REVIEW' using errcode='22023'; end if;
   select max_members into seats from orb_premium_v2.plans where id=t.from_plan;
   if not found or seats>=s.max_members then raise exception 'REVERSAL_CAPACITY_REVIEW' using errcode='22023'; end if;
   -- Prefer the people already in the group at acceptance; fill remaining paid slots by join order.
   select coalesce(array_agg(user_id),'{}'::uuid[]) into keep from
   (select user_id from orb_premium_v2.members where subscription_id=s.id and slot>1 order by (user_id=any(t.retained_members)) desc,joined_at,slot limit seats-1) chosen;
   with removed as (delete from orb_premium_v2.members where subscription_id=s.id and slot>1 and not(user_id=any(keep)) returning user_id)
   insert into orb_premium_v2.notification_outbox(recipient_id,event_type,subscription_id,actor_id) select user_id,'premium_member_removed',s.id,t.owner_user_id from removed;
   for m in select slot,user_id from orb_premium_v2.members where subscription_id=s.id and slot>1 order by slot loop
     if m.slot<>next_slot then update orb_premium_v2.members set slot=next_slot where subscription_id=s.id and user_id=m.user_id; end if;
     next_slot:=next_slot+1;
   end loop;
   with revoked as (update orb_premium_v2.invites set status='revoked',responded_at=now() where subscription_id=s.id and status='pending' returning id,invitee_user_id)
   insert into orb_premium_v2.notification_outbox(recipient_id,event_type,invite_id,subscription_id,actor_id) select invitee_user_id,'premium_invite_revoked',id,s.id,t.owner_user_id from revoked;
   update orb_premium_v2.subscriptions set plan_id=t.from_plan,max_members=seats where id=s.id;
   action:='restore_paid_plan';
 end if;
 -- Keep verified future price terms: a separate, fully paid renewal may still activate the target.
 -- No provider mutation, cancellation or original paid receipt hold is performed here.
 update orb_premium_v2.reprice_terms set proration_reversed_at=coalesce(proration_reversed_at,now()),proration_reversal_status=p_status where id=t.id;
 update orb_premium_v2.asaas_event_inbox set processed_at=now() where event_id=e.event_id;
 return jsonb_build_object('processed',true,'action',action,'providerChanged',false);
end $$;
revoke all on function public.orb_reprice_reverse_proration(text,text,text,text,integer,text) from public,anon,authenticated;
grant execute on function public.orb_reprice_reverse_proration(text,text,text,text,integer,text) to service_role;
do $$
declare src text; anchor text:=' if t.upgrade_applied_at is not null then';
begin
 select pg_get_functiondef('public.orb_reprice_apply_upgrade(uuid,uuid)'::regprocedure) into src;
 if strpos(src,anchor)=0 then raise exception 'UPGRADE_ANCHOR_CHANGED'; end if;
 execute replace(src,anchor,' if t.proration_reversed_at is not null then raise exception ''PRORATION_REVERSAL_REVIEW'' using errcode=''22023''; end if;'||chr(10)||anchor);
end $$;