/* Read-only Banner Insights report. The current term scopes registration only. */
WITH current_term AS (
    /* Match config/institutions/mines/banner_terms.json. */
    SELECT TO_CHAR(CURRENT_DATE, 'YYYY') || CASE
        WHEN TO_CHAR(CURRENT_DATE, 'MMDD') <= '0515' THEN '10'
        WHEN TO_CHAR(CURRENT_DATE, 'MMDD') <= '0715' THEN '55'
        ELSE '80'
    END AS term_code
),
registered_students AS (
    SELECT DISTINCT r.sfrstcr_pidm AS pidm, term.term_code
    FROM current_term term
    INNER JOIN saturn.sfrstcr r ON r.sfrstcr_term_code = term.term_code
    WHERE EXISTS (
        SELECT 1 FROM saturn.stvrsts status
        WHERE status.stvrsts_code = r.sfrstcr_rsts_code
          AND UPPER(TRIM(status.stvrsts_incl_sect_enrl)) = 'Y'
    )
),
detail_types AS (
    /* Ambiguous detail codes must not multiply amounts or establish a balance. */
    SELECT tbbdetc_detail_code AS detail_code,
        CASE WHEN COUNT(*) = 1 THEN MAX(UPPER(TRIM(tbbdetc_type_ind))) END AS detail_type
    FROM taismgr.tbbdetc
    GROUP BY tbbdetc_detail_code
),
account_balances AS (
    SELECT student.pidm, student.term_code,
        ROUND(SUM(CASE detail.detail_type
            WHEN 'C' THEN t.tbraccd_amount
            WHEN 'P' THEN -t.tbraccd_amount
        END), 2) AS account_balance
    FROM registered_students student
    INNER JOIN taismgr.tbraccd t ON t.tbraccd_pidm = student.pidm
    LEFT JOIN detail_types detail ON detail.detail_code = t.tbraccd_detail_code
    GROUP BY student.pidm, student.term_code
    HAVING COUNT(*) FILTER (WHERE t.tbraccd_amount IS NULL
        OR detail.detail_type IS NULL OR detail.detail_type NOT IN ('C', 'P')) = 0
),
positive_accounts AS (
    SELECT pidm, term_code, account_balance
    FROM account_balances
    WHERE account_balance > 0
),
current_identities AS (
    SELECT s.spriden_pidm AS pidm, MAX(s.spriden_id) AS cwid,
        MAX(s.spriden_first_name) AS first_name, MAX(s.spriden_last_name) AS last_name
    FROM saturn.spriden s
    INNER JOIN positive_accounts account ON account.pidm = s.spriden_pidm
    WHERE s.spriden_change_ind IS NULL
    GROUP BY s.spriden_pidm
    HAVING COUNT(*) = 1 AND MAX(NULLIF(TRIM(s.spriden_id), '')) IS NOT NULL
),
primary_phone AS (
    /* Match the delinquent student accounts report's Preferred Phone rule. */
    SELECT phone.sprtele_pidm AS pidm,
        CASE WHEN NULLIF(TRIM(phone.sprtele_phone_area), '') IS NOT NULL
            THEN '(' || TRIM(phone.sprtele_phone_area) || ') ' ELSE '' END
        || TRIM(phone.sprtele_phone_number)
        || CASE WHEN NULLIF(TRIM(phone.sprtele_phone_ext), '') IS NOT NULL
            THEN ' x' || TRIM(phone.sprtele_phone_ext) ELSE '' END AS phone_number,
        ROW_NUMBER() OVER (
            PARTITION BY phone.sprtele_pidm
            ORDER BY phone.sprtele_seqno DESC NULLS LAST,
                phone.sprtele_phone_number,
                phone.sprtele_phone_area,
                phone.sprtele_phone_ext
        ) AS contact_rank
    FROM saturn.sprtele phone
    INNER JOIN current_identities identity ON identity.pidm = phone.sprtele_pidm
    WHERE phone.sprtele_primary_ind = 'Y'
      AND COALESCE(UPPER(TRIM(phone.sprtele_status_ind)), 'A') <> 'I'
      AND NULLIF(TRIM(phone.sprtele_phone_number), '') IS NOT NULL
)
SELECT
    identity.cwid AS "CWID",
    identity.first_name AS "First Name",
    identity.last_name AS "Last Name",
    account.term_code AS "Registration Term",
    account.account_balance AS "Account Balance",
    phone.phone_number AS "Preferred Phone",
    COUNT(*) OVER () AS "Report Row Count",
    ROW_NUMBER() OVER (ORDER BY account.account_balance DESC, identity.cwid NULLS LAST,
        account.pidm) AS "__Report Row Number"
FROM positive_accounts account
LEFT JOIN current_identities identity ON identity.pidm = account.pidm
LEFT JOIN primary_phone phone ON phone.pidm = identity.pidm AND phone.contact_rank = 1
ORDER BY "__Report Row Number";
