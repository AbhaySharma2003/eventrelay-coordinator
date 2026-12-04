-- EventRelay demo seed (build step 3).
--
-- Acme Chemicals Ltd (C001) gets everything the sample workbook shows
-- (docs/plans/2026-12-03-pov-sample-exports.xlsx): two plants, five departments,
-- 62 workers (the named crew M011 to M051 plus numbered placeholder crew), the
-- reporters and POCs, the SLA table, and tickets T-1001 to T-1012 with every
-- crew offer, crew seat, rating, event and notification behind them. Timestamps
-- are the workbook's (India time), so v_client_dashboard and v_crew_logbook
-- reproduce the Client POV and Crew POV sheets.
--
-- C002 to C005 get only their profile, sites, departments and workforce, so the
-- founder view has five rows. Their ticket numbers in the workbook are
-- illustrative and are not seeded.
--
-- Load it once into an empty database (the Supabase CLI runs it on
-- `supabase db reset`; it can also be pasted into the SQL editor). It refuses
-- to run twice. Check it with: python scripts/compare_workbook.py

do $$
begin
    if exists (select 1 from public.dim_client where code = 'C001') then
        raise exception 'Seed already loaded: client C001 exists';
    end if;
end $$;

-- ---------------------------------------------------------------- clients
insert into public.dim_client (code, name, sector, size_band, plan, status, onboarded_on) values
    ('C001', 'Acme Chemicals Ltd',   'Chemicals',         '500-1000', 'pro',        'active',     '2026-11-15'),
    ('C002', 'Narmada Fertilizers',  'Fertilizers',       '1000+',    'enterprise', 'active',     '2026-11-20'),
    ('C003', 'Grand Horizon Venues', 'Events and venues', '50-200',   'starter',    'active',     '2026-11-25'),
    ('C004', 'Konkan Pharma',        'Pharmaceuticals',   '200-500',  'pro',        'active',     '2026-11-28'),
    ('C005', 'Vardhan Steel',        'Metals',            '1000+',    'enterprise', 'onboarding', '2026-12-01');

-- ---------------------------------------------------------------- sites
insert into public.dim_site (client_id, code, name, site_type, environment, city)
select c.id, s.code, s.name, s.site_type, s.environment, s.city
  from (values
    ('C001', 'DAH', 'Dahej Plant',       'plant',     'hazardous', 'Dahej'),
    ('C001', 'TAL', 'Taloja Plant',      'plant',     'hazardous', 'Taloja'),
    ('C002', 'KAN', 'Kandla Plant',      'plant',     'hazardous', 'Kandla'),
    ('C002', 'HAZ', 'Hazira Plant',      'plant',     'hazardous', 'Hazira'),
    ('C002', 'VAD', 'Vadodara Depot',    'warehouse', 'standard',  'Vadodara'),
    ('C003', 'HAL', 'Main Hall',         'venue',     'standard',  'Mumbai'),
    ('C003', 'LAW', 'Garden Lawn',       'venue',     'standard',  'Mumbai'),
    ('C003', 'BAL', 'Ballroom',          'venue',     'standard',  'Pune'),
    ('C003', 'EXP', 'Expo Centre',       'venue',     'standard',  'Pune'),
    ('C004', 'TAR', 'Tarapur Plant',     'plant',     'hazardous', 'Tarapur'),
    ('C005', 'RAI', 'Raigad Works',      'plant',     'hazardous', 'Raigad'),
    ('C005', 'JAL', 'Jalna Works',       'plant',     'hazardous', 'Jalna')
  ) s(client, code, name, site_type, environment, city)
  join public.dim_client c on c.code = s.client;

-- Acme's locations (the ones its tickets use).
insert into public.dim_location (client_id, site_id, name, position)
select s.client_id, s.id, l.name, l.position
  from (values
    ('DAH', 'Reactor bay 1', 1), ('DAH', 'Reactor bay 2', 2), ('DAH', 'Tank farm', 3),
    ('DAH', 'Packaging line 1', 4), ('DAH', 'Packaging line 2', 5), ('DAH', 'Warehouse B', 6),
    ('DAH', 'Control room', 7),
    ('TAL', 'Boiler house', 1), ('TAL', 'Cooling tower', 2), ('TAL', 'QC lab', 3), ('TAL', 'Warehouse A', 4)
  ) l(site, name, position)
  join public.dim_site s on s.code = l.site
  join public.dim_client c on c.id = s.client_id and c.code = 'C001';

