-- Schema rule checks for the star schema (supabase/migrations/20261204125930_star_schema.sql).
--
-- Run it against the database (Supabase SQL editor, the connector's execute_sql,
-- or psql). The block ALWAYS ends by raising an exception, so every fixture row
-- is rolled back. Read the message:
--   SCHEMA CHECKS PASSED: n of n        -> all good
--   SCHEMA CHECKS FAILED: ...           -> lists each failing check
do $checks$
declare
    c1 bigint; cx bigint;            -- clients
    s1 bigint; sx bigint;            -- sites
    l1 bigint; lx bigint;            -- locations
    dm bigint; ds bigint; dx bigint; -- departments
    h1 bigint; h2 bigint; w1 bigint; w2 bigint; sf bigint; x1 bigint;
    r1 bigint; p1 bigint; rx bigint; -- members
    t1 bigint; t2 bigint; t3 bigint; tx bigint;   -- tickets
    cases text[][];
    passed int := 0;
    total int := 0;
    failures text := '';
    got text;
    v text;
    n numeric;
begin
    -- Fixtures: client C1 (hazardous plant, Maintenance + Safety) and an unrelated client CX.
    insert into public.dim_client (code, name, sector) values ('zz_C1', 'Check Chemicals', 'Chemicals') returning id into c1;
    insert into public.dim_client (code, name, sector) values ('zz_CX', 'Other Co', 'Metals') returning id into cx;
    insert into public.dim_site (client_id, code, name, environment) values (c1, 'S1', 'Plant', 'hazardous') returning id into s1;
    insert into public.dim_site (client_id, code, name) values (cx, 'SX', 'Mill') returning id into sx;
    insert into public.dim_location (client_id, site_id, name, aliases) values (c1, s1, 'Tank farm', '["tanks"]') returning id into l1;
    insert into public.dim_location (client_id, site_id, name) values (cx, sx, 'Furnace') returning id into lx;
    insert into public.dim_department (client_id, code, name) values (c1, 'MNT', 'Maintenance') returning id into dm;
    insert into public.dim_department (client_id, code, name) values (c1, 'SAF', 'Safety') returning id into ds;
    insert into public.dim_department (client_id, code, name) values (cx, 'PRD', 'Production') returning id into dx;
    insert into public.department_sla values (dm, 'high', 240), (dm, 'critical', 120);
    insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead) values (c1, dm, 'H1', 'Head One', 'worker', true) returning id into h1;
    insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead) values (c1, dm, 'H2', 'Head Two', 'worker', true) returning id into h2;
    insert into public.dim_member (client_id, department_id, code, full_name, role) values (c1, dm, 'W1', 'Worker One', 'worker') returning id into w1;
    insert into public.dim_member (client_id, department_id, code, full_name, role) values (c1, dm, 'W2', 'Worker Two', 'worker') returning id into w2;
    insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead) values (c1, ds, 'SF', 'Safety One', 'worker', true) returning id into sf;
    insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead) values (cx, dx, 'X1', 'Other Worker', 'worker', true) returning id into x1;
    insert into public.dim_member (client_id, code, full_name, role, job_title) values (c1, 'R1', 'A. Verma', 'reporter', 'shift lead') returning id into r1;
    insert into public.dim_member (client_id, code, full_name, role, job_title) values (c1, 'P1', 'Sanjay Rao', 'poc', 'plant POC') returning id into p1;
    insert into public.dim_member (client_id, code, full_name, role) values (cx, 'RX', 'Other Reporter', 'reporter') returning id into rx;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, poc_member_id, title, priority, created_at, sla_due_at)
        values ('zz_T1', c1, s1, l1, dm, r1, p1, 'Pump tripping', 'high', now() - interval '3 hours', now() + interval '1 hour') returning id into t1;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, poc_member_id, title, priority)
        values ('zz_T2', c1, s1, l1, dm, r1, p1, 'Valve leak', 'critical') returning id into t2;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title)
        values ('zz_TX', cx, sx, lx, dx, rx, 'Furnace hot') returning id into tx;

    -- Happy path: crew forms on T1 (head + member); work starts when the head accepts.
    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status, offered_at, responded_at)
        values (t1, c1, dm, h1, 'crew_head', 'accepted', now() - interval '170 minutes', now() - interval '168 minutes'),
               (t1, c1, dm, w1, 'crew_member', 'accepted', now() - interval '170 minutes', now() - interval '165 minutes');
    insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, role, joined_at)
        values (t1, c1, dm, h1, 'crew_head', now() - interval '168 minutes'), (t1, c1, dm, w1, 'crew_member', now() - interval '165 minutes');
    update public.fact_ticket set status = 'in_progress', started_at = now() - interval '168 minutes' where id = t1;
    if (select crew_head_member_id from public.fact_ticket where id = t1) is distinct from h1 then
        failures := failures || E'\n  - crew_head_member_id not synced on join';
    end if;
    -- Open offers on T2, used by the must-fail cases.
    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role)
        values (t2, c1, dm, h1, 'crew_head'), (t2, c1, dm, w1, 'crew_member');
    insert into public.fact_ticket_event (ticket_id, client_id, event_type, to_status) values (t1, c1, 'created', 'forming_crew');

    cases := array[
        ['second active crew head on one ticket', format($$insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, role) values (%s, %s, %s, %s, 'crew_head')$$, t1, c1, dm, h2), '23505'],
        ['crew head without can_lead', format($$insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, role) values (%s, %s, %s, %s, 'crew_head')$$, t2, c1, dm, w1), '23514'],
        ['crew-head offer to someone without can_lead', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_head')$$, t2, c1, dm, w2), '23514'],
        ['two open crew-head offers on one ticket', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_head')$$, t2, c1, dm, h2), '23505'],
        ['two open offers to one person on one ticket', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_member')$$, t2, c1, dm, w1), '23505'],
        ['offer to a worker from another department', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_member')$$, t2, c1, dm, sf), '23514'],
        ['offer tagged with the wrong department', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_member')$$, t2, c1, ds, sf), '23503'],
        ['offer to a worker from another client', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_member')$$, t2, c1, dm, x1), '23514'],
        ['offer to a reporter', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role) values (%s, %s, %s, %s, 'crew_member')$$, t2, c1, dm, r1), '23514'],
        ['same person twice on one active crew', format($$insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, role) values (%s, %s, %s, %s, 'crew_member')$$, t1, c1, dm, w1), '23505'],
        ['two crew seats from one offer', format($$insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, offer_id, role) select %s, %s, %s, m, o.id, 'crew_member' from public.fact_crew_offer o, unnest(array[%s, %s]) m where o.ticket_id = %s and o.member_id = %s and o.status = 'offered'$$, t2, c1, dm, w1, w2, t2, w1), '23505'],
        ['setting crew_head_member_id by hand', format($$update public.fact_ticket set crew_head_member_id = %s where id = %s$$, h2, t1), '23514'],
        ['new ticket created with a crew head already set', format($$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, crew_head_member_id, title) values ('zz_T9', %s, %s, %s, %s, %s, %s, 'x')$$, c1, s1, l1, dm, r1, h1), '23514'],
        ['ticket using another client''s department', format($$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title) values ('zz_T9', %s, %s, %s, %s, %s, 'x')$$, c1, s1, l1, dx, r1), '23503'],
        ['ticket at a location of another site', format($$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title) values ('zz_T9', %s, %s, %s, %s, %s, 'x')$$, c1, s1, lx, dm, r1), '23503'],
        ['ticket raised by another client''s member', format($$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title) values ('zz_T9', %s, %s, %s, %s, %s, 'x')$$, c1, s1, l1, dm, rx), '23503'],
        ['duplicate ticket ref', format($$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title) values ('zz_T1', %s, %s, %s, %s, %s, 'x')$$, c1, s1, l1, dm, r1), '23505'],
        ['unknown priority', format($$update public.fact_ticket set priority = 'urgent' where id = %s$$, t2), '23514'],
        ['awaiting POC without crew_resolved_at', format($$update public.fact_ticket set status = 'awaiting_poc' where id = %s$$, t1), '23514'],
        ['closed without closed_at', format($$update public.fact_ticket set status = 'closed', crew_resolved_at = now() where id = %s$$, t1), '23514'],
        ['in progress without started_at', format($$update public.fact_ticket set status = 'in_progress' where id = %s$$, t2), '23514'],
        ['writing a computed measure', format($$update public.fact_ticket set resolve_hours = 1 where id = %s$$, t1), '428C9'],
        ['editing the audit log', format($$update public.fact_ticket_event set event_type = 'tampered' where ticket_id = %s$$, t1), '42501'],
        ['deleting from the audit log', format($$delete from public.fact_ticket_event where ticket_id = %s$$, t1), '42501'],
        ['rating of 6', format($$insert into public.fact_ticket_review (ticket_id, client_id, reviewer_member_id, rating) values (%s, %s, %s, 6)$$, t1, c1, p1), '23514'],
        ['ticket depending on itself', format($$insert into public.ticket_dependency (parent_ticket_id, child_ticket_id, client_id) values (%s, %s, %s)$$, t1, t1, c1), '23514'],
        ['linking tickets of two clients', format($$insert into public.ticket_dependency (parent_ticket_id, child_ticket_id, client_id) values (%s, %s, %s)$$, t1, tx, c1), '23503'],
        ['site environment other than hazardous/standard', format($$update public.dim_site set environment = 'toxic' where id = %s$$, s1), '23514'],
        ['reporter marked can_lead', format($$update public.dim_member set can_lead = true where id = %s$$, r1), '23514'],
        ['worker with no department', format($$update public.dim_member set department_id = null where id = %s$$, w1), '23514'],
        ['duplicate member code in one client', format($$insert into public.dim_member (client_id, department_id, code, full_name, role) values (%s, %s, 'W1', 'Copy', 'worker')$$, c1, dm), '23505'],
        ['accepted offer without a response time', format($$insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status) values (%s, %s, %s, %s, 'crew_member', 'accepted')$$, t1, c1, dm, w2), '23514']
    ];

    for i in 1 .. array_length(cases, 1) loop
        total := total + 1;
        begin
            execute cases[i][2];
            failures := failures || E'\n  - NOT BLOCKED: ' || cases[i][1];
        exception when others then
            got := sqlstate;
            if got = cases[i][3] then
                passed := passed + 1;
            else
                failures := failures || E'\n  - ' || cases[i][1] || ': expected ' || cases[i][3] || ', got ' || got || ' (' || sqlerrm || ')';
            end if;
        end;
    end loop;

    -- Calendar keys are filled in the client's time zone.
    total := total + 1;
    if (select created_date_key from public.fact_ticket where id = t2)
       = to_char(now() at time zone 'Asia/Kolkata', 'YYYYMMDD')::integer
       and (select offered_date_key from public.fact_crew_offer where ticket_id = t2 limit 1) is not null then
        passed := passed + 1;
    else
        failures := failures || E'\n  - date keys not filled';
    end if;

    -- Head hand-over: release H1, H2 joins as head; crew_head_member_id follows.
    total := total + 1;
    update public.fact_crew_assignment set released_at = now() where ticket_id = t1 and member_id = h1;
    v := coalesce((select crew_head_member_id::text from public.fact_ticket where id = t1), 'null');
    insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, role) values (t1, c1, dm, h2, 'crew_head');
    if v = 'null' and (select crew_head_member_id from public.fact_ticket where id = t1) = h2 then
        passed := passed + 1;
    else
        failures := failures || E'\n  - crew head hand-over not mirrored (after release: ' || v || ')';
    end if;

    -- Crew head resolves, POC closes; measures are computed by Postgres.
    total := total + 1;
    update public.fact_ticket set status = 'awaiting_poc', crew_resolved_at = now() - interval '30 minutes' where id = t1;
    update public.fact_ticket set status = 'closed', closed_at = now() where id = t1;
    select resolve_hours into n from public.fact_ticket where id = t1;
    if n = 3.00
       and (select minutes_to_start from public.fact_ticket where id = t1) = 12.00
       and (select poc_verify_minutes from public.fact_ticket where id = t1) = 30.00
       and (select sla_met from public.fact_ticket where id = t1)
       and (select closed_date_key from public.fact_ticket where id = t1) is not null
       and (select response_minutes from public.fact_crew_offer where ticket_id = t1 and member_id = h1) = 2.00 then
        passed := passed + 1;
    else
        failures := failures || E'\n  - computed measures wrong (resolve_hours=' || coalesce(n::text, 'null') || ')';
    end if;
    insert into public.fact_ticket_review (ticket_id, client_id, reviewer_member_id, rating) values (t1, c1, p1, 5);

    -- Linked child ticket for a second department.
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title)
        values ('zz_T3', c1, s1, l1, ds, r1, 'Safety check for leak') returning id into t3;
    insert into public.ticket_dependency (parent_ticket_id, child_ticket_id, client_id) values (t2, t3, c1);

    -- Least privilege for the API roles.
    total := total + 1;
    if not has_table_privilege('anon', 'public.fact_ticket', 'select')
       and not has_table_privilege('anon', 'public.dim_member', 'select')
       and has_table_privilege('authenticated', 'public.fact_ticket', 'select')
       and not has_table_privilege('authenticated', 'public.fact_ticket', 'insert')
       and not has_table_privilege('authenticated', 'public.fact_ticket', 'update')
       -- private is reachable (RLS helpers need it) but the trigger functions are not callable
       and not has_function_privilege('authenticated', 'private.fill_date_keys()', 'execute')
       and not has_function_privilege('authenticated', 'private.check_crew_member()', 'execute')
       and not has_function_privilege('authenticated', 'private.sync_crew_head()', 'execute')
       and not has_function_privilege('authenticated', 'private.block_changes()', 'execute')
       and not has_function_privilege('anon', 'private.is_founder()', 'execute')
       and has_table_privilege('service_role', 'public.fact_ticket', 'insert') then
        passed := passed + 1;
    else
        failures := failures || E'\n  - API role privileges are not least-privilege';
    end if;

    if failures = '' then
        raise exception 'SCHEMA CHECKS PASSED: % of % (all fixture rows rolled back)', passed, total;
    else
        raise exception 'SCHEMA CHECKS FAILED: % of % passed%', passed, total, failures;
    end if;
end
$checks$;
