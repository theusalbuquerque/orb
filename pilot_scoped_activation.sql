-- New scoped lease; existing Individual pilot function remains intact.
do $$
declare src text;
begin
 select pg_get_functiondef('public.orb_premium_v2_claim_pilot_activation(integer,uuid)'::regprocedure) into src;
 if src is null or strpos(src,'c.plan_id=''individual''')=0 or strpos(src,'p_limit integer, p_actor uuid')=0 then raise exception 'PILOT_ANCHOR_CHANGED'; end if;
 src:=replace(src,'public.orb_premium_v2_claim_pilot_activation(p_limit integer, p_actor uuid)','public.orb_premium_v2_claim_scoped_activation(p_limit integer, p_actor uuid, p_tier text)');
 src:=replace(src,'c.plan_id=''individual''','p_tier in (''duo'',''family'') and c.plan_id=p_tier');
 execute src;
end $$;
revoke all on function public.orb_premium_v2_claim_scoped_activation(integer,uuid,text) from public,anon,authenticated;
grant execute on function public.orb_premium_v2_claim_scoped_activation(integer,uuid,text) to service_role;
notify pgrst,'reload schema';
