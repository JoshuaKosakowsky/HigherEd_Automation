/* Read-only nonpayment review. The selected semester determines registration
   and splits remaining charge balances. All postings, including future terms,
   determine whether the student still owes the institution money. */
WITH input AS (
    SELECT TRIM(CAST({{registration_term}} AS text)) AS registration_term
),
registered AS (
    SELECT r.sfrstcr_pidm AS pidm, p.registration_term,
        COUNT(DISTINCT r.sfrstcr_crn) AS registered_sections
    FROM input p
    JOIN saturn.sfrstcr r ON r.sfrstcr_term_code = p.registration_term
    WHERE p.registration_term ~ '^[0-9]{4}(10|80)$'
      AND SUBSTR(p.registration_term, 1, 4) <> '0000'
      AND EXISTS (
          SELECT 1 FROM saturn.stvrsts s
          WHERE s.stvrsts_code = r.sfrstcr_rsts_code
            AND UPPER(TRIM(s.stvrsts_incl_sect_enrl)) = 'Y'
      )
    GROUP BY r.sfrstcr_pidm, p.registration_term
),
detail_types AS (
    SELECT tbbdetc_detail_code AS detail_code,
        CASE WHEN COUNT(*) = 1 THEN MAX(UPPER(TRIM(tbbdetc_type_ind))) END AS detail_type
    FROM taismgr.tbbdetc
    GROUP BY tbbdetc_detail_code
),
postings AS (
    SELECT r.pidm, r.registration_term,
        /* Undated postings affect the account but cannot establish past debt. */
        CASE WHEN t.tbraccd_term_code ~ '^[0-9]{6}$' AND SUBSTR(t.tbraccd_term_code, 1, 4) <> '0000'
            THEN t.tbraccd_term_code END AS charge_term,
        d.detail_type, t.tbraccd_balance AS remaining,
        CASE d.detail_type
            WHEN 'C' THEN t.tbraccd_amount
            WHEN 'P' THEN -t.tbraccd_amount
        END AS signed_amount
    FROM registered r
    JOIN taismgr.tbraccd t ON t.tbraccd_pidm = r.pidm
    LEFT JOIN detail_types d ON d.detail_code = t.tbraccd_detail_code
),
term_balances AS (
    /* Applied payments already reduce the source charge. Keep reversals within
       their term and never allocate unapplied credits to a specific charge. */
    SELECT pidm, registration_term, charge_term,
        CASE WHEN COUNT(*) FILTER (WHERE
                detail_type IS NULL OR detail_type NOT IN ('C', 'P')
                OR (detail_type = 'C' AND remaining IS NULL)
            ) = 0 THEN GREATEST(0,
                ROUND(COALESCE(SUM(remaining) FILTER (WHERE detail_type = 'C'), 0), 2)
            ) END AS balance_owed,
        CASE WHEN COUNT(signed_amount) = COUNT(*) THEN SUM(signed_amount) END AS posted_net,
        COUNT(*) FILTER (WHERE detail_type = 'P' AND remaining < 0) AS unapplied_payments
    FROM postings
    GROUP BY pidm, registration_term, charge_term
),
balances AS (
    SELECT pidm, registration_term,
        CASE WHEN COUNT(*) FILTER (WHERE charge_term = registration_term AND balance_owed IS NULL) = 0
            THEN COALESCE(SUM(balance_owed) FILTER (WHERE charge_term = registration_term), 0)
        END AS current_charges,
        CASE WHEN COUNT(*) FILTER (WHERE charge_term < registration_term AND balance_owed IS NULL) = 0
            THEN COALESCE(SUM(balance_owed) FILTER (WHERE charge_term < registration_term), 0)
        END AS past_charges,
        CASE WHEN COUNT(posted_net) = COUNT(*) THEN ROUND(SUM(posted_net), 2) END AS account_balance,
        SUM(unapplied_payments) > 0 AS has_unapplied_payment
    FROM term_balances
    GROUP BY pidm, registration_term
),
candidates AS (
    /* Unknown balances require review. A known zero or credit still rules out the account. */
    SELECT *
    FROM balances
    WHERE (past_charges > 0 OR past_charges IS NULL)
      AND (account_balance > 0 OR account_balance IS NULL)
),
identities AS (
    SELECT s.spriden_pidm AS pidm, s.spriden_id, s.spriden_first_name, s.spriden_last_name,
        COUNT(*) OVER (PARTITION BY s.spriden_pidm) AS identity_count,
        ROW_NUMBER() OVER (PARTITION BY s.spriden_pidm ORDER BY
            NULLIF(TRIM(s.spriden_id), '') NULLS LAST, s.spriden_last_name, s.spriden_first_name
        ) AS identity_rank
    FROM saturn.spriden s
    JOIN candidates c ON c.pidm = s.spriden_pidm
    WHERE s.spriden_change_ind IS NULL
),
active_holds AS (
    SELECT c.pidm,
        STRING_AGG(DISTINCT UPPER(TRIM(h.sprhold_hldd_code)), ', '
            ORDER BY UPPER(TRIM(h.sprhold_hldd_code))) AS hold_codes
    FROM candidates c
    JOIN saturn.sprhold h ON h.sprhold_pidm = c.pidm
    WHERE NULLIF(TRIM(h.sprhold_hldd_code), '') IS NOT NULL
      AND (h.sprhold_from_date IS NULL OR CAST(h.sprhold_from_date AS date) <= CURRENT_DATE)
      AND CAST(h.sprhold_to_date AS date) > CURRENT_DATE
    GROUP BY c.pidm
)
SELECT
    s.spriden_id AS "CWID",
    s.spriden_last_name AS "Last Name",
    s.spriden_first_name AS "First Name",
    c.registration_term AS "Registration Term",
    r.registered_sections AS "Registered Sections",
    c.current_charges AS "Current Charges",
    c.past_charges AS "Past Charges",
    h.hold_codes AS "Active Holds",
    CASE WHEN c.has_unapplied_payment THEN 'Yes' ELSE 'No' END AS "Unapplied Payment Found",
    NULLIF(TRIM(
        CASE WHEN c.past_charges IS NULL THEN 'Incomplete prior-term balance. ' ELSE '' END
        || CASE WHEN c.current_charges IS NULL THEN 'Incomplete current-term balance. ' ELSE '' END
        || CASE WHEN c.account_balance IS NULL THEN 'Incomplete all-term account balance. ' ELSE '' END
        || CASE WHEN c.has_unapplied_payment THEN 'Verify unapplied payments in Banner. ' ELSE '' END
        || CASE WHEN COALESCE(s.identity_count, 0) <> 1 OR NULLIF(TRIM(s.spriden_id), '') IS NULL
            THEN 'Missing or duplicate current identity. ' ELSE '' END
    ), '') AS "Review Notes",
    COUNT(*) OVER () AS "Report Row Count"
FROM candidates c
JOIN registered r ON r.pidm = c.pidm
LEFT JOIN identities s ON s.pidm = c.pidm AND s.identity_rank = 1
LEFT JOIN active_holds h ON h.pidm = c.pidm
ORDER BY c.past_charges DESC NULLS LAST, s.spriden_id NULLS LAST, c.pidm;
