/* Read-only app template. The client supplies a validated batch, tax year,
   verified tax relation and the carryover source. Never join raw tax records
   to ledger rows. Every requested ID returns at least one row. */
WITH requested(cwid) AS (
    VALUES __CWID_VALUES__
), accounts AS (
    SELECT r.cwid, COUNT(DISTINCT s.spriden_pidm) AS matches,
           CASE WHEN COUNT(DISTINCT s.spriden_pidm) = 1 THEN MIN(s.spriden_pidm) END AS pidm
    FROM requested r
    LEFT JOIN saturn.spriden s
      ON s.spriden_id = r.cwid AND s.spriden_change_ind IS NULL
    GROUP BY r.cwid
), types AS (
    SELECT tbbdetc_detail_code AS code, UPPER(TRIM(MIN(tbbdetc_type_ind))) AS kind
    FROM taismgr.tbbdetc
    GROUP BY tbbdetc_detail_code
    HAVING COUNT(*) = 1
), ledger AS (
    SELECT a.cwid, CAST(t.tbraccd_tran_number AS text) AS tran,
           COUNT(*) OVER (PARTITION BY a.cwid, t.tbraccd_tran_number) AS tran_rows,
           CAST(t.tbraccd_trans_date AS text) AS trans_date,
           TRIM(CAST(t.tbraccd_term_code AS text)) AS term,
           UPPER(TRIM(t.tbraccd_detail_code)) AS code, d.kind,
           NULLIF(TRIM(CAST(t.tbraccd_aidy_code AS text)), '') AS aid,
           NULLIF(TRIM(CAST(t.tbraccd_receipt_number AS text)), '') AS receipt,
           CAST(t.tbraccd_amount AS numeric) AS amount
    FROM accounts a
    JOIN taismgr.tbraccd t ON t.tbraccd_pidm = a.pidm
    LEFT JOIN types d ON d.code = UPPER(TRIM(t.tbraccd_detail_code))
    WHERE (t.tbraccd_trans_date >= '__YEAR__-01-01' AND t.tbraccd_trans_date < '__NEXT__-01-01')
       OR t.tbraccd_trans_date IS NULL
), classified AS (
    SELECT l.*,
      CASE
        /* Check the ledger key before one prior payment can enter both boxes. */
        WHEN NULLIF(TRIM(tran), '') IS NULL OR tran_rows <> 1
          OR trans_date IS NULL OR amount IS NULL OR term IS NULL OR LENGTH(term) <> 6
          OR TRANSLATE(term, '0123456789', '') <> '' OR NULLIF(code, '') IS NULL
          OR kind IS NULL OR kind NOT IN ('C','P') THEN 'Review'
        WHEN amount = 0 THEN NULL
        WHEN kind = 'C' AND receipt IS NULL AND aid IS NULL
          AND code NOT IN ('FEHS','FEIT','BIKE','LPPF','NSOF','FRST','BOOK','ARFD','RFND','RFDP','RFDV')
          AND SUBSTR(code,1,1) NOT IN ('H','M') THEN
            CASE WHEN term IN ('__YEAR__10','__YEAR__55','__YEAR__80') THEN 'Current term charge'
                 WHEN term < '__YEAR__10' THEN 'Prior term charge' END
        WHEN kind = 'P' AND code NOT IN ('FDUL','FDSL','FDPL') THEN
            CASE WHEN code IN ('COFP','FWGR') THEN code
                 WHEN SUBSTR(code,1,1) = 'T' THEN 'T detail code'
                 WHEN aid IS NOT NULL THEN 'Aid year' END
      END AS reason
    FROM ledger l
), coverage AS (
    SELECT cwid, COUNT(*) AS ledger_rows,
           SUM(CASE WHEN reason = 'Review' THEN 1 ELSE 0 END) AS invalid_rows
    FROM classified GROUP BY cwid
), included AS (
    SELECT c.*, CASE WHEN kind = 'P' THEN 5 WHEN term < '__YEAR__10' THEN 4 ELSE 1 END AS box
    FROM classified c WHERE reason IS NOT NULL AND reason <> 'Review'
    UNION ALL
    /* A prior payment belongs to both 5 and 6, once in each. */
    SELECT c.*, 6 AS box FROM classified c
    WHERE kind = 'P' AND term < '__YEAR__10' AND reason IS NOT NULL AND reason <> 'Review'
), totals AS (
    SELECT cwid,
           SUM(CASE WHEN box = 1 THEN amount ELSE 0 END) AS calc1,
           SUM(CASE WHEN box = 4 THEN amount ELSE 0 END) AS calc4,
           SUM(CASE WHEN box = 5 THEN amount ELSE 0 END) AS calc5,
           SUM(CASE WHEN box = 6 THEN amount ELSE 0 END) AS calc6
    FROM included GROUP BY cwid
), tax AS (
    SELECT a.cwid, COUNT(*) AS tax_rows,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_amount_1) END AS tax1,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_amount_6) END AS tax4,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_amount_4) END AS tax5,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_amount_5) END AS tax6,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_grad_stud_ind) END AS grad,
           CASE WHEN COUNT(*) = 1 THEN MAX(t.ttbtaxn_half_time_enrl_ind) END AS half_time,
           CASE WHEN COUNT(*) = 1 THEN MAX(__VOID__) END AS void_ind,
           CASE WHEN COUNT(*) = 1 THEN MAX(__TEST_MODE__) END AS test_mode
    FROM accounts a JOIN __TAX_TABLE__ t ON t.ttbtaxn_pidm = a.pidm
    WHERE t.ttbtaxn_tax_year = '__YEAR__'
    GROUP BY a.cwid
), carry AS (
    __CARRY_QUERY__
)
SELECT a.cwid, a.matches, COALESCE(v.ledger_rows,0) AS ledger_rows,
       COALESCE(v.invalid_rows,0) AS invalid_rows,
       COALESCE(t.tax_rows,0) AS tax_rows, t.grad, t.half_time, t.void_ind, t.test_mode,
       CAST(t.tax1 AS text) AS tax1, CAST(t.tax4 AS text) AS tax4,
       CAST(t.tax5 AS text) AS tax5, CAST(t.tax6 AS text) AS tax6,
       COALESCE(c.carry_rows,0) AS carry_rows, CAST(c.unreported AS text) AS unreported,
       CAST(ROUND(COALESCE(b.calc1,0),2) AS text) AS calc1,
       CAST(ROUND(COALESCE(b.calc4,0),2) AS text) AS calc4,
       CAST(ROUND(COALESCE(b.calc5,0),2) AS text) AS calc5,
       CAST(ROUND(COALESCE(b.calc6,0),2) AS text) AS calc6,
       i.box, i.tran, i.trans_date, i.term, i.code, i.aid, i.receipt,
       CAST(i.amount AS text) AS amount, i.reason, COUNT(*) OVER () AS result_rows
FROM accounts a
LEFT JOIN coverage v ON v.cwid = a.cwid
LEFT JOIN totals b ON b.cwid = a.cwid
LEFT JOIN tax t ON t.cwid = a.cwid
LEFT JOIN carry c ON c.cwid = a.cwid
LEFT JOIN included i ON i.cwid = a.cwid
ORDER BY a.cwid, i.box, i.trans_date, i.tran;
