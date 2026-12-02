-- Drop datasources.purpose. News is the only remaining datasource domain.
-- Intelligence rows are removed first so unknown source types do not remain.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'datasources'
          AND column_name = 'purpose'
    ) THEN
        IF EXISTS (
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = 'intelligence_topic_datasources'
        ) THEN
            DELETE FROM intelligence_topic_datasources
            WHERE datasource_id IN (
                SELECT id
                FROM datasources
                WHERE purpose = 'intelligence'
                   OR source_type IN ('telegram_group', 'v2ex')
            );
        END IF;

        DELETE FROM datasource_tags
        WHERE datasource_id IN (
            SELECT id
            FROM datasources
            WHERE purpose = 'intelligence'
               OR source_type IN ('telegram_group', 'v2ex')
        );

        DELETE FROM datasources
        WHERE purpose = 'intelligence'
           OR source_type IN ('telegram_group', 'v2ex');

        ALTER TABLE datasources DROP COLUMN purpose;
    END IF;
END $$;

DROP INDEX IF EXISTS idx_datasources_purpose_source_name;

CREATE UNIQUE INDEX IF NOT EXISTS idx_datasources_source_name
ON datasources (source_type, name);
