/* In-house collections, read-only Banner Insights. Any CO history excludes.
   Screen for a positive posted balance in at least one of the three terms
   AND a positive net account balance across all postings. Never shift credits
   between terms or treat the sum of the displayed terms as the account total. */
WITH
params AS (
    SELECT CURRENT_DATE AS report_date
),
/* Same boundaries as config/institutions/mines/banner_terms.json. */
term_context AS (
    SELECT CAST(EXTRACT(YEAR FROM report_date) AS integer) AS report_year,
        CASE
            WHEN report_date <= MAKE_DATE(CAST(EXTRACT(YEAR FROM report_date) AS integer), 5, 15) THEN 0
            WHEN report_date <= MAKE_DATE(CAST(EXTRACT(YEAR FROM report_date) AS integer), 7, 15) THEN 1
            ELSE 2
        END AS term_index
    FROM params
),
term_offsets (term_offset) AS (VALUES (0), (1), (2)),
report_terms AS (
    SELECT n.term_offset, CONCAT(
        CASE WHEN c.term_index - n.term_offset < 0
            THEN c.report_year - 1 ELSE c.report_year END,
        CASE (c.term_index - n.term_offset + 3) % 3
            WHEN 0 THEN '10' WHEN 1 THEN '55' ELSE '80' END
    ) AS term_code
    FROM term_context c CROSS JOIN term_offsets n
),
population AS (
    SELECT DISTINCT t.tbraccd_pidm AS pidm
    FROM taismgr.tbraccd t
    INNER JOIN report_terms r ON r.term_code = t.tbraccd_term_code
    WHERE EXISTS (
        SELECT 1 FROM saturn.sgbstdn student
        WHERE student.sgbstdn_pidm = t.tbraccd_pidm
    )
      AND NOT EXISTS (
          SELECT 1 FROM saturn.sprhold h
          WHERE h.sprhold_pidm = t.tbraccd_pidm
            AND UPPER(TRIM(h.sprhold_hldd_code)) = 'CO'
      )
),
/* Group metadata first so a duplicate code cannot multiply monetary rows. */
detail_types AS (
    SELECT d.tbbdetc_detail_code AS detail_code,
        CASE WHEN COUNT(*) = 1 THEN MAX(UPPER(TRIM(d.tbbdetc_type_ind))) END AS detail_type
    FROM taismgr.tbbdetc d
    GROUP BY d.tbbdetc_detail_code
),
postings AS (
    /* Keep older and future activity even when it has no report term. */
    SELECT p.pidm, r.term_offset,
        CASE d.detail_type
            WHEN 'C' THEN t.tbraccd_amount
            WHEN 'P' THEN -t.tbraccd_amount
        END AS amount
    FROM population p
    JOIN taismgr.tbraccd t ON t.tbraccd_pidm = p.pidm
    LEFT JOIN detail_types d ON d.detail_code = t.tbraccd_detail_code
    LEFT JOIN report_terms r ON r.term_code = t.tbraccd_term_code
),
balances AS (
    SELECT pidm,
        ROUND(COALESCE(SUM(amount) FILTER (WHERE term_offset = 2), 0), 2) AS oldest_balance,
        ROUND(COALESCE(SUM(amount) FILTER (WHERE term_offset = 1), 0), 2) AS previous_balance,
        ROUND(COALESCE(SUM(amount) FILTER (WHERE term_offset = 0), 0), 2) AS current_balance,
        ROUND(SUM(amount), 2) AS account_balance
    FROM postings
    GROUP BY pidm
    /* A missing amount or unclassified posting makes the net unknowable. */
    HAVING COUNT(amount) = COUNT(*)
),
positive_accounts AS (
    SELECT pidm, oldest_balance, previous_balance, current_balance, account_balance
    FROM balances
    WHERE account_balance > 0
      AND (oldest_balance > 0 OR previous_balance > 0 OR current_balance > 0)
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
/* Rank contacts before joining so duplicate preference flags cannot fan out. */
preferred_email AS (
    SELECT
        e.goremal_pidm AS pidm,
        TRIM(e.goremal_email_address) AS email_address,
        ROW_NUMBER() OVER (
            PARTITION BY e.goremal_pidm
            ORDER BY
                CASE WHEN e.goremal_emal_code = 'UNIV' THEN 1 ELSE 2 END,
                e.goremal_activity_date DESC NULLS LAST,
                e.goremal_email_address,
                e.goremal_emal_code
        ) AS contact_rank
    FROM general.goremal e
    INNER JOIN current_identities b ON b.pidm = e.goremal_pidm
    WHERE e.goremal_preferred_ind = 'Y'
      AND e.goremal_status_ind = 'A'
      AND NULLIF(TRIM(e.goremal_email_address), '') IS NOT NULL
),

primary_phone AS (
    SELECT
        phone.sprtele_pidm AS pidm,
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
    INNER JOIN current_identities b ON b.pidm = phone.sprtele_pidm
    WHERE phone.sprtele_primary_ind = 'Y'
      AND COALESCE(UPPER(TRIM(phone.sprtele_status_ind)), 'A') <> 'I'
      AND NULLIF(TRIM(phone.sprtele_phone_number), '') IS NOT NULL
)

SELECT
    i.cwid AS "ID",
    i.last_name AS "Last Name",
    i.first_name AS "First Name",
    email.email_address AS "Email",
    phone.phone_number AS "Phone",
    (SELECT term_code FROM report_terms WHERE term_offset = 2) AS "Oldest Term",
    b.oldest_balance AS "Oldest Term Balance",
    (SELECT term_code FROM report_terms WHERE term_offset = 1) AS "Previous Term",
    b.previous_balance AS "Previous Term Balance",
    (SELECT term_code FROM report_terms WHERE term_offset = 0) AS "Current Term",
    b.current_balance AS "Current Term Balance",
    b.account_balance AS "Account Balance",
    CAST(NULL AS text) AS "Comments"
FROM positive_accounts b
LEFT JOIN current_identities i ON i.pidm = b.pidm
LEFT JOIN preferred_email email ON email.pidm = b.pidm AND email.contact_rank = 1
LEFT JOIN primary_phone phone ON phone.pidm = b.pidm AND phone.contact_rank = 1
ORDER BY i.last_name NULLS LAST, i.first_name, i.cwid, b.pidm;
