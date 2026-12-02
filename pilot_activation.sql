-- Scope the activation lease to one explicit pilot owner; public activation is unchanged.
do $$
declare src text;
begin
 select pg_get_functiondef('public.orb_premium_v2_claim_activation(integer)'::regprocedure) into src;
 if strpos(src,'where r.environment=''production'' and r.activation_retry_after<=now()')=0 then raise exception 'ACTIVATION_ANCHOR_CHANGED'; end if;
 src:=replace(src,'public.orb_premium_v2_claim_activation(p_limit integer)','public.orb_premium_v2_claim_pilot_activation(p_limit integer, p_actor uuid)');
 src:=replace(src,'where r.environment=''production'' and r.activation_retry_after<=now()','where r.environment=''production'' and r.activation_retry_after<=now() and p_actor is not null and exists(select 1 from orb_premium_v2.checkout_intents c where c.id=r.checkout_id and c.owner_user_id=p_actor and c.plan_id=''individual'' and c.environment=''production'')');
 execute src;
end $$;
revoke all on function public.orb_premium_v2_claim_pilot_activation(integer,uuid) from public,anon,authenticated;
grant execute on function public.orb_premium_v2_claim_pilot_activation(integer,uuid) to service_role;