-- ---------------------------------------------------------------- departments
insert into public.dim_department (client_id, code, name, handles, keywords, default_crew_size)
select c.id, d.code, d.name, d.handles, d.keywords::jsonb, d.crew_size
  from (values
    ('MNT', 'Maintenance', 'Pumps, motors, conveyors, leaks and other mechanical faults',
            '["pump", "motor", "conveyor", "leak", "bearing", "flange"]', 3),
    ('SAF', 'Safety',      'Gas alarms, fire systems and other safety alerts',
            '["gas", "alarm", "h2s", "fire", "sprinkler"]', 3),
    ('UTL', 'Utilities',   'Steam, cooling water, compressed air and power',
            '["steam", "boiler", "cooling tower", "pressure", "vibration"]', 2),
    ('QA',  'Quality',     'Batch deviations and lab results',
            '["batch", "spec", "deviation", "viscosity", "lab"]', 2),
    ('LOG', 'Logistics',   'Dispatch, forklifts and inventory',
            '["dispatch", "forklift", "inventory", "pallet"]', 1)
  ) d(code, name, handles, keywords, crew_size)
  cross join public.dim_client c
 where c.code = 'C001';

insert into public.dim_department (client_id, code, name)
select c.id, d.code, d.name
  from (values
    ('C002', 'MNT', 'Maintenance'), ('C002', 'SAF', 'Safety'), ('C002', 'UTL', 'Utilities'),
    ('C002', 'QA', 'Quality'), ('C002', 'LOG', 'Logistics'), ('C002', 'PRD', 'Production'),
    ('C002', 'INS', 'Instrumentation'),
    ('C003', 'FAC', 'Facilities'), ('C003', 'AVT', 'AV and IT'), ('C003', 'HSK', 'Housekeeping'),
    ('C003', 'SEC', 'Security'),
    ('C004', 'MNT', 'Maintenance'), ('C004', 'QA', 'Quality'), ('C004', 'UTL', 'Utilities'),
    ('C004', 'SAF', 'Safety'), ('C004', 'PRD', 'Production'), ('C004', 'WHS', 'Warehouse'),
    ('C005', 'PRD', 'Production'), ('C005', 'MNT', 'Maintenance'), ('C005', 'ELE', 'Electrical'),
    ('C005', 'SAF', 'Safety'), ('C005', 'UTL', 'Utilities'), ('C005', 'QA', 'Quality'),
    ('C005', 'LOG', 'Logistics'), ('C005', 'INS', 'Instrumentation')
  ) d(client, code, name)
  join public.dim_client c on c.code = d.client;

-- Acme's SLA targets in minutes (the workbook's sla_target_hrs come from these).
insert into public.department_sla (department_id, priority, target_minutes)
select d.id, s.priority, s.target_minutes
  from (values
    ('MNT', 'low', 480), ('MNT', 'medium', 360), ('MNT', 'high', 240), ('MNT', 'critical', 120),
    ('SAF', 'low', 240), ('SAF', 'medium', 180), ('SAF', 'high', 120), ('SAF', 'critical', 60),
    ('UTL', 'low', 480), ('UTL', 'medium', 360), ('UTL', 'high', 240), ('UTL', 'critical', 120),
    ('QA',  'low', 960), ('QA',  'medium', 720), ('QA',  'high', 480), ('QA',  'critical', 240),
    ('LOG', 'low', 480), ('LOG', 'medium', 240), ('LOG', 'high', 120), ('LOG', 'critical', 60)
  ) s(dept, priority, target_minutes)
  join public.dim_department d on d.code = s.dept
  join public.dim_client c on c.id = d.client_id and c.code = 'C001';

