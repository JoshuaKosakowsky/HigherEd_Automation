SELECT a.cwid, COUNT(*) AS carry_rows,
       CASE WHEN COUNT(*) = 1 THEN MAX(x.ttvxrcn_unreported) END AS unreported
FROM accounts a JOIN __CARRY_TABLE__ x ON x.ttvxrcn_pidm = a.pidm
WHERE x.ttvxrcn_tax_year = '__YEAR__'
GROUP BY a.cwid
