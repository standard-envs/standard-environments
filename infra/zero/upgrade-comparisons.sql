-- Apply only after the normal application migration chain creates comparison_reads.
-- This extends the existing publication; it grants no new replication or IAM role.
\set ON_ERROR_STOP on
BEGIN;
GRANT SELECT (snapshot_id,user_id,benchmark_id,request_key,source_version,generation,
 published_generation,authorization_epoch,state,document,updated_at)
 ON comparison_reads TO :"zero_user";
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname='ge_zero_display') THEN
  RAISE EXCEPTION 'Bootstrap the existing Zero publication before upgrading it';
 END IF;
 IF EXISTS (SELECT 1 FROM pg_publication_tables
   WHERE pubname='ge_zero_display' AND schemaname='public'
   AND tablename='comparison_reads' AND NOT 'source_version'=ANY(attnames)) THEN
  ALTER PUBLICATION ge_zero_display DROP TABLE comparison_reads;
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_publication_tables
   WHERE pubname='ge_zero_display' AND schemaname='public'
   AND tablename='comparison_reads') THEN
  ALTER PUBLICATION ge_zero_display ADD TABLE comparison_reads
   (snapshot_id,user_id,benchmark_id,request_key,source_version,generation,
    published_generation,authorization_epoch,state,document,updated_at);
 END IF;
END $$;
COMMIT;
