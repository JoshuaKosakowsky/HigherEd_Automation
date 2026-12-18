/* App template. The uploaded list defines the population, independent of aging.
   Never combine different accounts under an ambiguous current ID. */
WITH requested(cwid) AS (
    VALUES __CWID_VALUES__
), accounts AS (
    SELECT r.cwid, COUNT(DISTINCT s.spriden_pidm) AS matches,
           MIN(s.spriden_pidm) AS pidm
    FROM requested r
    LEFT JOIN saturn.spriden s
        ON s.spriden_id = r.cwid AND s.spriden_change_ind IS NULL
    GROUP BY r.cwid
), ranked AS (
    SELECT a.cwid, a.matches, t.tbraccd_trans_date AS trans_date,
           t.tbraccd_tran_number AS tran_number, t.tbraccd_detail_code AS detail_code,
           COUNT(t.tbraccd_pidm) OVER (PARTITION BY a.cwid) AS transactions,
           COUNT(t.tbraccd_trans_date) OVER (PARTITION BY a.cwid) AS dated,
           ROW_NUMBER() OVER (
               PARTITION BY a.cwid
               ORDER BY t.tbraccd_trans_date DESC NULLS LAST,
                        t.tbraccd_tran_number DESC NULLS LAST
           ) AS position_in_account
    FROM accounts a
    LEFT JOIN taismgr.tbraccd t ON a.matches = 1 AND t.tbraccd_pidm = a.pidm
)
SELECT r.cwid,
       -- Return text so the Insights client cannot shift the calendar day.
       CAST(r.trans_date AS text) AS transaction_date,
       CASE WHEN r.matches = 0 THEN 'CWID not found'
            WHEN r.matches > 1 THEN 'Multiple accounts'
            WHEN r.transactions = 0 THEN 'No transactions'
            WHEN r.dated = 0 THEN 'No transaction dates'
            WHEN r.dated < r.transactions THEN 'Some dates missing'
            ELSE 'Date found' END AS lookup_status,
       CASE WHEN r.trans_date IS NOT NULL THEN r.tran_number END AS tran_number,
       CASE WHEN r.trans_date IS NOT NULL THEN r.detail_code END AS detail_code,
       CASE UPPER(TRIM(d.tbbdetc_type_ind))
           WHEN 'C' THEN 'Charge'
           WHEN 'P' THEN 'Payment'
       END AS transaction_type
FROM ranked r
LEFT JOIN taismgr.tbbdetc d
    ON r.trans_date IS NOT NULL AND d.tbbdetc_detail_code = r.detail_code
WHERE r.position_in_account = 1;
