-- Read only. Replay a single quantity against the frozen validation snapshot.
-- No access to live inventory, outcomes, approvals or payment tables is needed.
WITH items AS (
 SELECT json_extract(value,'$.sku') AS sku, json_extract(value,'$.requested') AS requested,
        json_extract(value,'$.available') AS observed
 FROM json_each(?1,'$.stock')
), candidate AS (
 SELECT *, CASE WHEN sku=?2 THEN ?3 ELSE observed END AS units FROM items
), blockers(code) AS (
 SELECT value FROM json_each(?1,'$.reasons') WHERE value<>'insufficient_stock'
 UNION SELECT 'insufficient_stock' WHERE EXISTS(SELECT 1 FROM candidate WHERE requested>units)
 UNION SELECT 'unknown_product' WHERE EXISTS(SELECT 1 FROM candidate WHERE observed IS NULL)
 UNION SELECT 'incomplete_snapshot' WHERE json_extract(?1,'$.status') IN ('needs_review','rejected')
      AND json_array_length(?1,'$.reasons')=0
)
SELECT json_object('sku',sku,'observed',observed,'requested',requested,'units',units,
 'short_by',max(0,requested-units),'remaining',json((SELECT json_group_array(code) FROM blockers)),
 'stock_pass',json(CASE WHEN NOT EXISTS(SELECT 1 FROM candidate WHERE units<requested OR units IS NULL) THEN 'true' ELSE 'false' END))
FROM candidate WHERE sku=?2 AND typeof(observed)='integer'
 AND NOT EXISTS(SELECT 1 FROM items WHERE typeof(requested)<>'integer' OR requested<=0)
 AND json_extract(?1,'$.schema')='invoice-evidence-v1' AND typeof(?3)='integer' AND ?3 BETWEEN 0 AND 1000000000;
