CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT PRIMARY KEY, label TEXT NOT NULL, quantity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_keys (
    business_key TEXT PRIMARY KEY, first_version TEXT NOT NULL,
    disputed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS documents (
    sha256 TEXT NOT NULL, source TEXT NOT NULL, business_key TEXT NOT NULL,
    version TEXT NOT NULL, contents TEXT NOT NULL, PRIMARY KEY (sha256, source)
);
CREATE TABLE IF NOT EXISTS payments (
    business_key TEXT PRIMARY KEY, version TEXT NOT NULL, amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL, receipt TEXT NOT NULL UNIQUE, paid_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    run_id TEXT PRIMARY KEY, business_key TEXT NOT NULL, version TEXT NOT NULL,
    available INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, stage TEXT NOT NULL, event TEXT NOT NULL,
    at TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outcomes_by_run ON outcomes(run_id, id);
CREATE INDEX IF NOT EXISTS documents_by_invoice ON documents(business_key, version);

CREATE INDEX IF NOT EXISTS audit_run ON audit(run_id,id);

-- One buyer per ledger. Immutable supplier slugs preserve historical business keys.
-- These are synthetic procurement records. Only an administrator supplies them.
CREATE TABLE IF NOT EXISTS suppliers(
 slug TEXT PRIMARY KEY, supplier_id TEXT NOT NULL UNIQUE, payee_id TEXT NOT NULL UNIQUE,
 enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
);
CREATE TABLE IF NOT EXISTS purchase_orders(
 supplier_id TEXT NOT NULL, invoice_no TEXT NOT NULL, po TEXT NOT NULL UNIQUE,
 currency TEXT NOT NULL, due_date TEXT NOT NULL, tax INTEGER NOT NULL, freight INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('current','disputed','cancelled')),
 terms TEXT NOT NULL CHECK(json_valid(terms)), PRIMARY KEY(supplier_id, invoice_no)
);
CREATE TABLE IF NOT EXISTS deliveries(
 po TEXT PRIMARY KEY, receiving_id TEXT NOT NULL UNIQUE, received TEXT NOT NULL CHECK(json_valid(received))
);
CREATE TABLE IF NOT EXISTS allocations(
 receiving_id TEXT PRIMARY KEY, business_key TEXT UNIQUE NOT NULL, receipt TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS supplier_addresses(
 supplier_id TEXT PRIMARY KEY, address TEXT NOT NULL
);

-- Append-only actions never alter the original recommendation or authorize funds.
CREATE TABLE IF NOT EXISTS case_actions(
 run_id TEXT NOT NULL, sequence INTEGER NOT NULL, owner TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('assigned','returned','signed')),
 note TEXT NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL,
 PRIMARY KEY(run_id, sequence)
);
CREATE TABLE IF NOT EXISTS run_index(
 id INTEGER PRIMARY KEY, run_id TEXT UNIQUE NOT NULL, obligation TEXT NOT NULL, recorded TEXT NOT NULL,
 search TEXT NOT NULL, codes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts ON run_index(obligation, id);
CREATE TABLE IF NOT EXISTS jobs(
 run_id TEXT PRIMARY KEY, source TEXT NOT NULL, digest TEXT NOT NULL,
 mode TEXT NOT NULL, review_only INTEGER NOT NULL, stage TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS job_progress AFTER INSERT ON audit
 WHEN NEW.stage NOT IN ('ingestion','payment','operator')
 BEGIN UPDATE jobs SET stage=NEW.event,updated=NEW.at WHERE run_id=NEW.run_id; END;
CREATE VIEW IF NOT EXISTS project_run AS
 SELECT o.id,o.run_id,COALESCE(d.business_key,o.run_id) AS obligation,
 COALESCE(json_extract(o.detail,'$.recorded_at'),
 (SELECT at FROM audit WHERE run_id=o.run_id ORDER BY id LIMIT 1),'') AS recorded,
 lower(o.source||' '||o.run_id||' '||o.status||' '||
 coalesce(json_extract(o.detail,'$.invoice.number'),'')||' '||coalesce(json_extract(o.detail,'$.invoice.vendor'),'')||' '||
 coalesce(json_extract(o.detail,'$.runtime'),'')||' '||coalesce(json_extract(o.detail,'$.reviewer'),'')||' '||
 coalesce(json_extract(o.detail,'$.receipt'),'')||' '||coalesce(json_extract(o.detail,'$.findings'),'')||' '||
 coalesce(json_extract(o.detail,'$.purchase.po'),'')) AS search,
 coalesce((SELECT group_concat(json_extract(value,'$.code'),' · ') FROM json_each(o.detail,'$.findings')),'') AS codes
 FROM outcomes o LEFT JOIN documents d ON d.sha256=json_extract(o.detail,'$.source_sha256') AND d.source=o.source;
CREATE TRIGGER IF NOT EXISTS record_run AFTER INSERT ON outcomes BEGIN
 INSERT INTO run_index SELECT * FROM project_run WHERE id=NEW.id;
 DELETE FROM jobs WHERE run_id=NEW.run_id;
END;
BEGIN IMMEDIATE;
INSERT OR IGNORE INTO run_index SELECT * FROM project_run WHERE id>COALESCE((SELECT max(id) FROM run_index),0);
INSERT OR IGNORE INTO inventory
 SELECT * FROM (VALUES('widgeta','WidgetA',15),('widgetb','WidgetB',10),('gadgetx','GadgetX',5),('fakeitem','FakeItem',0))
 WHERE NOT EXISTS(SELECT 1 FROM migrations WHERE name='inventory') AND NOT EXISTS (SELECT 1 FROM inventory);
INSERT OR IGNORE INTO migrations VALUES('inventory');
COMMIT;

-- Roll back a late worker's whole decision transaction if its lease expired.
CREATE TRIGGER IF NOT EXISTS one_terminal_outcome BEFORE INSERT ON outcomes
 WHEN EXISTS(SELECT 1 FROM outcomes WHERE run_id=NEW.run_id)
 BEGIN SELECT RAISE(ABORT,'review already finished'); END;

-- Procurement may explicitly select an observed financial version after reconciling
-- the independent order. A newly discovered version invalidates the selection.
CREATE TABLE IF NOT EXISTS reconciliations(
 id INTEGER PRIMARY KEY, business_key TEXT NOT NULL, version TEXT NOT NULL,
 variants INTEGER NOT NULL, po TEXT NOT NULL, reference TEXT NOT NULL,
 at TEXT NOT NULL, CHECK(length(reference) BETWEEN 5 AND 180)
);
CREATE INDEX IF NOT EXISTS reconciled_invoice ON reconciliations(business_key,id);
CREATE VIEW IF NOT EXISTS confirmed_version AS
 SELECT r.business_key,r.version,r.reference,r.at FROM reconciliations r
 JOIN suppliers s ON s.slug=json_extract(r.business_key,'$[0]') AND s.enabled=1
 JOIN purchase_orders p ON p.supplier_id=s.supplier_id AND p.invoice_no=json_extract(r.business_key,'$[1]')
  AND p.po=r.po AND p.state='current'
 WHERE r.id=(SELECT max(id) FROM reconciliations WHERE business_key=r.business_key)
 AND r.variants=(SELECT count(DISTINCT version) FROM documents WHERE business_key=r.business_key)
 AND EXISTS(SELECT 1 FROM documents WHERE business_key=r.business_key AND version=r.version);

-- Compare against the latest scoped agent observation, or the rules-only snapshot.
-- Never release a changed payee or substitute a new delivery under the same invoice.
CREATE VIEW IF NOT EXISTS decision_basis AS
 SELECT a.run_id,a.id,
 CASE WHEN a.event='read_inventory' THEN json_extract(a.detail,'$.evidence.stock')
      ELSE json_extract(a.detail,'$.demand') END AS demand,
 CASE WHEN a.event='read_inventory' THEN json_extract(a.detail,'$.evidence.purchase')
      ELSE json_extract(a.detail,'$.purchase') END AS purchase
 FROM audit a WHERE a.event IN ('read_inventory','lookup_inventory')
 AND a.id=(SELECT x.id FROM audit x WHERE x.run_id=a.run_id AND x.event IN ('read_inventory','lookup_inventory')
 ORDER BY x.event='read_inventory' DESC,x.id DESC LIMIT 1);
CREATE VIEW IF NOT EXISTS current_basis AS
 SELECT b.run_id FROM decision_basis b JOIN suppliers s ON s.supplier_id=json_extract(b.purchase,'$.supplier_id')
 JOIN purchase_orders p ON p.supplier_id=s.supplier_id AND p.po=json_extract(b.purchase,'$.po')
 JOIN deliveries d ON d.po=p.po AND d.receiving_id=json_extract(b.purchase,'$.receiving_id')
 WHERE s.enabled=1 AND s.payee_id=json_extract(b.purchase,'$.payee_id') AND p.state='current'
 AND json(p.terms)=json(json_extract(b.purchase,'$.ordered'))
 AND json_array_length(b.demand)>0
 AND NOT EXISTS(SELECT 1 FROM json_each(b.demand) i LEFT JOIN inventory v ON v.sku=json_extract(i.value,'$.sku')
   WHERE v.quantity IS NULL OR v.quantity IS NOT json_extract(i.value,'$.available')
   OR json_extract(i.value,'$.requested') IS NOT (SELECT value FROM json_each(d.received)
      WHERE key=json_extract(i.value,'$.sku')))
 AND (SELECT count(*) FROM json_each(d.received))=json_array_length(b.demand);

-- An order or delivery enriches validation when available. Preserve the precise
-- evidence that actually existed at the lookup, including the absence of a PO.
CREATE VIEW IF NOT EXISTS release_basis AS
 SELECT run_id FROM current_basis
 UNION ALL
 SELECT b.run_id FROM decision_basis b
 LEFT JOIN suppliers s ON s.slug=json_extract(json_extract(b.purchase,'$.business_key'),'$[0]')
 LEFT JOIN purchase_orders p ON p.supplier_id=s.supplier_id
    AND p.invoice_no=json_extract(json_extract(b.purchase,'$.business_key'),'$[1]')
 WHERE json_extract(b.purchase,'$.status') IN ('inventory','ordered')
 AND COALESCE(s.enabled,1)=1 AND COALESCE(s.payee_id,'')=json_extract(b.purchase,'$.payee_id')
 AND COALESCE(p.po,'')=json_extract(b.purchase,'$.po')
 AND (p.po IS NULL OR (p.state='current' AND json(p.terms)=json(json_extract(b.purchase,'$.ordered'))
     AND NOT EXISTS(SELECT 1 FROM deliveries WHERE po=p.po)))
 AND json_array_length(b.demand)>0
 AND NOT EXISTS(SELECT 1 FROM json_each(b.demand) i LEFT JOIN inventory v ON v.sku=json_extract(i.value,'$.sku')
     WHERE v.quantity IS NULL OR v.quantity IS NOT json_extract(i.value,'$.available'));

-- Producers may insert a filename and UTF-8 text or binary PDF directly.
-- File drops and DB inserts share the same claim and recovery mechanism.
CREATE TABLE IF NOT EXISTS incoming_invoices(
 id INTEGER PRIMARY KEY, filename TEXT NOT NULL, content BLOB NOT NULL,
 origin TEXT NOT NULL DEFAULT 'sqlite', digest TEXT,
 state TEXT NOT NULL DEFAULT 'pending', run_id TEXT, note TEXT,
 claimed_at INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS incoming_file_version
 ON incoming_invoices(filename,digest) WHERE origin='file';
CREATE INDEX IF NOT EXISTS intake_queue ON incoming_invoices(state,id);
CREATE INDEX IF NOT EXISTS intake_document ON incoming_invoices(digest,state);
CREATE INDEX IF NOT EXISTS intake_trace ON incoming_invoices(run_id);
CREATE TRIGGER IF NOT EXISTS changed_incoming_invoice AFTER UPDATE OF content,filename ON incoming_invoices
 WHEN NEW.content IS NOT OLD.content OR NEW.filename IS NOT OLD.filename
 BEGIN UPDATE incoming_invoices SET digest=NULL, state='pending',attempts=0,run_id=NULL,note=NULL,claimed_at=NULL
 WHERE id=NEW.id; END;

-- Evidence for the live VP's second look travels with this run and financial version.
CREATE VIEW IF NOT EXISTS vp_clearance AS
 SELECT v.run_id, json_extract(v.detail,'$.evidence.report.version') AS version
 FROM audit v
 WHERE v.stage='approval' AND v.event='get_validation_snapshot'
   AND json_extract(v.detail,'$.model') <> 'simulation'
   AND json_extract(v.detail,'$.evidence.refreshed')=1
   AND json_extract(v.detail,'$.evidence.report.status')='clear'
   AND json_extract(v.detail,'$.decision.recommendation')='approve'
   AND 2 <= (SELECT count(DISTINCT json_extract(x.detail,'$.call_id')) FROM audit x
      WHERE x.run_id=v.run_id AND x.event='read_inventory' AND x.id<v.id
      AND json_extract(x.detail,'$.evidence.version')=json_extract(v.detail,'$.evidence.report.version'));

-- Keep the incoming row identity even if its producer replaces the bytes
-- while a provider is answering. Recheck it in the receipt transaction.
CREATE TABLE IF NOT EXISTS incoming_reviews(
 run_id TEXT PRIMARY KEY, incoming_id INTEGER NOT NULL, digest TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS superseded_input AS
 SELECT link.run_id FROM incoming_reviews link LEFT JOIN incoming_invoices i ON i.id=link.incoming_id
 WHERE i.digest IS NOT link.digest OR i.state IS NOT 'processing';
