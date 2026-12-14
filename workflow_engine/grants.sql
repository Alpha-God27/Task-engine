-- PER-08: the application role's grants.
--
-- `workflow-engine migrate --app-role myapp` substitutes {{app_role}} and applies
-- this. The rule that matters: the app can READ and APPEND history, and cannot
-- rewrite or delete it. The append-only trigger in migration 0003 enforces the
-- same thing in the database, so a misconfigured grant is not the only guard.

-- Read and append everywhere the engine operates.
GRANT USAGE ON SCHEMA {{schema}} TO {{app_role}};
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {{schema}} TO {{app_role}};

-- Instances and definitions legitimately change over their life.
GRANT UPDATE ON workflow_instance TO {{app_role}};
GRANT UPDATE ON state_timer TO {{app_role}};
GRANT UPDATE ON effect_outbox TO {{app_role}};
GRANT UPDATE ON workflow_definition TO {{app_role}};
GRANT UPDATE ON failed_attempt TO {{app_role}};

-- History is append-only (PER-02): no UPDATE, no DELETE, ever.
REVOKE UPDATE, DELETE, TRUNCATE ON instance_history FROM {{app_role}};
REVOKE DELETE, TRUNCATE ON workflow_instance FROM {{app_role}};
REVOKE DELETE, TRUNCATE ON state_timer FROM {{app_role}};
REVOKE DELETE, TRUNCATE ON failed_attempt FROM {{app_role}};
REVOKE DELETE, TRUNCATE ON effect_outbox FROM {{app_role}};
REVOKE DELETE, TRUNCATE ON workflow_definition FROM {{app_role}};

-- The migration/owner role keeps its own rights: it is what creates the tables
-- and the trigger. The retention job (PER-07) runs as the owner, because redacting
-- a history row is an UPDATE that the app role must not be able to make.
