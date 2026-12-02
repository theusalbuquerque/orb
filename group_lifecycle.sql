create function public.orb_premium_v2_expired_invites(p_actor uuid,p_subscription uuid)
returns jsonb language plpgsql stable security invoker set search_path to '' as $$
declare paid jsonb;
begin
 paid:=public.orb_premium_v2_paid_entitlement(p_actor);
 if paid is null or paid->>'role' is distinct from 'owner' or paid->>'subscriptionId' is distinct from p_subscription::text or paid->>'status' is distinct from 'active' then
  raise exception 'NOT_OWNER' using errcode='42501';
 end if;
 return coalesce((select jsonb_agg(jsonb_build_object('id',x.id,'userId',x.invitee_user_id,'expiresAt',x.expires_at) order by x.expires_at desc) from (
  select latest.* from (
   select distinct on(i.invitee_user_id) i.id,i.invitee_user_id,i.expires_at,i.status
   from orb_premium_v2.invites i where i.subscription_id=p_subscription
   order by i.invitee_user_id,i.created_at desc,i.id desc
  ) latest where latest.status in ('pending','expired') and latest.expires_at<=now()
   and latest.expires_at>now()-interval '30 days'
   and not exists(select 1 from orb_premium_v2.members m where m.user_id=latest.invitee_user_id)
   order by latest.expires_at desc limit 50
 ) x),'[]'::jsonb);
end $$;
revoke all on function public.orb_premium_v2_expired_invites(uuid,uuid) from public,anon,authenticated;
grant execute on function public.orb_premium_v2_expired_invites(uuid,uuid) to service_role;

create function public.orb_premium_v2_leave(p_actor uuid,p_subscription uuid)
returns boolean language plpgsql security invoker set search_path to '' as $$
declare affected integer;
begin
 if p_actor is null or p_subscription is null then return false; end if;
 perform 1 from orb_premium_v2.subscriptions where id=p_subscription for update;
 if not found then return false; end if;
 if exists(select 1 from orb_premium_v2.members where subscription_id=p_subscription and user_id=p_actor and slot=1) then
  raise exception 'CANNOT_REMOVE_OWNER' using errcode='22023';
 end if;
 delete from orb_premium_v2.members where subscription_id=p_subscription and user_id=p_actor and slot>1;
 get diagnostics affected=row_count;
 return affected=1;
end $$;
revoke all on function public.orb_premium_v2_leave(uuid,uuid) from public,anon,authenticated;
grant execute on function public.orb_premium_v2_leave(uuid,uuid) to service_role;
