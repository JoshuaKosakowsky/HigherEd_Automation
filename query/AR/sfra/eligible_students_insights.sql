/* Read-only SFRA report for an Insights native SQL question.
   term_codes: basic Text with multiple values enabled.
   hold_cutoff: basic Date, one value. Keep the first run's date for the cycle.
*/
SELECT
    s.spriden_id AS id,
    s.spriden_last_name AS last_name,
    s.spriden_first_name AS first_name
FROM saturn.spriden s
WHERE s.spriden_change_ind IS NULL
  -- A student can have qualifying rows in more than one selected term.
  AND EXISTS (
      SELECT 1
      FROM saturn.sfbrgrp r
      WHERE r.sfbrgrp_pidm = s.spriden_pidm
        AND r.sfbrgrp_rgrp_code IS NOT NULL
        AND r.sfbrgrp_rgrp_code <> 'NOT_ELIG'
        AND r.sfbrgrp_term_code IN ({{term_codes}})
  )
  -- Preserve the original hold rule: start date only, regardless of hold end date.
  AND NOT EXISTS (
      SELECT 1
      FROM saturn.sprhold h
      WHERE h.sprhold_pidm = s.spriden_pidm
        AND h.sprhold_hldd_code = 'AB'
        AND h.sprhold_from_date >= DATE({{hold_cutoff}})
  )
ORDER BY s.spriden_id;
