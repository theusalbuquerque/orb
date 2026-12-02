create function public.orb_reprice_apply_paid_period(p_payment_id text)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare r orb_premium_v2.payment_receipts%rowtype; c orb_premium_v2.checkout_intents%rowtype;
 s orb_premium_v2.subscriptions%rowtype; t orb_premium_v2.reprice_terms%rowtype;
 terms jsonb; prior uuid; seats smallint; m record; next_slot smallint:=2;
begin
 select * into r from orb_premium_v2.payment_receipts where environment='production' and provider_payment_id=p_payment_id for update;
 if not found then raise exception 'VERIFIED_RECEIPT_REQUIRED' using errcode='22023'; end if;
 select * into c from orb_premium_v2.checkout_intents where id=r.checkout_id for update;
 if not found or c.environment<>'production' or c.state<>'paid' or c.provider_subscription_id is distinct from r.provider_subscription_id then raise exception 'RECEIPT_LINK_MISMATCH' using errcode='22023'; end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(c.owner_user_id::text||':production',0));
 select subscription_id into prior from orb_premium_v2.applied_receipts where environment='production' and provider_payment_id=p_payment_id;
 if found then return jsonb_build_object('applied',false,'duplicate',true,'subscriptionId',prior); end if;
 if r.period_start>now() or r.period_end<=now() then raise exception 'RENEWAL_NOT_CURRENT' using errcode='22023'; end if;
 if exists(select 1 from orb_premium_v2.receipt_holds h where h.environment='production' and h.provider_payment_id=p_payment_id)
 or exists(select 1 from orb_premium_v2.asaas_event_inbox e where
 (e.provider_payment_id=p_payment_id and e.event_type in ('PAYMENT_REFUNDED','PAYMENT_PARTIALLY_REFUNDED','PAYMENT_REFUND_IN_PROGRESS','PAYMENT_CHARGEBACK_REQUESTED','PAYMENT_CHARGEBACK_DISPUTE','PAYMENT_DELETED','PAYMENT_REPROVED_BY_RISK_ANALYSIS'))
 or (e.provider_subscription_id=r.provider_subscription_id and e.event_type in ('SUBSCRIPTION_DELETED','SUBSCRIPTION_INACTIVATED')))
 then raise exception 'PAYMENT_REVERSAL_REVIEW' using errcode='22023'; end if;
 select * into s from orb_premium_v2.subscriptions where provider='asaas' and provider_subscription_id=r.provider_subscription_id for update;
 if not found or s.status not in ('active','past_due') or s.period_end<>r.period_start or not exists(select 1 from orb_premium_v2.members where subscription_id=s.id and slot=1 and user_id=c.owner_user_id) then raise exception 'RENEWAL_REVIEW_REQUIRED' using errcode='22023'; end if;
 terms:=public.orb_reprice_renewal_terms(r.provider_subscription_id,r.period_start);
 if terms->>'source' is distinct from 'verified_change' or (terms->>'amountCents')::integer is distinct from r.amount_cents then raise exception 'REPRICE_TERMS_NOT_VERIFIED' using errcode='22023'; end if;
 select * into t from orb_premium_v2.reprice_terms where id=(terms->>'termsId')::uuid and subscription_id=s.id and owner_user_id=c.owner_user_id and state='verified' for share;
 if not found then raise exception 'REPRICE_TERMS_NOT_VERIFIED' using errcode='22023'; end if;
 select max_members into seats from orb_premium_v2.plans where id=t.to_plan and price_cents=r.amount_cents;
 if not found then raise exception 'REPRICE_PRICE_MISMATCH' using errcode='22023'; end if;
 if s.plan_id<>t.to_plan then
   if s.plan_id<>t.from_plan or r.period_start<>t.effective_at then raise exception 'PLAN_TRANSITION_REVIEW' using errcode='22023'; end if;
   if seats<s.max_members then
     if array_position(t.retained_members,null) is not null or cardinality(t.retained_members)>seats-1 or cardinality(t.retained_members)<>(select count(distinct x) from unnest(t.retained_members) x)
     or exists(select 1 from unnest(t.retained_members) x where not exists(select 1 from orb_premium_v2.members mm where mm.subscription_id=s.id and mm.slot>1 and mm.user_id=x)) then raise exception 'RETAINED_MEMBERS_REVIEW' using errcode='22023'; end if;
     with removed as (delete from orb_premium_v2.members where subscription_id=s.id and slot>1 and not(user_id=any(t.retained_members)) returning user_id)
     insert into orb_premium_v2.notification_outbox(recipient_id,event_type,subscription_id,actor_id) select user_id,'premium_member_removed',s.id,c.owner_user_id from removed;
     for m in select slot,user_id from orb_premium_v2.members where subscription_id=s.id and slot>1 order by slot loop
       if m.slot<>next_slot then update orb_premium_v2.members set slot=next_slot where subscription_id=s.id and user_id=m.user_id; end if;
       next_slot:=next_slot+1;
     end loop;
     with revoked as (update orb_premium_v2.invites set status='revoked',responded_at=now() where subscription_id=s.id and status='pending' returning id,invitee_user_id)
     insert into orb_premium_v2.notification_outbox(recipient_id,event_type,invite_id,subscription_id,actor_id) select invitee_user_id,'premium_invite_revoked',id,s.id,c.owner_user_id from revoked;
   end if;
 end if;
 update orb_premium_v2.subscriptions set plan_id=t.to_plan,max_members=seats,period_start=r.period_start,period_end=r.period_end,price_paid_cents=r.amount_cents,status='active' where id=s.id;
 insert into orb_premium_v2.applied_receipts(provider_payment_id,subscription_id) values(p_payment_id,s.id);
 return jsonb_build_object('applied',true,'duplicate',false,'subscriptionId',s.id,'planId',t.to_plan,'validUntil',r.period_end);
end $$;
revoke all on function public.orb_reprice_apply_paid_period(text) from public,anon,authenticated;
grant execute on function public.orb_reprice_apply_paid_period(text) to service_role;
-- Dispatch only for a known changed contract. Original renewals keep existing logic.
do $$
declare src text; anchor text:=' if not found or c.environment<>''production'' or c.state<>''paid'' or c.provider_subscription_id is distinct from r.provider_subscription_id or c.amount_cents<>r.amount_cents then';
begin
 select pg_get_functiondef('public.orb_premium_v2_apply_paid_period(text)'::regprocedure) into src;
 if strpos(src,anchor)=0 then raise exception 'APPLY_ANCHOR_CHANGED'; end if;
 src:=replace(src,anchor,' if found and c.environment=''production'' and c.state=''paid'' and c.provider_subscription_id=r.provider_subscription_id and exists(select 1 from orb_premium_v2.reprice_terms t where t.provider_subscription_id=r.provider_subscription_id and t.effective_at<=r.period_start and t.state<>''abandoned'') then return public.orb_reprice_apply_paid_period(p_payment_id); end if;'||chr(10)||anchor);
 execute src;
end $$;