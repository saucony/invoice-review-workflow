-- The live graph has a seven-minute budget. Leave a grace period for a final write.
-- Never replay a metered request or infer an approval after process loss.
INSERT INTO outcomes(run_id,source,status,detail)
SELECT j.run_id,j.source,'needs_review',
  json_object('run_id',j.run_id,'source',j.source,'source_sha256',j.digest,
   'recorded_at',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'reviewer',j.mode,
   'invoice',NULL,'receipt',NULL,'status','needs_review',
   'findings',json_array(json_object('code','interrupted','level','review',
   'detail','Review interrupted during '||j.stage||'. Check the audit history and start a fresh review.')))
FROM jobs j WHERE julianday(j.updated) < julianday('now','-10 minutes')
AND NOT EXISTS(SELECT 1 FROM outcomes o WHERE o.run_id=j.run_id);
