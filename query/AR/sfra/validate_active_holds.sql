/* Keep the paged SFRA report intact. Flag current ABs separately so the
   operator can review exclusions, including holds from before the cutoff. */
SELECT
    candidate.id,
    candidate.last_name,
    EXISTS (
        SELECT 1
        FROM saturn.spriden s
        JOIN saturn.sprhold h ON h.sprhold_pidm = s.spriden_pidm
        WHERE s.spriden_id = candidate.id
          AND s.spriden_change_ind IS NULL
          AND h.sprhold_hldd_code = 'AB'
          AND DATE(h.sprhold_to_date) > DATE('{{as_of}}')
    ) AS active_ab,
    candidate."__Report Row Number",
    candidate."Report Row Count"
FROM (
    {{eligible_students}}
) candidate;
