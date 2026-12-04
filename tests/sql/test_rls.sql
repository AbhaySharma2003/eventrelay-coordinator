-- Step-2 checks: dashboard views + Row Level Security (who sees which rows).
-- Run through the Supabase connector (execute_sql). Everything happens inside one
-- DO block that ALWAYS ends with an exception, so every fixture row is rolled
-- back and the database stays clean. Read the final message:
--   "RLS CHECKS PASSED: n of n"   or   "RLS CHECKS FAILED: ..." with each failure.
--
-- Personas (fake Supabase logins, signed in by setting request.jwt.claims):
--   founder, client admin, POC, crew head worker (W1), crew member (W2),
--   worker who rejected (W3), uninvolved worker (W4), reporter,
--   a worker of ANOTHER client, a deactivated admin, a stranger with no rows,
--   anon, service_role.
do $$
declare
    u_founder  uuid := gen_random_uuid();
    u_admin    uuid := gen_random_uuid();
    u_poc      uuid := gen_random_uuid();
    u_w1       uuid := gen_random_uuid();
    u_w2       uuid := gen_random_uuid();
    u_w3       uuid := gen_random_uuid();
    u_w4       uuid := gen_random_uuid();
    u_rep      uuid := gen_random_uuid();
    u_wb       uuid := gen_random_uuid();
    u_stranger uuid := gen_random_uuid();
    u_gone     uuid := gen_random_uuid();
    t0 timestamptz := '2026-12-01 08:00:00+05:30';
    ca bigint; cb bigint; sa bigint; sb bigint; la bigint; lb bigint; da bigint; db bigint;
    m_admin bigint; m_poc bigint; m_w1 bigint; m_w2 bigint; m_w3 bigint; m_w4 bigint;
    m_rep bigint; m_wb bigint; m_rb bigint; m_gone bigint;
    t1 bigint; t2 bigint; tb bigint; tb2 bigint; o1 bigint; o2 bigint; o3 bigint; ob bigint;
    c record;
    got text;
    passed int := 0;
    total int := 0;
    failed text[] := '{}';
