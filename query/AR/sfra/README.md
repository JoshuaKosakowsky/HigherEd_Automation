# Student Financial Responsibility Agreement (SFRA)

The read-only SFRA report uses the same SQL in Insights and the desktop app.
Both return `id`, `last_name`, and `first_name` in CWID order.

## Set up the question in Insights

1. Run `validate_sfra_schema.sql` in the target Banner database and check for
   any `MISSING` fields.
2. Create a native SQL question in that database. Paste
   [`eligible_students_insights.sql`](eligible_students_insights.sql).
3. Configure the two variables in the query sidebar.

   | Variable | Type | Configuration |
   | --- | --- | --- |
   | `term_codes` | Basic **Text** | Label **Banner terms**. Enable **People can pick → Multiple values**. Enter each six-digit term as a separate value. |
   | `hold_cutoff` | Basic **Date** | Label **AB hold cutoff date (inclusive)**. Pick one calendar date. |

4. Supply both parameters before running. Keep the first run's cutoff for
   subsequent runs in the same cycle. Save the question as **SFRA — Student
   Financial Responsibility Agreement** in the authorized Insights collection.
5. Use **Download results** to export the question as Excel or CSV.

See [Metabase's basic SQL parameter settings](https://www.metabase.com/docs/latest/questions/native-editor/basic-sql-parameters)
and [export instructions](https://www.metabase.com/docs/latest/questions/exporting-results).

## Run from the desktop app

Administrators select **Connections → SFRA — Student Financial Responsibility Agreement**.
Choose TEST or PROD and enter one six-digit Banner term or a comma-separated
list. Select **Choose date…** to pick the inclusive **AB hold cutoff date** in
the calendar, or select **Use today** for the first run. The app saves the
chosen date for your workstation user and restores it when you reopen the app.
Keep that date for later runs in the same cycle. Click the displayed date to
change it when starting a new cycle.
Select **Run selected query and save Excel**.

## Selection rules

- At least one SFBRGRP row in the selected terms must have a registration group
  other than NULL or `NOT_ELIG`. A `NOT_ELIG` row does not override a separate
  qualifying row. Multiple matching rows or terms do not multiply the result.
- Any `AB` hold for the person starting **on or after** the cutoff excludes them.
  An earlier `AB` hold, an `AB` hold with no start date, or a different hold code
  does not exclude them. There is no end-date, release, or active-status filter.
- Use the current Banner identity (`SPRIDEN_CHANGE_IND IS NULL`), which Banner
  treats as one per person. Historical names and previous IDs do not appear.
  Distinct people with the same name remain separate.

For example, a synthetic student with current name Joshua, historical name Josh,
and qualifying rows in both `209910` and `209955` appears once when both terms
are entered. For a cutoff of `2098-11-04`, an `AB` hold from `2098-11-03` does
not exclude them, but an `AB` hold from `2098-11-04` does.

## Verification and extraction

Compare a first Insights download with the application export using the same
terms and cutoff. The app renders the term and date parameters in the same SQL
file, then adds two internal columns for checking row counts and continuity
across API pages. It omits those columns from Excel. Each page is a separate
database read.