-- ---------------------------------------------------------------- Acme people
-- Named people from the workbook: crew (M0xx), reporters (R0x), plant POCs (P0x).
insert into public.dim_member (client_id, department_id, code, full_name, job_title, role, can_lead, rank)
select c.id, d.id, m.code, m.full_name, m.job_title, m.role, m.can_lead, m.rank
  from (values
    ('MNT', 'M011', 'Ravi Kumar',     null,              'worker',   true,  1),
    ('MNT', 'M012', 'Suresh Patil',   null,              'worker',   false, 3),
    ('MNT', 'M013', 'Deepak Yadav',   null,              'worker',   false, 4),
    ('MNT', 'M014', 'Anil Joshi',     null,              'worker',   false, 5),
    ('MNT', 'M015', 'Farhan Sheikh',  null,              'worker',   false, 6),
    ('MNT', 'M016', 'Vikram Singh',   null,              'worker',   false, 7),
    ('MNT', 'M017', 'Meera Kulkarni', null,              'worker',   true,  2),
    ('SAF', 'M021', 'Neha Iyer',      null,              'worker',   true,  1),
    ('SAF', 'M022', 'Karan Malhotra', null,              'worker',   true,  2),
    ('UTL', 'M031', 'Arjun Mehta',    null,              'worker',   true,  1),
    ('UTL', 'M032', 'Rohit Das',      null,              'worker',   true,  2),
    ('QA',  'M041', 'Pooja Shah',     null,              'worker',   true,  1),
    ('LOG', 'M051', 'Imran Khan',     null,              'worker',   true,  1),
    (null,  'R01',  'A. Verma',       'shift lead',      'reporter', false, 0),
    (null,  'R02',  'R. Nair',        'operator',        'reporter', false, 0),
    (null,  'R03',  'M. Gupta',       'operator',        'reporter', false, 0),
    (null,  'R04',  'S. Pillai',      'QC analyst',      'reporter', false, 0),
    (null,  'R05',  'K. Bose',        'dispatch',        'reporter', false, 0),
    (null,  'P01',  'Sanjay Rao',     'Dahej plant POC', 'poc',      false, 0),
    (null,  'P02',  'Kavita Desai',   'Taloja plant POC','poc',      false, 0)
  ) m(dept, code, full_name, job_title, role, can_lead, rank)
  cross join public.dim_client c
  left join public.dim_department d on d.client_id = c.id and d.code = m.dept
 where c.code = 'C001';

-- Numbered placeholder crew, so each department has the workbook's headcount:
-- Maintenance 18 (4 can lead), Safety 10 (3), Utilities 12 (2), Quality 8 (2), Logistics 14 (1).
insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead, rank)
select d.client_id, d.id, 'M' || f.prefix || lpad(g::text, 2, '0'), f.label || ' crew ' || lpad(g::text, 2, '0'),
       'worker', g <= f.extra_leads, 10 + g
  from (values
    ('MNT', '11', 11, 2, 'Maintenance'), ('SAF', '12', 8, 1, 'Safety'), ('UTL', '13', 10, 0, 'Utilities'),
    ('QA',  '14',  7, 1, 'Quality'),     ('LOG', '15', 13, 0, 'Logistics')
  ) f(dept, prefix, how_many, extra_leads, label)
  join public.dim_department d on d.code = f.dept
  join public.dim_client c on c.id = d.client_id and c.code = 'C001'
  cross join lateral generate_series(1, f.how_many) g;

-- On shift right now: Maintenance 11, Safety 6, Utilities 7, Quality 5, Logistics 9 (named crew first).
update public.dim_member m
   set availability = case when r.n <= a.on_shift then 'on_shift' else 'off' end
  from (select x.id, x.department_id, row_number() over (partition by x.department_id order by x.code) as n
          from public.dim_member x where x.role = 'worker') r
  join public.dim_department d on d.id = r.department_id
  join public.dim_client c on c.id = d.client_id and c.code = 'C001'
  join (values ('MNT', 11), ('SAF', 6), ('UTL', 7), ('QA', 5), ('LOG', 9)) a(dept, on_shift) on a.dept = d.code
 where m.id = r.id;