begin
    -- ---------------------------------------------------------------- fixtures
    insert into auth.users (id, email) values
        (u_founder, 'founder@rls.test'), (u_admin, 'admin@rls.test'), (u_poc, 'poc@rls.test'),
        (u_w1, 'w1@rls.test'), (u_w2, 'w2@rls.test'), (u_w3, 'w3@rls.test'), (u_w4, 'w4@rls.test'),
        (u_rep, 'rep@rls.test'), (u_wb, 'wb@rls.test'), (u_stranger, 'stranger@rls.test'), (u_gone, 'gone@rls.test');
    insert into public.founder (auth_user_id, full_name) values (u_founder, 'Test Founder');

    insert into public.dim_client (code, name, sector, plan, status) values ('C901', 'Test Chem A', 'Chemicals', 'pro', 'active') returning id into ca;
    insert into public.dim_client (code, name) values ('C902', 'Test Chem B') returning id into cb;
    insert into public.dim_site (client_id, code, name, environment) values (ca, 'S1', 'Plant A', 'hazardous') returning id into sa;
    insert into public.dim_site (client_id, code, name) values (cb, 'S1', 'Plant B') returning id into sb;
    insert into public.dim_location (client_id, site_id, name) values (ca, sa, 'Reactor bay') returning id into la;
    insert into public.dim_location (client_id, site_id, name) values (cb, sb, 'Yard') returning id into lb;
    insert into public.dim_department (client_id, code, name) values (ca, 'MNT', 'Maintenance') returning id into da;
    insert into public.dim_department (client_id, code, name) values (cb, 'MNT', 'Maintenance') returning id into db;
    insert into public.department_sla (department_id, priority, target_minutes) values (da, 'high', 240), (db, 'high', 240);

    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, job_title, role)
        values (ca, null, 'A01', u_admin, 'Asha Admin', null, 'client_admin') returning id into m_admin;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, job_title, role)
        values (ca, null, 'A02', u_poc, 'Priya POC', 'plant POC', 'poc') returning id into m_poc;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role, can_lead, availability)
        values (ca, da, 'M011', u_w1, 'Ravi Head', 'worker', true, 'on_shift') returning id into m_w1;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role, availability)
        values (ca, da, 'M012', u_w2, 'Suresh Crew', 'worker', 'on_shift') returning id into m_w2;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role, availability)
        values (ca, da, 'M013', u_w3, 'Deepak Busy', 'worker', 'busy') returning id into m_w3;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role)
        values (ca, da, 'M014', u_w4, 'Anil Idle', 'worker') returning id into m_w4;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, job_title, role)
        values (ca, null, 'R01', u_rep, 'A. Verma', 'shift lead', 'reporter') returning id into m_rep;
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role)
        values (cb, db, 'M011', u_wb, 'Other Worker', 'worker') returning id into m_wb;
    insert into public.dim_member (client_id, department_id, code, full_name, role)
        values (cb, null, 'R01', 'Other Reporter', 'reporter') returning id into m_rb;
    -- A client admin who has left: every helper filters on is_active, so they see nothing.
    insert into public.dim_member (client_id, department_id, code, auth_user_id, full_name, role, is_active)
        values (ca, null, 'A09', u_gone, 'Former Admin', 'client_admin', false) returning id into m_gone;

    -- T-9001: full flow, closed. T-9002: still forming a crew, SLA already overdue.
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, poc_member_id,
                                    title, category, priority, crew_size_target, created_at, sla_due_at)
        values ('T-9001', ca, sa, la, da, m_rep, m_poc, 'Pump tripping', 'Pump failure', 'high', 1, t0, t0 + interval '4 hours')
        returning id into t1;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, poc_member_id,
                                    title, category, priority, created_at, sla_due_at)
        values ('T-9002', ca, sa, la, da, m_rep, m_poc, 'Flange leak', 'Leak', 'medium', t0 + interval '1 hour', t0 + interval '2 hours')
        returning id into t2;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title, created_at, sla_due_at)
        values ('T-9101', cb, sb, lb, db, m_rb, 'Other client issue', t0, t0 + interval '4 hours')
        returning id into tb;
    insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, title, created_at, sla_due_at)
        values ('T-9102', cb, sb, lb, db, m_rb, 'Other client follow-up', t0, t0 + interval '4 hours')
        returning id into tb2;

    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status, offered_at, responded_at)
        values (t1, ca, da, m_w1, 'crew_head', 'accepted', t0 + interval '1 minute', t0 + interval '2 minutes') returning id into o1;
    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status, reject_reason, offered_at, responded_at)
        values (t1, ca, da, m_w3, 'crew_member', 'rejected', 'On another job', t0 + interval '1 minute', t0 + interval '3 minutes') returning id into o2;
    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status, note, offered_at, responded_at)
        values (t1, ca, da, m_w2, 'crew_member', 'accepted', 'Offered after Deepak rejected', t0 + interval '3 minutes', t0 + interval '5 minutes') returning id into o3;

    insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, offer_id, role, joined_at)
        values (t1, ca, da, m_w1, o1, 'crew_head', t0 + interval '2 minutes'),
               (t1, ca, da, m_w2, o3, 'crew_member', t0 + interval '5 minutes');

    update public.fact_ticket set
        status = 'closed', root_cause = 'Worn bearing',
        started_at = t0 + interval '2 minutes', crew_formed_at = t0 + interval '5 minutes',
        crew_resolved_at = t0 + interval '122 minutes', closed_at = t0 + interval '152 minutes'
     where id = t1;
    -- Closure releases the crew; the views must still show who led it.
    update public.fact_crew_assignment set released_at = t0 + interval '152 minutes' where ticket_id = t1;

    insert into public.fact_ticket_review (ticket_id, client_id, reviewer_member_id, rating, created_at)
        values (t1, ca, m_poc, 4, t0 + interval '160 minutes');
    insert into public.fact_ticket_event (ticket_id, client_id, actor_member_id, actor_label, event_type, to_status, created_at)
        values (t1, ca, m_rep, 'A. Verma', 'created', 'forming_crew', t0);
    insert into public.notification (client_id, member_id, ticket_id, type, message)
        values (ca, m_w1, t1, 'crew_offer', 'Crew head offer for T-9001'),
               (ca, m_gone, t1, 'crew_offer', 'Sent before they left');

    -- Client B gets a row in every fact table, so tenant isolation is checked on each one.
    insert into public.fact_crew_offer (ticket_id, client_id, department_id, member_id, offered_role, status, offered_at, responded_at)
        values (tb, cb, db, m_wb, 'crew_member', 'accepted', t0 + interval '1 minute', t0 + interval '2 minutes') returning id into ob;
    insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, offer_id, role, joined_at)
        values (tb, cb, db, m_wb, ob, 'crew_member', t0 + interval '2 minutes');
    insert into public.fact_ticket_event (ticket_id, client_id, actor_member_id, actor_label, event_type, to_status, created_at)
        values (tb, cb, m_rb, 'Other Reporter', 'created', 'forming_crew', t0);
    insert into public.fact_ticket_review (ticket_id, client_id, reviewer_member_id, rating, created_at)
        values (tb, cb, m_rb, 2, t0 + interval '3 hours');
    insert into public.notification (client_id, member_id, ticket_id, type, message)
        values (cb, m_wb, tb, 'crew_offer', 'Crew offer for T-9101');

    -- One parent/child link inside each client.
    insert into public.ticket_dependency (parent_ticket_id, child_ticket_id, client_id) values (t1, t2, ca), (tb, tb2, cb);

    -- Stands in for a helper someone adds to private in a later step.
    create function private.zz_rls_probe() returns int language sql as 'select 1';

    -- ---------------------------------------------------- read checks (value)
    for c in
        select * from (values
        -- founder: every client
        ('founder',  'authenticated', u_founder, $q$select count(*) from public.v_founder_overview where client_id in ('C901', 'C902')$q$, '2'),
        ('founder',  'authenticated', u_founder, $q$select count(*) from public.fact_ticket where ref like 'T-9%'$q$, '4'),
        ('founder',  'authenticated', u_founder, $q$select count(*) from public.ticket_dependency$q$, '2'),
        ('founder',  'authenticated', u_founder, $q$select count(*) from public.dim_client where code like 'C9%'$q$, '2'),
        ('founder',  'authenticated', u_founder, $q$select count(*) from public.founder where full_name = 'Test Founder'$q$, '1'),
        ('founder overview C901', 'authenticated', u_founder,
            $q$select concat_ws('|', sites, departments, workers, crew_head_eligible, available_now, tickets_raised,
                  tickets_resolved, open_tickets, resolution_rate, avg_crew_form_min, avg_resolve_hrs, offer_accept_rate,
                  sla_breach_rate, reopen_rate, escalation_rate, avg_rating, busiest_department, plan, status)
               from public.v_founder_overview where client_id = 'C901'$q$,
            '1|1|4|1|2|2|1|1|0.5000|5.00|2.53|0.6667|0.0000|0.0000|0.0000|4.00|Maintenance|Pro|Active'),
        -- client admin and POC: their own client only, never the founder view
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.v_founder_overview$q$, '0'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.fact_ticket$q$, '2'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.dim_client$q$, '1'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.fact_crew_offer$q$, '3'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.dim_member where code = 'M011'$q$, '1'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.founder$q$, '0'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.fact_crew_assignment$q$, '2'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.fact_ticket_event$q$, '1'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.fact_ticket_review$q$, '1'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.ticket_dependency$q$, '1'),
        ('admin',    'authenticated', u_admin, $q$select count(*) from public.notification$q$, '0'),
        ('admin dashboard T-9001', 'authenticated', u_admin,
            $q$select concat_ws('|', client_id, site, location, department, priority, issue, raised_by, status, sla_target_hrs,
                  sla_met, crew_form_min, resolve_hrs, poc_verify_lag_min, crew_head_id, crew_head_name, crew_size_target,
                  members_accepted, offers_rejected_or_expired, poc_name, reopen_count, root_cause, rating)
               from public.v_client_dashboard where ticket_id = 'T-9001'$q$,
            'C901|Plant A|Reactor bay|Maintenance|High|Pump tripping|A. Verma (shift lead)|Closed|4.00|Yes|5.00|2.53|30.00|M011|Ravi Head|1|1|1|Priya POC|0|Worn bearing|4.0'),
        ('admin dashboard T-9002', 'authenticated', u_admin,
            $q$select status || '|' || sla_met || '|' || coalesce(crew_head_id, '-') from public.v_client_dashboard where ticket_id = 'T-9002'$q$,
            'Forming crew|No (overdue)|-'),
        ('admin department summary', 'authenticated', u_admin,
            $q$select string_agg(concat_ws('|', department, tickets, closed, open, avg_crew_form_min, avg_resolve_hrs, sla_met_rate,
                  workers, crew_head_eligible, available_now, client_id), ',') from public.v_client_department_summary$q$,
            'Maintenance|2|1|1|5.00|2.53|1.0000|4|1|2|C901'),
        ('admin worker summary', 'authenticated', u_admin,
            $q$select string_agg(concat_ws(':', member_id, member_name, can_lead, offers_received, accepted, rejected_or_expired,
                  acceptance_rate, times_crew_head, times_crew_member, avg_response_min, total_work_hrs, avg_rating),
                  ',' order by member_id) from public.v_crew_worker_summary$q$,
            'M011:Ravi Head:Yes:1:1:0:1.0000:1:0:1.00:2.00:4.00,M012:Suresh Crew:No:1:1:0:1.0000:0:1:2.00:1.95:4.00,M013:Deepak Busy:No:1:0:1:0.0000:0:0:2.00:0'),
        ('admin logbook', 'authenticated', u_admin, $q$select count(*) from public.v_crew_logbook$q$, '3'),
        ('poc',      'authenticated', u_poc,   $q$select count(*) from public.fact_ticket$q$, '2'),
        ('poc',      'authenticated', u_poc,   $q$select count(*) from public.v_client_dashboard$q$, '2'),
        -- crew head worker: only tickets they were offered or crewed
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.fact_ticket$q$, '1'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.fact_crew_offer$q$, '1'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.fact_crew_assignment$q$, '2'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.notification$q$, '1'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.v_founder_overview$q$, '0'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.ticket_dependency$q$, '1'),
        -- management views are for founders, admins and POCs only
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.v_client_dashboard$q$, '0'),
        ('w1',       'authenticated', u_w1,    $q$select count(*) from public.v_client_department_summary$q$, '0'),
        ('w1 logbook', 'authenticated', u_w1,
            $q$select string_agg(concat_ws('|', ticket_id, issue, site, location, priority, ticket_crew_head, member_id, member_name,
                  can_lead, offered_role, offer_response, final_role, response_min, work_hrs, crew_size_on_ticket, ticket_status,
                  rating, client_id, department), ',') from public.v_crew_logbook$q$,
            'T-9001|Pump tripping|Plant A|Reactor bay|High|Ravi Head|M011|Ravi Head|Yes|Crew head|Accepted|Crew head|1.00|2.00|2|Closed|4.0|C901|Maintenance'),
        ('w2 logbook note', 'authenticated', u_w2,
            $q$select string_agg(concat_ws('|', member_id, final_role, work_hrs, note), ',') from public.v_crew_logbook$q$,
            'M012|Crew member|1.95|Offered after Deepak rejected'),
        ('w3 rejected', 'authenticated', u_w3,
            $q$select string_agg(concat_ws('|', member_id, offer_response, coalesce(final_role, '-'), coalesce(work_hrs::text, '-'),
                  coalesce(rating::text, '-'), note), ',') from public.v_crew_logbook$q$,
            'M013|Rejected|-|-|-|On another job'),
        -- uninvolved worker: sees the company directory, no tickets
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.fact_ticket$q$, '0'),
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.fact_crew_offer$q$, '0'),
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.v_crew_logbook$q$, '0'),
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.notification$q$, '0'),
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.dim_member$q$, '8'),
        ('w4',       'authenticated', u_w4,    $q$select count(*) from public.ticket_dependency$q$, '0'),
        -- reporter: tickets they raised, and the crew working on them
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.fact_ticket$q$, '2'),
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.fact_crew_offer$q$, '0'),
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.fact_crew_assignment$q$, '2'),
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.fact_ticket_event$q$, '1'),
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.v_client_dashboard$q$, '0'),
        ('reporter', 'authenticated', u_rep,   $q$select count(*) from public.v_client_department_summary$q$, '0'),
        -- another client's worker: nothing of client A
        ('other client', 'authenticated', u_wb, $q$select string_agg(ref, ',') from public.fact_ticket$q$, 'T-9101'),
        ('other client', 'authenticated', u_wb, $q$select string_agg(t.ref, ',') from public.fact_crew_offer o join public.fact_ticket t on t.id = o.ticket_id$q$, 'T-9101'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.fact_crew_assignment$q$, '1'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.fact_ticket_event$q$, '1'),
        ('other client', 'authenticated', u_wb, $q$select string_agg(rating::text, ',') from public.fact_ticket_review$q$, '2'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.notification$q$, '1'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.ticket_dependency$q$, '1'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.v_crew_logbook where client_id = 'C901'$q$, '0'),
        ('other client', 'authenticated', u_wb, $q$select string_agg(code, ',') from public.dim_client$q$, 'C902'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.dim_site$q$, '1'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.dim_member where full_name in ('Ravi Head', 'Asha Admin')$q$, '0'),
        ('other client', 'authenticated', u_wb, $q$select count(*) from public.department_sla$q$, '1'),
        -- deactivated admin: locked out of everything, including their old notification
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.fact_ticket$q$, '0'),
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.dim_client$q$, '0'),
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.dim_member$q$, '0'),
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.fact_crew_offer$q$, '0'),
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.notification$q$, '0'),
        ('former admin', 'authenticated', u_gone, $q$select count(*) from public.v_client_dashboard$q$, '0'),
        -- signed in, but not a founder and not a member of any client
        ('stranger', 'authenticated', u_stranger, $q$select count(*) from public.dim_client$q$, '0'),
        ('stranger', 'authenticated', u_stranger, $q$select count(*) from public.fact_ticket$q$, '0'),
        ('stranger', 'authenticated', u_stranger, $q$select (count(*) > 0)::text from public.dim_date$q$, 'true'),
        -- the backend (service role) sees everything, including the founder view
        ('service_role', 'service_role', null::uuid, $q$select count(*) from public.v_founder_overview where client_id in ('C901', 'C902')$q$, '2'),
        ('service_role', 'service_role', null::uuid, $q$select count(*) from public.v_client_dashboard where ticket_id like 'T-9%'$q$, '4'),
        -- the five views: read-only for signed-in users, invisible to anon
        ('view grants', 'authenticated', u_admin,
            $q$select concat_ws('|',
                  bool_and(has_table_privilege('authenticated', v, 'SELECT')),
                  bool_or(has_table_privilege('authenticated', v, 'INSERT, UPDATE, DELETE, TRUNCATE')),
                  bool_or(has_table_privilege('anon', v, 'SELECT, INSERT, UPDATE, DELETE')))
               from unnest(array['public.v_founder_overview', 'public.v_client_dashboard', 'public.v_client_department_summary',
                                 'public.v_crew_logbook', 'public.v_crew_worker_summary']) as v$q$,
            't|f|f'),
        -- a function added to private later starts closed: no EXECUTE for signed-in users
        ('new private function', 'authenticated', u_admin,
            $q$select has_function_privilege('authenticated', 'private.zz_rls_probe()', 'EXECUTE')::text$q$, 'false')
        ) v(label, db_role, uid, q, expected)
    loop
        total := total + 1;
        begin
            perform set_config('request.jwt.claims',
                json_build_object('sub', c.uid, 'role', c.db_role)::text, true);
            execute format('set local role %I', c.db_role);
            execute c.q into got;
            execute 'reset role';
            if got is distinct from c.expected then
                failed := failed || format('[%s] got %L, expected %L', c.label, got, c.expected);
            else
                passed := passed + 1;
            end if;
        exception when others then
            failed := failed || format('[%s] error %s: %s', c.label, sqlstate, sqlerrm);
        end;
    end loop;

    -- ---------------------------------------------------- must-fail checks
    for c in
        select * from (values
        ('anon reads tickets',          'anon',          null::uuid, $q$select count(*) from public.fact_ticket$q$,        '42501'),
        ('anon reads founder view',     'anon',          null::uuid, $q$select count(*) from public.v_founder_overview$q$, '42501'),
        ('anon reads client view',      'anon',          null::uuid, $q$select count(*) from public.v_client_dashboard$q$, '42501'),
        ('admin writes a ticket',       'authenticated', u_admin,
            $q$insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, created_date_key, title)
               values ('T-X', 1, 1, 1, 1, 1, 20261201, 'x')$q$, '42501'),
        -- A joined view is not updatable at all (55000), and it has no UPDATE grant either (checked above).
        ('admin edits through a view',  'authenticated', u_admin, $q$update public.v_client_dashboard set issue = 'x'$q$, '55000'),
        ('admin reads report keys',     'authenticated', u_admin, $q$select count(*) from public.report_key$q$,         '42501'),
        ('admin reads chat state',      'authenticated', u_admin, $q$select count(*) from public.conversation_state$q$, '42501'),
        ('worker runs a trigger fn',    'authenticated', u_w1,    $q$select private.touch_updated_at()$q$,             '42501')
        ) v(label, db_role, uid, q, expected)
    loop
        total := total + 1;
        begin
            perform set_config('request.jwt.claims',
                json_build_object('sub', c.uid, 'role', c.db_role)::text, true);
            execute format('set local role %I', c.db_role);
            execute c.q;
            execute 'reset role';
            failed := failed || format('[%s] succeeded, expected error %s', c.label, c.expected);
        exception when others then
            if sqlstate = c.expected then
                passed := passed + 1;
            else
                failed := failed || format('[%s] error %s (%s), expected %s', c.label, sqlstate, sqlerrm, c.expected);
            end if;
        end;
    end loop;

    if cardinality(failed) = 0 then
        raise exception 'RLS CHECKS PASSED: % of %', passed, total;
    else
        raise exception 'RLS CHECKS FAILED: % of % passed. %', passed, total, array_to_string(failed, ' || ');
    end if;
end $$;
