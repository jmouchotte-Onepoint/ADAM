-- SECURITE : intégrité des écritures d'autorisation (OWASP A01).

-- 1. Rôle de confiance, sans login et sans privilège d'échappement RLS.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'adam_deriver') THEN
    CREATE ROLE adam_deriver NOLOGIN NOSUPERUSER NOBYPASSRLS;
  END IF;
END $$;

GRANT USAGE ON SCHEMA adam TO adam_deriver;
GRANT SELECT ON ALL TABLES IN SCHEMA adam TO adam_deriver;
GRANT INSERT, UPDATE, DELETE ON roles, permissions TO adam_deriver;
GRANT INSERT, UPDATE, DELETE ON
    roles_attributes, permissions_attributes, roles_rules, permissions_rules
    TO adam_deriver;

-- adam_deriver écrit les rôles/permissions dérivés et lit le graphe existant
-- (lecture nécessaire au multi-hop : son contexte tenant est NULL sous DEFINER).
DROP POLICY IF EXISTS policy_insert_permissions_deriver ON permissions;
CREATE POLICY policy_insert_permissions_deriver ON permissions
    FOR INSERT TO adam_deriver WITH CHECK (true);

DROP POLICY IF EXISTS policy_insert_roles_deriver ON roles;
CREATE POLICY policy_insert_roles_deriver ON roles
    FOR INSERT TO adam_deriver WITH CHECK (true);

DROP POLICY IF EXISTS policy_select_relations_deriver ON relations;
CREATE POLICY policy_select_relations_deriver ON relations
    FOR SELECT TO adam_deriver USING (true);

DROP POLICY IF EXISTS policy_select_roles_deriver ON roles;
CREATE POLICY policy_select_roles_deriver ON roles
    FOR SELECT TO adam_deriver USING (true);

DROP POLICY IF EXISTS policy_select_permissions_deriver ON permissions;
CREATE POLICY policy_select_permissions_deriver ON permissions
    FOR SELECT TO adam_deriver USING (true);

-- 2. La dérivation s'exécute comme adam_deriver, pas comme l'appelant, tout en
--    conservant un search_path figé (nécessaire contre A01-9).
DO $$
DECLARE
    v_function RECORD;
BEGIN
    FOR v_function IN
        SELECT p.oid::regprocedure AS signature
        FROM pg_proc AS p
        JOIN pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = current_schema()
          AND p.proname IN ('fn_recursive_insert_roles_permissions',
                            'fn_insert_roles_permissions_from_relation')
    LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO adam_deriver', v_function.signature);
        EXECUTE format('ALTER FUNCTION %s SECURITY DEFINER', v_function.signature);
        EXECUTE format('ALTER FUNCTION %s SET search_path = pg_catalog, %I, pg_temp',
                       v_function.signature, current_schema());
    END LOOP;
END $$;
