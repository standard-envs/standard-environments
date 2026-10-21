-- Apply only after the normal application migration chain creates analysis_files.
-- This extends the existing publication; it grants no new replication or IAM role.
\set ON_ERROR_STOP on
BEGIN;
GRANT SELECT (analysis_id,path,digest,size_bytes,narrative) ON analysis_files TO :"zero_user";
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname='ge_zero_display') THEN
  RAISE EXCEPTION 'Bootstrap the existing Zero publication before upgrading it';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_publication_tables
   WHERE pubname='ge_zero_display' AND schemaname='public'
   AND tablename='analysis_files') THEN
  ALTER PUBLICATION ge_zero_display ADD TABLE analysis_files
   (analysis_id,path,digest,size_bytes,narrative);
 END IF;
END $$;
COMMIT;
