INSERT INTO case_actions(run_id,sequence,owner,action,note,at,actor)
SELECT i.run_id,?2+1,?3,?4,?5,?6,?7 FROM run_index i JOIN outcomes o USING(id)
WHERE i.run_id=?1 AND coalesce((SELECT max(sequence) FROM case_actions WHERE run_id=i.run_id),0)=?2
AND NOT EXISTS(SELECT 1 FROM case_actions WHERE run_id=i.run_id AND action IN ('returned','signed'))
AND NOT EXISTS(SELECT 1 FROM run_index newer WHERE newer.obligation=i.obligation AND newer.id>i.id)
AND (?4<>'signed' OR EXISTS(
 SELECT 1 FROM current_basis b JOIN invoice_keys k ON k.business_key=i.obligation
 JOIN purchase_orders po ON po.po=json_extract(o.detail,'$.purchase.po')
 LEFT JOIN confirmed_version c ON c.business_key=i.obligation
 WHERE b.run_id=i.run_id
 AND po.currency=json_extract(o.detail,'$.invoice.currency') AND po.tax=json_extract(o.detail,'$.invoice.tax_cents')
 AND po.freight=json_extract(o.detail,'$.invoice.shipping_cents') AND po.due_date=json_extract(o.detail,'$.invoice.due_date')
 AND (c.version=json_extract(o.detail,'$.version') OR (c.version IS NULL AND k.disputed=0 AND k.first_version=json_extract(o.detail,'$.version')))
 AND NOT EXISTS(SELECT 1 FROM payments WHERE business_key=i.obligation)
))
AND ((o.status IN ('needs_review','rejected') AND ?4 IN ('assigned','returned'))
 OR (o.status='approved' AND ?4 IN ('assigned','returned','signed')))
