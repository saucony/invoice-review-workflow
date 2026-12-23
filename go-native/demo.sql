-- Synthetic buyer master data for empty demo ledgers. Both hosts load the same records.
BEGIN IMMEDIATE;
CREATE TEMP TABLE initial_load AS SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM migrations WHERE name='procurement-v1')
 AND NOT EXISTS(SELECT 1 FROM suppliers) AND NOT EXISTS(SELECT 1 FROM purchase_orders)
 AND NOT EXISTS(SELECT 1 FROM deliveries);
INSERT INTO suppliers(slug,supplier_id,payee_id)
SELECT column1,column2,column3 FROM (VALUES
 ('widgets inc.','ACME/S01','P01'),('gadgets co.','ACME/S02','P02'),
 ('precision parts ltd.','ACME/S04','P04'),('global supply chain partners','ACME/S05','P05'),
 ('acme industrial supplies','ACME/S06','P06'),('megawidgets corp','ACME/S07','P07'),
 ('consolidated materials group','ACME/S10','P10'),('summit manufacturing co.','ACME/S11','P11'),
 ('quickship distributers','ACME/S12','P12'),('atlas industrial supply','ACME/S13','P13'),
 ('techparts international','ACME/S14','P14'),('reliable components inc.','ACME/S15','P15'),
 ('benchmark supplies','ACME/LOAD','LOAD'),('north wind ltd.','ACME/NW','PNW')
) WHERE EXISTS(SELECT 1 FROM initial_load);
-- Terms are [product, unit cents, ordered units]. Rush requires explicit approval.
INSERT INTO purchase_orders
SELECT column1,column2,column3,column4,column5,column6,column7,column8,column9 FROM (VALUES
 ('ACME/S01','INV-1001','PO-41','USD','2026-02-01',0,0,'current','[["widgeta",25000,10],["widgetb",50000,5]]'),
 ('ACME/S02','INV-1002','PO-42','USD','2026-01-30',0,0,'current','[["gadgetx",75000,20]]'),
 ('ACME/S04','INV-1004','PO-44','USD','2026-02-22',14000,0,'disputed','[["widgeta",25000,3],["widgetb",50000,2]]'),
 ('ACME/S06','INV-1006','PO-46','USD','2026-02-10',0,0,'current','[["widgeta",25000,5],["widgetb",50000,3]]'),
 ('ACME/S10','INV-1010','PO-50','USD','2026-02-26',33500,15000,'current','[["widgeta",25000,8],["widgetb",50000,4],["gadgetx",75000,2],["widgeta:rush",30000,4]]'),
 ('ACME/S11','INV-1011','PO-51','USD','2026-02-20',0,0,'current','[["widgeta",25000,6],["widgetb",50000,3]]'),
 ('ACME/S12','INV-1012','PO-20260115','USD','2026-02-25',47500,0,'current','[["widgeta",25000,12],["widgetb",50000,7],["gadgetx",75000,4]]'),
 ('ACME/S14','INV-1014','PO-54','EUR','2026-02-26',37500,0,'current','[["widgeta",22500,10],["widgetb",47500,5]]'),
 ('ACME/S15','INV-1015','PO-55','USD','2026-02-28',0,0,'current','[["widgeta",25000,10],["widgetb",50000,5],["gadgetx",75000,2]]'),
 ('ACME/NW','INV-7901','PO-60','USD','2027-01-30',0,0,'current','[["widgeta",25000,1]]')
) WHERE EXISTS(SELECT 1 FROM initial_load);
INSERT INTO deliveries SELECT column1,column2,column3 FROM (VALUES
 ('PO-41','GR-61','{"widgeta":10,"widgetb":5}'),('PO-42','GR-62','{"gadgetx":20}'),
 ('PO-44','GR-64','{"widgeta":3,"widgetb":2}'),('PO-46','GR-66','{"widgeta":5,"widgetb":3}'),
 ('PO-50','GR-70','{"widgeta":12,"widgetb":4,"gadgetx":2}'),('PO-51','GR-71','{"widgeta":6,"widgetb":3}'),
 ('PO-20260115','GR-72','{"widgeta":12,"widgetb":7,"gadgetx":4}'),
 ('PO-54','GR-74','{"widgeta":10,"widgetb":6}'),('PO-55','GR-75','{"widgeta":10,"widgetb":5,"gadgetx":2}'),
 ('PO-60','GR-80','{"widgeta":1}')
) WHERE EXISTS(SELECT 1 FROM initial_load);
INSERT OR IGNORE INTO allocations
 SELECT d.receiving_id,p.business_key,p.receipt FROM payments p
 JOIN suppliers s ON s.slug=json_extract(p.business_key,'$[0]')
 JOIN purchase_orders o ON o.supplier_id=s.supplier_id AND o.invoice_no=json_extract(p.business_key,'$[1]')
 JOIN deliveries d ON d.po=o.po WHERE EXISTS(SELECT 1 FROM initial_load);
-- Existing v1 demo ledgers get the same addresses once. Never restore edited or removed rows.
INSERT OR IGNORE INTO supplier_addresses(supplier_id,address)
SELECT s.supplier_id,a.column3 FROM (VALUES
 ('ACME/S01','widgets inc.','100 Main St, Chicago, IL 60601'),
 ('ACME/S04','precision parts ltd.','742 Evergreen Terrace, Springfield, IL 62704'),
 ('ACME/S05','global supply chain partners','1600 Pennsylvania Ave, Washington, DC 20500'),
 ('ACME/S13','atlas industrial supply','500 Commerce Blvd, Detroit, MI 48201')
) AS a JOIN suppliers s ON s.supplier_id=a.column1 AND s.slug=a.column2
WHERE NOT EXISTS(SELECT 1 FROM migrations WHERE name='addresses-v1')
 AND (EXISTS(SELECT 1 FROM initial_load) OR EXISTS(SELECT 1 FROM migrations WHERE name='procurement-v1'));
INSERT OR IGNORE INTO migrations VALUES('procurement-v1'),('addresses-v1');
DROP TABLE initial_load;
COMMIT;
