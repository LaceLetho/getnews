-- Drop the intelligence research domain.
-- News crawling, datasource management, and news analysis tables are retained.
-- The topic/datasource join uses ON DELETE RESTRICT, so it has to go first.

DROP TABLE IF EXISTS intelligence_topic_datasources CASCADE;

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

DROP TABLE IF EXISTS intelligence_topic_processed_raw_items CASCADE;
DROP TABLE IF EXISTS intelligence_topic_research_checkpoints CASCADE;
DROP TABLE IF EXISTS intelligence_topic_research_runs CASCADE;
DROP TABLE IF EXISTS intelligence_topic_merge_previews CASCADE;
DROP TABLE IF EXISTS intelligence_finding_archives CASCADE;
DROP TABLE IF EXISTS intelligence_topic_findings CASCADE;
DROP TABLE IF EXISTS intelligence_topic_prompt_versions CASCADE;
DROP TABLE IF EXISTS intelligence_topic_run_logs CASCADE;
DROP TABLE IF EXISTS intelligence_entry_evidence_links CASCADE;
DROP TABLE IF EXISTS intelligence_related_candidates CASCADE;
DROP TABLE IF EXISTS intelligence_aliases CASCADE;
DROP TABLE IF EXISTS intelligence_canonical_entries CASCADE;
DROP TABLE IF EXISTS intelligence_extraction_observations CASCADE;
DROP TABLE IF EXISTS raw_intelligence_items CASCADE;
DROP TABLE IF EXISTS intelligence_topics CASCADE;
DROP TABLE IF EXISTS intelligence_crawl_checkpoints CASCADE;
