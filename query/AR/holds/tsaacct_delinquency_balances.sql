/* Read-only Banner Insights review. TSAACCT codes, including RH, live on
   TBBACCT. Keep every coded account regardless of student status or balance. */
WITH account_codes AS (
    SELECT
        a.tbbacct_pidm AS pidm,
        UPPER(TRIM(a.tbbacct_deli_code,
            ' ' || CHR(9) || CHR(10) || CHR(11) || CHR(12) || CHR(13))) AS delinquency_code
    FROM taismgr.tbbacct a
    WHERE a.tbbacct_deli_code IS NOT NULL
),
coded_accounts AS (
    SELECT DISTINCT pidm, delinquency_code
    FROM account_codes
    WHERE delinquency_code <> ''
),
current_identities AS (
    SELECT s.spriden_pidm AS pidm, MAX(s.spriden_id) AS cwid,
        MAX(s.spriden_last_name) AS last_name, MAX(s.spriden_first_name) AS first_name
    FROM saturn.spriden s
    WHERE s.spriden_change_ind IS NULL
      AND EXISTS (SELECT 1 FROM coded_accounts a WHERE a.pidm = s.spriden_pidm)
    GROUP BY s.spriden_pidm
    HAVING COUNT(*) = 1 AND MAX(NULLIF(TRIM(s.spriden_id), '')) IS NOT NULL
),
detail_types AS (
    /* Duplicate definitions cannot reliably classify a transaction. */
    SELECT tbbdetc_detail_code AS detail_code,
        CASE WHEN COUNT(*) = 1 THEN MAX(UPPER(TRIM(tbbdetc_type_ind))) END AS detail_type
    FROM taismgr.tbbdetc
    GROUP BY tbbdetc_detail_code
),
account_balances AS (
    /* Compute once per account across all terms, even with multiple codes.
       Leave an incomplete balance blank instead of reporting a partial sum. */
    SELECT t.tbraccd_pidm AS pidm,
        ROUND(SUM(CASE detail.detail_type
            WHEN 'C' THEN t.tbraccd_amount
            WHEN 'P' THEN -t.tbraccd_amount
        END), 2) AS account_balance
    FROM taismgr.tbraccd t
    LEFT JOIN detail_types detail ON detail.detail_code = t.tbraccd_detail_code
    WHERE EXISTS (SELECT 1 FROM coded_accounts a WHERE a.pidm = t.tbraccd_pidm)
    GROUP BY t.tbraccd_pidm
    HAVING COUNT(*) FILTER (WHERE t.tbraccd_amount IS NULL
        OR detail.detail_type IS NULL OR detail.detail_type NOT IN ('C', 'P')) = 0
)
SELECT
    i.cwid AS "CWID",
    i.last_name AS "Last Name",
    i.first_name AS "First Name",
    a.delinquency_code AS "Delinquency Code",
    b.account_balance AS "Current Account Balance"
FROM coded_accounts a
LEFT JOIN current_identities i ON i.pidm = a.pidm
LEFT JOIN account_balances b ON b.pidm = a.pidm
ORDER BY a.delinquency_code, i.last_name, i.first_name, i.cwid, a.pidm;
