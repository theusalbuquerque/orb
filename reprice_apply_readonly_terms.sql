do $$
declare src text; anchor text:='and state=''verified'' for share;';
begin
 select pg_get_functiondef('public.orb_reprice_apply_paid_period(text)'::regprocedure) into src;
 if strpos(src,anchor)=0 then raise exception 'LOCK_ANCHOR_CHANGED'; end if;
 execute replace(src,anchor,'and state=''verified'';');
end $$;