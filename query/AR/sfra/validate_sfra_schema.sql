/* Read-only schema inventory for the SFRA report. */
WITH required_columns (table_name, column_name) AS (
    VALUES
        ('sfbrgrp', 'sfbrgrp_pidm'),
        ('sfbrgrp', 'sfbrgrp_rgrp_code'),
        ('sfbrgrp', 'sfbrgrp_term_code'),
        ('spriden', 'spriden_pidm'),
        ('spriden', 'spriden_id'),
        ('spriden', 'spriden_last_name'),
        ('spriden', 'spriden_first_name'),
        ('spriden', 'spriden_change_ind'),
        ('sprhold', 'sprhold_pidm'),
        ('sprhold', 'sprhold_hldd_code'),
        ('sprhold', 'sprhold_from_date')
)
SELECT
    'saturn' AS "Expected Schema",
    r.table_name AS "Expected Table",
    r.column_name AS "Expected Banner Column",
    c.data_type AS "Data Type",
    CASE WHEN c.column_name IS NULL THEN 'MISSING' ELSE 'FOUND' END
        AS "Validation Status"
FROM required_columns r
LEFT JOIN information_schema.columns c
    ON c.table_schema = 'saturn'
   AND c.table_name = r.table_name
   AND c.column_name = r.column_name
ORDER BY r.table_name, r.column_name;
