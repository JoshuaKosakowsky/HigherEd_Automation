# Accounts Receivable SQL reports

The AR queries are grouped by operational purpose. Each family contains a
README and a read-only schema inventory that should be run before a report is
first configured in a new Insights environment.

| Family | Purpose | Main queries |
| --- | --- | --- |
| [Aging](aging/README.md) | Dashboard totals for four non-overlapping aging buckets | `0-30Days.sql`, `31-60Days.sql`, `61-90Days.sql`, `91+Days.sql` |
| [Activity](activity/README.md) | Write-off activity lookup, staff-filtered TGIACCD extracts, all-date W&F source transactions and current/recent TBRACCD activity | `write_off_activity.sql`, `tgiaccd_transactions.sql`, `wf_mines_balance_transactions.sql`, `Current_month_activity.sql`, `Last_month_activity.sql`, `Current_month_payment_activity.sql`, `Last_month_payment_activity.sql`, `Current_month_loan_activity.sql` |
| [Refunds](refunds/README.md) | Refund decision support and allocation diagnostics | `Refunds.sql`, `Refund_allocation_diagnostic.sql` |
| [Contact information](contact_information/README.md) | Student contact lookup and refund-check recipient contacts for AP matching | `student_preferred_contacts.sql`, `refund_check_contacts.sql` |
| [Sponsors](sponsors/README.md) | Sponsored-student contracts and student/sponsor balances | `sponsored_student_summary.sql` |
| [Loans](loans/README.md) | Historical institutional-loan borrowers with recent graduation/withdrawal or possible stop-out, classified by input-term enrollment | `institutional_loan_exit_review.sql` |
| [Term corrections](term_corrections/README.md) | Available cash payments posted to a term with no charge history | `payments_without_charges.sql` |
| [SFRA](sfra/README.md) | Current student identities with qualifying registration groups and no AB hold starting on or after the selected cutoff | `eligible_students_insights.sql` |
| [Holds](holds/README.md) | Current-term registration with all-term debt; [registered students with debt from any earlier term](holds/README.md#prior-term-nonpayment-review); term balances without current AU; [in-house collections](holds/README.md#in-house-collections); [all TSAACCT codes and balances](holds/README.md#tsaacct-delinquency-codes-and-current-balances); RH delinquency; outreach excluding CO; W&F reconciliation; historical CO demographic/academic profiles | `current_term_account_balances.sql`, `prior_term_nonpayment.sql`, `term_balances_no_au.sql`, `in_house_collections.sql`, `tsaacct_delinquency_balances.sql`, `rh_delinquency.sql`, `deliquent_student_accounts.sql`, `collections_tracking.sql`, `collections_student_profile.sql` |
| [1098-T](tax_1098t/README.md) | Compare signed TSAAREV totals with TSATAXN and check Box 1 carryover | App templates `reconcile.sql` and `carryover.sql` |
| [Canadian tax](canadian_tax/README.md) | TL11A source-data preparation for a CWID/year, fee review and exchange-rate provenance | API transaction, enrollment and term-effective program templates |
| [Late fees](late_fees/README.md) | App student review with identities, balances, posted fees, holds and shared staff waivers; TEST/PROD inventories and exact preserved-result comparison | `late_fee_student_review.sql`, `late_fee_populations.sql`, `late_fee_waiver_source_check.sql`, `compare_late_fee_populations.sql` |

## Shared operating principles

- These are read-only reports. They do not update Banner.
- Run the family's `validate_*_schema.sql` query before relying on a report in a
  new Insights database or after an Ellucian schema change.
- Preserve existing output columns, parameter names, and financial signs when
  editing a report; saved Insights questions and operational exports may depend
  on them.
- Validate financial totals against the applicable Banner form before a new or
  changed query becomes operational.
- Do not export or commit production student data to this repository.

The aging queries, `activity/tgiaccd_transactions.sql` and
`activity/wf_mines_balance_transactions.sql` use Insights/Metabase
template tags (`{{...}}` and, where applicable, `[[...]]`).
The other report families are native PostgreSQL-flavored SQL unless their README
states otherwise.

## Internal Historical Trends templates

`trends/transactions_extract.sql` and `reference/detail_codes_extract.sql` are
rendered by the application, not standalone Insights questions. Their
`__...__` markers must be supplied by the validated Python extractors. They use
the TBRACCD/SPRIDEN and TBBDETC fields covered by
[the activity schema inventory](activity/validate_activity_schema.sql).
See [Historical Trends](../../workflows/trends/README.md) for paging, count
checks, shared-reference refresh, and output safeguards.