-- ---------------------------------------------------------------- other clients' workforce
-- Workers spread across each client's departments: total, how many can lead, how many on shift.
with depts as (
    select d.id, d.client_id, d.name,
           row_number() over (partition by d.client_id order by d.code) - 1 as ord,
           count(*) over (partition by d.client_id) as how_many
      from public.dim_department d
)
insert into public.dim_member (client_id, department_id, code, full_name, role, can_lead, availability, rank)
select c.id, d.id, 'W' || lpad(g::text, 3, '0'), d.name || ' crew ' || lpad(g::text, 3, '0'), 'worker',
       g <= w.leads, case when g <= w.on_shift then 'on_shift' else 'off' end, g
  from (values ('C002', 158, 24, 91), ('C003', 34, 8, 22), ('C004', 97, 15, 54), ('C005', 190, 20, 120)
       ) w(client, total, leads, on_shift)
  join public.dim_client c on c.code = w.client
  cross join lateral generate_series(1, w.total) g
  join depts d on d.client_id = c.id and d.ord = (g - 1) % d.how_many;

-- ---------------------------------------------------------------- Acme tickets
create temp table seed_ticket (
    ref text, site text, location text, dept text, category text, priority text, title text,
    reporter text, poc text, crew_size_target int, created_at timestamptz, crew_formed_at timestamptz,
    crew_resolved_at timestamptz, closed_at timestamptz, status text, reopen_count int, root_cause text, rating int
);
insert into seed_ticket values
    ('T-1001', 'DAH', 'Reactor bay 2',    'MNT', 'Pump failure',       'high',     'Coolant pump P-204 tripping',
     'R01', 'P01', 3, '2026-12-01 08:12+05:30', '2026-12-01 08:19+05:30', '2026-12-01 10:05+05:30', '2026-12-01 10:30+05:30', 'closed', 0, 'Worn bearing', 5),
    ('T-1002', 'DAH', 'Tank farm',        'SAF', 'Gas leak alarm',     'critical', 'H2S sensor alarm at tank T-7',
     'R02', 'P01', 3, '2026-12-01 11:40+05:30', '2026-12-01 11:45+05:30', '2026-12-01 12:25+05:30', '2026-12-01 12:40+05:30', 'closed', 0, 'Faulty sensor', 5),
    ('T-1003', 'TAL', 'Boiler house',     'UTL', 'Steam pressure',     'high',     'Low steam pressure on line 3',
     'R03', 'P02', 2, '2026-12-01 14:05+05:30', '2026-12-01 14:20+05:30', '2026-12-01 17:10+05:30', '2026-12-01 17:55+05:30', 'closed', 0, 'Valve stuck', 4),
    ('T-1004', 'DAH', 'Packaging line 1', 'MNT', 'Conveyor jam',       'medium',   'Conveyor C-3 jamming',
     'R01', 'P01', 2, '2026-12-02 07:30+05:30', '2026-12-02 07:52+05:30', '2026-12-02 09:00+05:30', '2026-12-02 09:20+05:30', 'closed', 0, 'Misaligned belt', 4),
    ('T-1005', 'TAL', 'QC lab',           'QA',  'Batch deviation',    'high',     'Batch 4471 viscosity out of spec',
     'R04', 'P02', 2, '2026-12-02 09:15+05:30', '2026-12-02 09:40+05:30', '2026-12-02 13:30+05:30', '2026-12-02 14:45+05:30', 'closed', 0, 'Raw material variance', 3),
    ('T-1006', 'DAH', 'Warehouse B',      'LOG', 'Dispatch delay',     'medium',   'Forklift unavailable for dispatch',
     'R05', 'P01', 1, '2026-12-02 10:00+05:30', '2026-12-02 10:35+05:30', '2026-12-02 11:20+05:30', '2026-12-02 11:30+05:30', 'closed', 0, 'Battery not charged', 4),
    ('T-1007', 'DAH', 'Reactor bay 2',    'MNT', 'Pump failure',       'critical', 'Pump P-204 tripped again',
     'R01', 'P01', 3, '2026-12-02 15:10+05:30', '2026-12-02 15:14+05:30', '2026-12-02 18:40+05:30', '2026-12-02 20:05+05:30', 'closed', 1, 'Worn bearing', 2),
    ('T-1008', 'TAL', 'Cooling tower',    'UTL', 'Vibration',          'medium',   'Cooling tower fan vibration',
     'R03', 'P02', 2, '2026-12-03 06:45+05:30', '2026-12-03 07:05+05:30', '2026-12-03 09:15+05:30', '2026-12-03 09:30+05:30', 'closed', 0, 'Loose mount', 5),
    ('T-1009', 'DAH', 'Control room',     'SAF', 'Fire system',        'high',     'Sprinkler panel fault light',
     'R02', 'P01', 2, '2026-12-03 08:20+05:30', '2026-12-03 08:24+05:30', '2026-12-03 09:05+05:30', null, 'awaiting_poc', 0, 'Loose terminal', null),
    ('T-1010', 'DAH', 'Packaging line 2', 'MNT', 'Motor overheating',  'high',     'Motor M-12 overheating',
     'R01', 'P01', 3, '2026-12-03 10:10+05:30', '2026-12-03 10:18+05:30', null, null, 'in_progress', 0, null, null),
    ('T-1011', 'TAL', 'Warehouse A',      'LOG', 'Inventory mismatch', 'low',      'Pallet count mismatch in bay 4',
     'R05', 'P02', 1, '2026-12-03 11:00+05:30', null, null, null, 'forming_crew', 0, null, null),
    ('T-1012', 'DAH', 'Reactor bay 1',    'MNT', 'Leak',               'high',     'Flange leak on line R1-6',
     'R01', 'P01', 2, '2026-12-03 11:30+05:30', '2026-12-03 11:35+05:30', null, null, 'in_progress', 0, null, null);

