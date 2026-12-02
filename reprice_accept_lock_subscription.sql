do $$
declare src text;
begin
 select pg_get_functiondef('public.orb_reprice_accept(uuid,uuid)'::regprocedure) into src;
 if strpos(src,'ctx:=public.orb_reprice_context(p_actor,p_quote);')=0 then raise exception 'ACCEPT_ANCHOR_CHANGED'; end if;
 src:=replace(src,'ctx:=public.orb_reprice_context(p_actor,p_quote);','perform 1 from orb_premium_v2.subscriptions s join orb_premium_v2.plan_change_quotes q0 on q0.subscription_id=s.id where q0.id=p_quote and q0.owner_user_id=p_actor for update of s;'||chr(10)||' ctx:=public.orb_reprice_context(p_actor,p_quote);');
 src:=replace(src,'where id=p_quote and owner_user_id=p_actor for update;','where id=p_quote and owner_user_id=p_actor;');
 execute src;
end $$;