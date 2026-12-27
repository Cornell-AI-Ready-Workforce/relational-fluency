-- Add the pilot and demo cohorts to an analysis database built from an earlier
-- docs/db-schema.sql. Run once, as the schema owner (rf_admin), before the next
-- load that includes a runs export with pilot runs: until then the loader fails
-- on participant.cohort and changes nothing. Changes no rows.
BEGIN;
SET search_path TO rf, public;

ALTER TABLE participant DROP CONSTRAINT participant_cohort_check;
ALTER TABLE participant ADD CONSTRAINT participant_cohort_check
    CHECK (cohort IN ('study','internal','unattributed','pilot','demo'));

-- The one analysis view with no cohort to filter on. A new column can only be
-- added at the end.
CREATE OR REPLACE VIEW v_esci_coverage AS
SELECT e.encounter_id, e.scenario_id, s.construct,
       array_agg(DISTINCT item) FILTER (WHERE item IS NOT NULL) AS items_exercised,
       (SELECT count(*) FROM esci_item i WHERE i.construct = s.construct) AS items_in_construct,
       e.cohort
FROM encounter e
LEFT JOIN scenario s USING (scenario_id)
LEFT JOIN stage_direction d ON d.encounter_id = e.encounter_id
LEFT JOIN LATERAL unnest(d.esci_items) AS item ON true
GROUP BY e.encounter_id, e.scenario_id, s.construct;

COMMIT;
