-- Index lookup by permanent supplier slug and invoice. The caller holds the
-- write transaction on the second read. A receipt consumes one unique delivery.
SELECT COALESCE(s.supplier_id,''), COALESCE(s.payee_id,''), COALESCE(o.po,''), COALESCE(d.receiving_id,''),
       COALESCE(o.terms,'[]'), COALESCE(d.received,'{}'),
       CASE WHEN s.enabled<>1 THEN 'supplier_disabled'
            WHEN ?7<>'' AND NOT EXISTS(SELECT 1 FROM supplier_addresses a
                 WHERE a.supplier_id=s.supplier_id AND a.address=?7) THEN 'source_uncertainty'
            WHEN o.po IS NULL AND s.slug IS NULL AND EXISTS(
                 SELECT 1 FROM purchase_orders WHERE invoice_no=json_extract(?1,'$[1]')) THEN 'unknown_supplier'
            WHEN o.po IS NULL AND EXISTS(SELECT 1 FROM purchase_orders WHERE po=?6) THEN 'order_reference'
            WHEN o.po IS NULL THEN 'inventory'
            WHEN o.state<>'current' THEN 'order_disputed'
            WHEN ?6<>'' AND o.po<>?6 THEN 'order_reference'
            WHEN o.currency<>?2 OR o.due_date<>?3 OR o.tax<>?4 OR o.freight<>?5 THEN 'order_terms'
            WHEN d.receiving_id IS NULL THEN 'ordered'
            WHEN a.business_key IS NOT NULL AND a.business_key<>?1 THEN 'delivery_allocated'
            WHEN EXISTS(SELECT 1 FROM allocations WHERE business_key=?1 AND receiving_id<>d.receiving_id) THEN 'delivery_changed'
            ELSE '' END
FROM (SELECT 1) AS invoice LEFT JOIN suppliers s ON s.slug=json_extract(?1,'$[0]')
LEFT JOIN purchase_orders o ON o.supplier_id=s.supplier_id AND o.invoice_no=json_extract(?1,'$[1]')
LEFT JOIN deliveries d ON d.po=o.po
LEFT JOIN allocations a ON a.receiving_id=d.receiving_id