insert into public.fact_ticket (ref, client_id, site_id, location_id, department_id, raised_by_member_id, poc_member_id,
                                title, category, priority, crew_size_target, root_cause, created_at, sla_due_at)
select t.ref, c.id, s.id, l.id, d.id, r.id, p.id, t.title, t.category, t.priority, t.crew_size_target, t.root_cause,
       t.created_at, t.created_at + make_interval(mins => sla.target_minutes)
  from seed_ticket t
  join public.dim_client c      on c.code = 'C001'
  join public.dim_site s        on s.client_id = c.id and s.code = t.site
  join public.dim_location l    on l.site_id = s.id and l.name = t.location
  join public.dim_department d  on d.client_id = c.id and d.code = t.dept
  join public.department_sla sla on sla.department_id = d.id and sla.priority = t.priority
  join public.dim_member r      on r.client_id = c.id and r.code = t.reporter
  join public.dim_member p      on p.client_id = c.id and p.code = t.poc
 order by t.created_at;

-- ---------------------------------------------------------------- crew offers
-- Ids 2001 to 2021 are the workbook's logbook rows L-2001 to L-2021 (Maintenance);
-- 2022 onwards are the crews of the other departments' tickets.
create temp table seed_offer (
    id bigint, ref text, member text, offered_role text, status text, offered_at timestamptz,
    responded_at timestamptz, expires_at timestamptz, reject_reason text, note text
);
insert into seed_offer values
    (2001, 'T-1001', 'M011',  'crew_head',   'accepted', '2026-12-01 08:13+05:30', '2026-12-01 08:14+05:30', null, null, null),
    (2002, 'T-1001', 'M012',  'crew_member', 'accepted', '2026-12-01 08:13+05:30', '2026-12-01 08:16+05:30', null, null, null),
    (2003, 'T-1001', 'M013',  'crew_member', 'rejected', '2026-12-01 08:13+05:30', '2026-12-01 08:15+05:30', null, 'On another job', null),
    (2004, 'T-1001', 'M014',  'crew_member', 'accepted', '2026-12-01 08:15+05:30', '2026-12-01 08:17+05:30', null, null, 'Offered after Deepak rejected'),
    (2005, 'T-1001', 'M015',  'crew_member', 'accepted', '2026-12-01 08:13+05:30', '2026-12-01 08:19+05:30', null, null, 'Replaced bearing'),
    (2006, 'T-1004', 'M017',  'crew_head',   'accepted', '2026-12-02 07:31+05:30', '2026-12-02 07:35+05:30', null, null, null),
    (2007, 'T-1004', 'M015',  'crew_member', 'accepted', '2026-12-02 07:31+05:30', '2026-12-02 07:40+05:30', null, null, 'Realigned belt'),
    (2008, 'T-1004', 'M016',  'crew_member', 'accepted', '2026-12-02 07:31+05:30', '2026-12-02 07:52+05:30', null, null, null),
    (2009, 'T-1007', 'M011',  'crew_head',   'accepted', '2026-12-02 15:11+05:30', '2026-12-02 15:12+05:30', null, null, 'Same pump as T-1001'),
    (2010, 'T-1007', 'M012',  'crew_member', 'accepted', '2026-12-02 15:11+05:30', '2026-12-02 15:13+05:30', null, null, null),
    (2011, 'T-1007', 'M014',  'crew_member', 'accepted', '2026-12-02 15:11+05:30', '2026-12-02 15:13+05:30', null, null, null),
    (2012, 'T-1007', 'M016',  'crew_member', 'accepted', '2026-12-02 15:11+05:30', '2026-12-02 15:14+05:30', null, null, 'Root cause: bad bearing batch'),
    (2013, 'T-1010', 'M011',  'crew_head',   'expired',  '2026-12-03 10:11+05:30', null, '2026-12-03 10:16+05:30', null, 'No reply in 5 min: head role moved to Meera'),
    (2014, 'T-1010', 'M017',  'crew_head',   'accepted', '2026-12-03 10:16+05:30', '2026-12-03 10:17+05:30', null, null, null),
    (2015, 'T-1010', 'M014',  'crew_member', 'accepted', '2026-12-03 10:11+05:30', '2026-12-03 10:13+05:30', null, null, null),
    (2016, 'T-1010', 'M013',  'crew_member', 'rejected', '2026-12-03 10:11+05:30', '2026-12-03 10:12+05:30', null, 'Shift ending', null),
    (2017, 'T-1010', 'M015',  'crew_member', 'accepted', '2026-12-03 10:12+05:30', '2026-12-03 10:14+05:30', null, null, null),
    (2018, 'T-1010', 'M012',  'crew_member', 'accepted', '2026-12-03 10:12+05:30', '2026-12-03 10:18+05:30', null, null, 'Offered after Deepak rejected'),
    (2019, 'T-1012', 'M011',  'crew_head',   'accepted', '2026-12-03 11:31+05:30', '2026-12-03 11:32+05:30', null, null, null),
    (2020, 'T-1012', 'M016',  'crew_member', 'accepted', '2026-12-03 11:31+05:30', '2026-12-03 11:33+05:30', null, null, null),
    (2021, 'T-1012', 'M013',  'crew_member', 'accepted', '2026-12-03 11:31+05:30', '2026-12-03 11:35+05:30', null, null, null),
    (2022, 'T-1002', 'M021',  'crew_head',   'accepted', '2026-12-01 11:41+05:30', '2026-12-01 11:42+05:30', null, null, null),
    (2023, 'T-1002', 'M1201', 'crew_member', 'accepted', '2026-12-01 11:41+05:30', '2026-12-01 11:43+05:30', null, null, null),
    (2024, 'T-1002', 'M1202', 'crew_member', 'accepted', '2026-12-01 11:41+05:30', '2026-12-01 11:44+05:30', null, null, null),
    (2025, 'T-1002', 'M1203', 'crew_member', 'accepted', '2026-12-01 11:41+05:30', '2026-12-01 11:45+05:30', null, null, null),
    (2026, 'T-1003', 'M031',  'crew_head',   'accepted', '2026-12-01 14:06+05:30', '2026-12-01 14:08+05:30', null, null, null),
    (2027, 'T-1003', 'M1301', 'crew_member', 'accepted', '2026-12-01 14:06+05:30', '2026-12-01 14:12+05:30', null, null, null),
    (2028, 'T-1003', 'M1303', 'crew_member', 'rejected', '2026-12-01 14:06+05:30', '2026-12-01 14:09+05:30', null, 'Working on line 1', null),
    (2029, 'T-1003', 'M1302', 'crew_member', 'accepted', '2026-12-01 14:10+05:30', '2026-12-01 14:20+05:30', null, null, 'Offered after a rejection'),
    (2030, 'T-1005', 'M041',  'crew_head',   'accepted', '2026-12-02 09:16+05:30', '2026-12-02 09:20+05:30', null, null, null),
    (2031, 'T-1005', 'M1401', 'crew_member', 'accepted', '2026-12-02 09:16+05:30', '2026-12-02 09:30+05:30', null, null, null),
    (2032, 'T-1005', 'M1402', 'crew_member', 'accepted', '2026-12-02 09:16+05:30', '2026-12-02 09:40+05:30', null, null, null),
    (2033, 'T-1006', 'M051',  'crew_head',   'accepted', '2026-12-02 10:01+05:30', '2026-12-02 10:05+05:30', null, null, null),
    (2034, 'T-1006', 'M1501', 'crew_member', 'rejected', '2026-12-02 10:01+05:30', '2026-12-02 10:08+05:30', null, 'On a delivery run', null),
    (2035, 'T-1006', 'M1502', 'crew_member', 'expired',  '2026-12-02 10:08+05:30', null, '2026-12-02 10:13+05:30', null, 'No reply in 5 min'),
    (2036, 'T-1006', 'M1503', 'crew_member', 'accepted', '2026-12-02 10:13+05:30', '2026-12-02 10:35+05:30', null, null, 'Offered after two misses'),
    (2037, 'T-1008', 'M032',  'crew_head',   'accepted', '2026-12-03 06:46+05:30', '2026-12-03 06:48+05:30', null, null, null),
    (2038, 'T-1008', 'M1301', 'crew_member', 'accepted', '2026-12-03 06:46+05:30', '2026-12-03 06:55+05:30', null, null, null),
    (2039, 'T-1008', 'M1303', 'crew_member', 'accepted', '2026-12-03 06:46+05:30', '2026-12-03 07:05+05:30', null, null, null),
    (2040, 'T-1009', 'M022',  'crew_head',   'accepted', '2026-12-03 08:21+05:30', '2026-12-03 08:22+05:30', null, null, null),
    (2041, 'T-1009', 'M1201', 'crew_member', 'accepted', '2026-12-03 08:21+05:30', '2026-12-03 08:23+05:30', null, null, null),
    (2042, 'T-1009', 'M1204', 'crew_member', 'accepted', '2026-12-03 08:21+05:30', '2026-12-03 08:24+05:30', null, null, null),
    (2043, 'T-1011', 'M051',  'crew_head',   'offered',  '2026-12-03 11:01+05:30', null, null, null, 'Waiting for a reply'),
    (2044, 'T-1011', 'M1501', 'crew_member', 'rejected', '2026-12-03 11:01+05:30', '2026-12-03 11:03+05:30', null, 'Off shift', null),
    (2045, 'T-1011', 'M1504', 'crew_member', 'offered',  '2026-12-03 11:04+05:30', null, null, null, null);

