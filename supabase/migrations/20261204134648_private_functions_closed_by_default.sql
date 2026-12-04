-- Follow-up to views_rls_review_fixes: Postgres ignores a schema-level
-- "revoke ... from public" in default privileges (schema defaults can only ADD
-- to the global ones), so that statement was a no-op. Revoke globally instead.
-- New functions made by postgres are no longer executable by PUBLIC. Functions in
-- public stay callable by anon/authenticated/service_role through Supabase's own
-- explicit per-schema grants; functions in private stay closed until granted.
alter default privileges for role postgres revoke execute on functions from public;
