/* Metadata only. Run in each Insights environment before account lookup.
   Check every visible tax owner independently, even if its keys are missing. */
WITH expected(table_name, suffix) AS (
    VALUES
        ('spriden', 'id'),
        ('spriden', 'pidm'),
        ('spriden', 'change_ind'),
        ('tbraccd', 'pidm'),
        ('tbraccd', 'tran_number'),
        ('tbraccd', 'trans_date'),
        ('tbraccd', 'term_code'),
        ('tbraccd', 'detail_code'),
        ('tbraccd', 'amount'),
        ('tbraccd', 'aidy_code'),
        ('tbraccd', 'receipt_number'),
        ('tbbdetc', 'detail_code'),
        ('tbbdetc', 'type_ind'),
        ('ttbtaxn', 'pidm'),
        ('ttbtaxn', 'tax_year'),
        ('ttbtaxn', 'amount_1'),
        ('ttbtaxn', 'amount_6'),
        ('ttbtaxn', 'amount_4'),
        ('ttbtaxn', 'amount_5'),
        ('ttbtaxn', 'grad_stud_ind'),
        ('ttbtaxn', 'half_time_enrl_ind'),
        ('ttbtaxn', 'void_ind'),
        ('ttbtaxn', 'test_mode_ind'),
        ('ttvxrcn', 'pidm'),
        ('ttvxrcn', 'tax_year'),
        ('ttvxrcn', 'unreported')
), owners(table_schema, table_name) AS (
    VALUES ('saturn', 'spriden'), ('taismgr', 'tbraccd'), ('taismgr', 'tbbdetc'),
           ('taismgr', 'ttbtaxn'), ('taismgr', 'ttvxrcn')
    UNION
    SELECT CAST(table_schema AS text), CAST(table_name AS text)
    FROM information_schema.columns
    WHERE table_name IN ('ttbtaxn', 'ttvxrcn')
)
SELECT o.table_schema, o.table_name, o.table_name || '_' || e.suffix AS column_name,
       c.data_type,
       CASE WHEN c.column_name IS NULL THEN 'MISSING' ELSE 'FOUND' END AS validation_status,
       COUNT(*) OVER () AS inventory_rows
FROM owners o
JOIN expected e ON e.table_name = o.table_name
LEFT JOIN information_schema.columns c
  ON c.table_schema = o.table_schema AND c.table_name = o.table_name
 AND c.column_name = o.table_name || '_' || e.suffix
ORDER BY o.table_schema, o.table_name, column_name;
