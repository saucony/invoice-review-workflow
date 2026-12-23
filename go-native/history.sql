SELECT o.detail, i.recorded, i.codes,
  coalesce((SELECT p.codes FROM run_index p WHERE p.obligation=i.obligation AND p.id<i.id ORDER BY p.id DESC LIMIT 1),'—'),
  coalesce(a.owner,''), coalesce(a.action,''), coalesce(a.sequence,0), coalesce(a.note,''),
  (SELECT p.run_id FROM run_index p WHERE p.obligation=i.obligation ORDER BY p.id DESC LIMIT 1),
  coalesce((SELECT p.run_id FROM run_index p WHERE p.obligation=i.obligation AND p.id<i.id ORDER BY p.id DESC LIMIT 1),'')
FROM run_index i JOIN outcomes o ON i.id=o.id
LEFT JOIN case_actions a ON a.run_id=i.run_id AND a.sequence=(SELECT max(sequence) FROM case_actions WHERE run_id=i.run_id)
WHERE (?1='' OR o.status=?1)
AND (?2<>'inbox' OR (o.status IN ('needs_review','rejected') AND coalesce(a.action,'')<>'returned'))
AND (?2='all' OR NOT EXISTS(SELECT 1 FROM run_index n WHERE n.obligation=i.obligation AND n.id>i.id))
AND (?3='[]' OR NOT EXISTS(SELECT 1 FROM json_each(?3) WHERE instr(i.search||' '||lower(coalesce(a.owner,'')||' '||coalesce(a.action,'')),lower(value))=0))
AND (?4='' OR i.run_id=?4)
ORDER BY i.id DESC LIMIT ?5 OFFSET ?6
