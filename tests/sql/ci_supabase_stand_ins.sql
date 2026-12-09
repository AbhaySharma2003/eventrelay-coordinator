-- Stand-ins for the parts of Supabase that supabase/migrations relies on, so the
-- migrations and the Python tests can run on a plain Postgres (the GitHub
-- Actions postgres:17 service). Never run this on Supabase itself: the real
-- roles, auth.users and auth.uid() already exist there.
--
-- Covered: the anon / authenticated / service_role roles that grants and RLS
-- policies name, auth.users (referenced by foreign keys), and auth.uid() (used
-- by the RLS helper functions). Safe to run more than once.

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'anon') then
        create role anon nologin noinherit;
    end if;
    if not exists (select 1 from pg_roles where rolname = 'authenticated') then
        create role authenticated nologin noinherit;
    end if;
    if not exists (select 1 from pg_roles where rolname = 'service_role') then
        create role service_role nologin noinherit bypassrls;
    end if;
end
$$;

create schema if not exists auth;

create table if not exists auth.users (
    id uuid primary key default gen_random_uuid(),
    email text
);

-- Same contract as Supabase's auth.uid(): the signed-in user's id from the
-- request's JWT claims, or null when there is none.
create or replace function auth.uid() returns uuid
    language sql stable
as $$
    select nullif(
        coalesce(current_setting('request.jwt.claim.sub', true),
                 current_setting('request.jwt.claims', true)::jsonb ->> 'sub'),
        '')::uuid
$$;

grant usage on schema auth to anon, authenticated, service_role;
grant execute on function auth.uid() to anon, authenticated, service_role;