insert into public.fact_crew_offer (id, ticket_id, client_id, department_id, member_id, offered_role, status,
                                    reject_reason, note, offered_at, responded_at, expires_at)
overriding system value
select o.id, t.id, t.client_id, t.department_id, m.id, o.offered_role, o.status,
       o.reject_reason, o.note, o.offered_at, o.responded_at, o.expires_at
  from seed_offer o
  join public.fact_ticket t on t.ref = o.ref
  join public.dim_member m  on m.client_id = t.client_id and m.code = o.member
 order by o.id;
-- Keep the identity sequence ahead of the explicit ids.
select setval(pg_get_serial_sequence('public.fact_crew_offer', 'id'), (select max(id) from public.fact_crew_offer));

-- Every accepted offer is a crew seat, joined at the moment of acceptance.
insert into public.fact_crew_assignment (ticket_id, client_id, department_id, member_id, offer_id, role, joined_at)
select o.ticket_id, o.client_id, o.department_id, o.member_id, o.id, o.offered_role, o.responded_at
  from public.fact_crew_offer o
  join seed_offer s on s.id = o.id
 where o.status = 'accepted'
 order by o.responded_at;

-- Ticket milestones. Work starts when the crew head accepts.
update public.fact_ticket t
   set status           = s.status,
       started_at       = (select min(a.joined_at) from public.fact_crew_assignment a
                            where a.ticket_id = t.id and a.role = 'crew_head'),
       crew_formed_at   = s.crew_formed_at,
       crew_resolved_at = s.crew_resolved_at,
       closed_at        = s.closed_at,
       reopen_count     = s.reopen_count
  from seed_ticket s
 where s.ref = t.ref;

