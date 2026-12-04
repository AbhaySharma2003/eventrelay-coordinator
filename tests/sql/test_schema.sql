-- Schema rule checks for supabase/migrations/20261204122644_core_schema.sql.
--
-- Run it against the database (Supabase SQL editor, the connector's execute_sql,
-- or psql). The whole block ALWAYS ends by raising an exception so that every
-- fixture row is rolled back. Read the message:
--   SCHEMA CHECKS PASSED: n of n        -> all good
--   SCHEMA CHECKS FAILED: ...           -> lists each failing check
do $checks$
declare
    cases text[][] := array[
        -- label, statement that must fail, expected SQLSTATE
        ['second active crew head on one ticket',
         $$insert into public.ticket_crew (ticket_id, member_id, role) values ('zz_T1', 'zz_H2', 'crew_head')$$, '23505'],
        ['crew head without can_lead',
         $$insert into public.ticket_crew (ticket_id, member_id, role) values ('zz_T2', 'zz_W1', 'crew_head')$$, '23514'],
        ['crew-head offer to someone without can_lead',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_W1', 'crew_head')$$, '23514'],
        ['two open crew-head offers on one ticket',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_H2', 'crew_head')$$, '23505'],
        ['two open offers to one person on one ticket',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_W1', 'crew_member')$$, '23505'],
        ['offer to a worker from another department',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_S1', 'crew_member')$$, '23514'],
        ['offer to a worker from another client',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_X1', 'crew_member')$$, '23514'],
        ['offer to a reporter',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_R1', 'crew_member')$$, '23514'],
        ['same person twice on one active crew',
         $$insert into public.ticket_crew (ticket_id, member_id, role) values ('zz_T1', 'zz_W1', 'crew_member')$$, '23505'],
        ['setting tickets.crew_head_id by hand',
         $$update public.tickets set crew_head_id = 'zz_H2' where id = 'zz_T1'$$, '23514'],
        ['new ticket created with a crew head already set',
         $$insert into public.tickets (id, client_id, site_id, department_id, raised_by, crew_head_id, title, location)
           values ('zz_T9', 'zz_C1', 'zz_S1', 'zz_DM', 'zz_R1', 'zz_H1', 'x', 'Tank farm')$$, '23514'],
        ['ticket using another client''s department',
         $$insert into public.tickets (id, client_id, site_id, department_id, raised_by, title, location)
           values ('zz_T9', 'zz_C1', 'zz_S1', 'zz_DX', 'zz_R1', 'x', 'Tank farm')$$, '23503'],
        ['ticket at an unregistered location',
         $$insert into public.tickets (id, client_id, site_id, department_id, raised_by, title, location)
           values ('zz_T9', 'zz_C1', 'zz_S1', 'zz_DM', 'zz_R1', 'x', 'Moon base')$$, '23503'],
        ['ticket raised by another client''s member',
         $$insert into public.tickets (id, client_id, site_id, department_id, raised_by, title, location)
           values ('zz_T9', 'zz_C1', 'zz_S1', 'zz_DM', 'zz_X1', 'x', 'Tank farm')$$, '23503'],
        ['unknown priority',
         $$update public.tickets set priority = 'urgent' where id = 'zz_T2'$$, '23514'],
        ['awaiting POC without crew_resolved_at',
         $$update public.tickets set status = 'awaiting_poc' where id = 'zz_T1'$$, '23514'],
        ['closed without closed_at',
         $$update public.tickets set status = 'closed', crew_resolved_at = now() where id = 'zz_T1'$$, '23514'],
        ['in progress without started_at',
         $$update public.tickets set status = 'in_progress' where id = 'zz_T2'$$, '23514'],
        ['editing the audit log',
         $$update public.ticket_events set event_type = 'tampered' where ticket_id = 'zz_T1'$$, '42501'],
        ['deleting from the audit log',
         $$delete from public.ticket_events where ticket_id = 'zz_T1'$$, '42501'],
        ['rating of 6',
         $$insert into public.ticket_reviews (ticket_id, reviewer_id, rating) values ('zz_T1', 'zz_P1', 6)$$, '23514'],
        ['ticket depending on itself',
         $$insert into public.ticket_dependencies (parent_id, child_id) values ('zz_T1', 'zz_T1')$$, '23514'],
        ['linking tickets of two clients',
         $$insert into public.ticket_dependencies (parent_id, child_id) values ('zz_T1', 'zz_TX')$$, '23514'],
        ['site environment other than hazardous/standard',
         $$update public.sites set environment = 'toxic' where id = 'zz_S1'$$, '23514'],
        ['reporter marked can_lead',
         $$update public.members set can_lead = true where id = 'zz_R1'$$, '23514'],
        ['worker with no department',
         $$update public.members set department_id = null where id = 'zz_W1'$$, '23514'],
        ['accepted offer without a response time',
         $$insert into public.ticket_offers (ticket_id, member_id, offered_role, status) values ('zz_T1', 'zz_W2', 'crew_member', 'accepted')$$, '23514']
    ];
    passed int := 0;
    failures text := '';
    got text;
    head text;
begin
    -- Fixtures: client zz_C1 (one hazardous plant, Maintenance + Safety), client zz_CX.
    insert into public.clients (id, name, sector) values ('zz_C1', 'Check Chemicals', 'Chemicals'), ('zz_CX', 'Other Co', 'Metals');
    insert into public.sites (id, client_id, name, environment) values ('zz_S1', 'zz_C1', 'Plant', 'hazardous'), ('zz_SX', 'zz_CX', 'Mill', 'standard');
    insert into public.site_locations (site_id, name, aliases) values ('zz_S1', 'Tank farm', '["tanks"]'), ('zz_SX', 'Furnace', '[]');
    insert into public.departments (id, client_id, name) values ('zz_DM', 'zz_C1', 'Maintenance'), ('zz_DS', 'zz_C1', 'Safety'), ('zz_DX', 'zz_CX', 'Production');
    insert into public.department_sla (department_id, priority, target_minutes) values ('zz_DM', 'high', 240), ('zz_DM', 'critical', 120);
    insert into public.members (id, client_id, department_id, full_name, role, can_lead) values
        ('zz_H1', 'zz_C1', 'zz_DM', 'Head One', 'worker', true),
        ('zz_H2', 'zz_C1', 'zz_DM', 'Head Two', 'worker', true),
        ('zz_W1', 'zz_C1', 'zz_DM', 'Worker One', 'worker', false),
        ('zz_W2', 'zz_C1', 'zz_DM', 'Worker Two', 'worker', false),
        ('zz_S1', 'zz_C1', 'zz_DS', 'Safety One', 'worker', true),
        ('zz_X1', 'zz_CX', 'zz_DX', 'Other Worker', 'worker', true);
    insert into public.members (id, client_id, full_name, role, job_title) values
        ('zz_R1', 'zz_C1', 'A. Verma', 'reporter', 'shift lead'),
        ('zz_P1', 'zz_C1', 'Sanjay Rao', 'poc', 'plant POC'),
        ('zz_RX', 'zz_CX', 'Other Reporter', 'reporter', 'operator');
    insert into public.tickets (id, client_id, site_id, department_id, raised_by, poc_id, title, location, priority) values
        ('zz_T1', 'zz_C1', 'zz_S1', 'zz_DM', 'zz_R1', 'zz_P1', 'Pump tripping', 'Tank farm', 'high'),
        ('zz_T2', 'zz_C1', 'zz_S1', 'zz_DM', 'zz_R1', 'zz_P1', 'Valve leak', 'Tank farm', 'critical');
    insert into public.tickets (id, client_id, site_id, department_id, raised_by, title, location) values
        ('zz_TX', 'zz_CX', 'zz_SX', 'zz_DX', 'zz_RX', 'Furnace hot', 'Furnace');

    -- Happy path: crew forms on zz_T1 (head + member), work starts when the head accepts.
    insert into public.ticket_offers (ticket_id, member_id, offered_role, status, responded_at)
        values ('zz_T1', 'zz_H1', 'crew_head', 'accepted', now()), ('zz_T1', 'zz_W1', 'crew_member', 'accepted', now());
    insert into public.ticket_crew (ticket_id, member_id, role) values ('zz_T1', 'zz_H1', 'crew_head'), ('zz_T1', 'zz_W1', 'crew_member');
    update public.tickets set status = 'in_progress', started_at = now() where id = 'zz_T1';
    select crew_head_id into head from public.tickets where id = 'zz_T1';
    if head is distinct from 'zz_H1' then
        failures := failures || E'\n  - crew_head_id not synced on join (got ' || coalesce(head, 'null') || ')';
    end if;
    -- Open offers on zz_T2 used by the "must fail" cases.
    insert into public.ticket_offers (ticket_id, member_id, offered_role) values ('zz_T2', 'zz_H1', 'crew_head'), ('zz_T2', 'zz_W1', 'crew_member');
    insert into public.ticket_events (ticket_id, actor_id, event_type, to_status) values ('zz_T1', 'system', 'created', 'forming_crew');

    -- Every bad statement must fail with the expected SQLSTATE.
    for i in 1 .. array_length(cases, 1) loop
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

    -- Head hand-over: release H1, H2 joins as head; crew_head_id follows.
    update public.ticket_crew set released_at = now() where ticket_id = 'zz_T1' and member_id = 'zz_H1';
    select crew_head_id into head from public.tickets where id = 'zz_T1';
    if head is not null then
        failures := failures || E'\n  - crew_head_id not cleared on release (got ' || head || ')';
    end if;
    insert into public.ticket_crew (ticket_id, member_id, role) values ('zz_T1', 'zz_H2', 'crew_head');
    select crew_head_id into head from public.tickets where id = 'zz_T1';
    if head is distinct from 'zz_H2' then
        failures := failures || E'\n  - crew_head_id not synced on hand-over (got ' || coalesce(head, 'null') || ')';
    end if;
    -- Crew head resolves, POC closes.
    update public.tickets set status = 'awaiting_poc', crew_resolved_at = now() where id = 'zz_T1';
    update public.tickets set status = 'closed', closed_at = now() where id = 'zz_T1';
    insert into public.ticket_reviews (ticket_id, reviewer_id, rating) values ('zz_T1', 'zz_P1', 5);
    -- Linked child ticket for a second department.
    insert into public.tickets (id, client_id, site_id, department_id, raised_by, title, location)
        values ('zz_T3', 'zz_C1', 'zz_S1', 'zz_DS', 'zz_R1', 'Safety check for leak', 'Tank farm');
    insert into public.ticket_dependencies (parent_id, child_id) values ('zz_T2', 'zz_T3');

    if failures = '' then
        raise exception 'SCHEMA CHECKS PASSED: % of % (all fixture rows rolled back)', passed, array_length(cases, 1);
    else
        raise exception 'SCHEMA CHECKS FAILED: % of % passed%', passed, array_length(cases, 1), failures;
    end if;
end
$checks$;
