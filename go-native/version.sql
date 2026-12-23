SELECT CASE
 WHEN r.version IS NOT NULL THEN r.version<>?2
 ELSE k.disputed=1 OR k.first_version<>?2 OR ?3<>'' END
 FROM invoice_keys k LEFT JOIN confirmed_version r USING(business_key)
 WHERE k.business_key=?1;
