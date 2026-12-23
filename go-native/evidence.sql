-- A tightly scoped, replayable observation. No prompts, text, operator notes or account data.
WITH chosen AS (SELECT id,obligation FROM run_index WHERE run_id=?1),
attempts AS (
 SELECT i.run_id,i.id,i.recorded,o.detail,o.status
 FROM chosen c JOIN run_index i ON i.obligation=c.obligation AND i.id<=c.id JOIN outcomes o ON o.id=i.id
 ORDER BY i.id DESC LIMIT 2
)
SELECT json_object('schema','invoice-evidence-v1','run_id',a.run_id,'time',a.recorded,
 'source_sha256',json_extract(a.detail,'$.source_sha256'),'version',json_extract(a.detail,'$.version'),
 'status',a.status,'receipt',json_extract(a.detail,'$.receipt'),'reviewer',json_extract(a.detail,'$.reviewer'),
 'total_cents',json_extract(a.detail,'$.invoice.total_cents'),'currency',json_extract(a.detail,'$.invoice.currency'),
 'purchase',json_extract(a.detail,'$.purchase.status'),
 'source_order',json_extract(a.detail,'$.invoice.purchase_order'),'order_id',json_extract(a.detail,'$.purchase.po'),
 'line_terms',json((SELECT json_group_array(json_array(
     lower(replace(trim(json_extract(value,'$.name')),' ','')),
     json_extract(value,'$.unit_cents'),json_extract(value,'$.quantity')))
     FROM json_each(a.detail,'$.invoice.lines'))),
 'ordered',json_extract(a.detail,'$.purchase.ordered'),'received',json_extract(a.detail,'$.purchase.received'),
 'reasons',json((SELECT json_group_array(json_extract(value,'$.code')) FROM json_each(a.detail,'$.findings'))),
 'stock',json(coalesce((SELECT CASE event WHEN 'read_inventory' THEN json_extract(detail,'$.evidence.stock')
                     WHEN 'report_findings' THEN json_extract(detail,'$.stock') ELSE json_extract(detail,'$.demand') END
     FROM audit WHERE run_id=a.run_id AND (event IN ('read_inventory','report_findings')
       OR (event='lookup_inventory' AND json_type(detail,'$.demand')='array')) ORDER BY id DESC LIMIT 1),'[]')),
 'calls',json((SELECT json_group_array(json_object('tool',json_extract(detail,'$.tool'),
     'id',json_extract(detail,'$.call_id'),'result',json_extract(detail,'$.result_id'),
     'extraction_id',json_extract(detail,'$.source_call'),'inventory_id',json_extract(detail,'$.lookup_id'),
     'report_id',coalesce(json_extract(vp_report,'$.call_id'), json_extract(detail,'$.report_call')),
     'vp_id',json_extract(detail,'$.vp_call'),
     'version',coalesce(json_extract(detail,'$.version'),json_extract(vp_report,'$.version'),json_extract(detail,'$.evidence.version')),
     'decision',coalesce(json_extract(detail,'$.decision.recommendation'),json_extract(detail,'$.status'),json_extract(detail,'$.verdict'))))
     FROM (
        -- Earlier Go builds saved the VP snapshot on the proposal. Read it
        -- only if the recorded request and result match this exact tool call.
        SELECT x.detail, CASE WHEN x.event='get_validation_snapshot' THEN
          coalesce(json_extract(x.detail,'$.evidence.report'), (
            SELECT json_extract(p.detail,'$.lookup.local_snapshot.report')
            FROM audit p WHERE p.run_id=x.run_id AND p.event='proposal'
             AND json_extract(p.detail,'$.lookup.requested_call_id')=json_extract(x.detail,'$.call_id')
             AND json_extract(p.detail,'$.lookup.returned_call_id')=json_extract(x.detail,'$.result_id')
            ORDER BY p.id DESC LIMIT 1)) END AS vp_report
        FROM audit x WHERE x.run_id=a.run_id AND json_type(x.detail,'$.call_id')='text'
        AND json_type(x.detail,'$.tool')='text' ORDER BY x.id))),
 'grok',json((SELECT json_object('attempts',count(*),
     'wait_ms',sum(json_extract(detail,'$.wait_ms')),
     'request_ms',sum(json_extract(detail,'$.request_ms')))
     FROM audit WHERE run_id=a.run_id AND event='grok_request' HAVING count(*)>0)),
 'delays',(SELECT count(*) FROM audit WHERE run_id=a.run_id AND event='rate_limited'))
FROM attempts a ORDER BY a.id DESC;