-- Closing a ticket releases its crew.
update public.fact_crew_assignment a
   set released_at = t.closed_at
  from public.fact_ticket t
  join seed_ticket s on s.ref = t.ref
 where a.ticket_id = t.id and t.status = 'closed';

-- POC ratings, given ten minutes after closing.
insert into public.fact_ticket_review (ticket_id, client_id, reviewer_member_id, rating, created_at)
select t.id, t.client_id, t.poc_member_id, s.rating, t.closed_at + interval '10 minutes'
  from seed_ticket s
  join public.fact_ticket t on t.ref = s.ref
 where s.rating is not null;

-- ---------------------------------------------------------------- audit trail
-- Status changes only. Offer answers live in fact_crew_offer, never here: workers
-- on a ticket can read its events, and a reject is private to the person.
-- T-1007 was resolved, reopened by the POC, then resolved again (reopen_count 1).
insert into public.fact_ticket_event (ticket_id, client_id, actor_member_id, actor_label, event_type,
                                      from_status, to_status, details, created_at)
select e.ticket_id, e.client_id, e.actor_member_id, coalesce(m.full_name, 'system'), e.event_type,
       e.from_status, e.to_status, e.details, e.created_at
  from (
    select t.id as ticket_id, t.client_id, t.raised_by_member_id as actor_member_id, 'created' as event_type,
           null as from_status, 'forming_crew' as to_status, jsonb_build_object('title', t.title) as details,
           t.created_at
      from public.fact_ticket t join seed_ticket s on s.ref = t.ref
    union all
    select t.id, t.client_id, a.member_id, 'crew_head_accepted', 'forming_crew', 'in_progress', '{}'::jsonb, t.started_at
      from public.fact_ticket t join seed_ticket s on s.ref = t.ref
      join public.fact_crew_assignment a on a.ticket_id = t.id and a.role = 'crew_head'
     where t.started_at is not null
    union all
    select t.id, t.client_id, a.member_id, 'crew_resolved', 'in_progress', 'awaiting_poc', '{}'::jsonb,
           timestamptz '2026-12-02 17:30+05:30'
      from public.fact_ticket t join public.fact_crew_assignment a on a.ticket_id = t.id and a.role = 'crew_head'
     where t.ref = 'T-1007'
    union all
    select t.id, t.client_id, t.poc_member_id, 'reopened', 'awaiting_poc', 'in_progress',
           jsonb_build_object('reason', 'Pump still tripping on restart'), timestamptz '2026-12-02 17:45+05:30'
      from public.fact_ticket t where t.ref = 'T-1007'
    union all
    select t.id, t.client_id, a.member_id, 'crew_resolved', 'in_progress', 'awaiting_poc', '{}'::jsonb, t.crew_resolved_at
      from public.fact_ticket t join seed_ticket s on s.ref = t.ref
      join public.fact_crew_assignment a on a.ticket_id = t.id and a.role = 'crew_head'
     where t.crew_resolved_at is not null
    union all
    select t.id, t.client_id, t.poc_member_id, 'closed', 'awaiting_poc', 'closed', '{}'::jsonb, t.closed_at
      from public.fact_ticket t join seed_ticket s on s.ref = t.ref
     where t.closed_at is not null
  ) e
  left join public.dim_member m on m.id = e.actor_member_id
 order by e.created_at, e.ticket_id;

-- One notification per crew offer; read when answered.
insert into public.notification (client_id, member_id, ticket_id, type, message, sent_at, read_at)
select o.client_id, o.member_id, o.ticket_id, 'crew_offer',
       case o.offered_role when 'crew_head' then 'Crew head' else 'Crew member' end || ' offer for ' || t.ref || ': ' || t.title,
       o.offered_at, o.responded_at
  from public.fact_crew_offer o
  join public.fact_ticket t on t.id = o.ticket_id
  join seed_offer s on s.id = o.id
 order by o.id;

drop table seed_offer;
drop table seed_ticket;
