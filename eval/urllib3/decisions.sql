\echo == Decision threads, corroborated or not, with their PRs and issues
SELECT d.node_id, d.status, dn.thread_key,
       (SELECT string_agg(DISTINCT pr.external_id, ',') FROM edge e JOIN node pr ON pr.id = e.dst_node_id
         WHERE e.src_node_id = d.node_id AND e.edge_type = 'implemented_by' AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS prs,
       (SELECT string_agg(DISTINCT i.external_id, ',') FROM edge e JOIN node i ON i.id = e.dst_node_id
         WHERE e.src_node_id = d.node_id AND e.edge_type = 'motivated_by' AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS issues,
       EXISTS (SELECT 1 FROM node t JOIN edge e ON (e.src_node_id = t.id OR e.dst_node_id = t.id)
                WHERE t.thread_key = dn.thread_key AND e.evidence_tier = 'corroborated'
                  AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS corroborated
  FROM decision d JOIN node dn ON dn.id = d.node_id
 ORDER BY prs;
\echo == Decision PRs authored by a bot
SELECT pr.external_id, p.title
  FROM decision d JOIN edge e ON e.src_node_id = d.node_id AND e.edge_type = 'implemented_by'
  JOIN node pr ON pr.id = e.dst_node_id
  JOIN edge c ON c.dst_node_id = pr.id AND c.edge_type = 'created'
  JOIN node p ON p.id = c.src_node_id
 WHERE p.title ILIKE '%[bot]%' OR p.raw->>'type' = 'Bot' OR pr.raw->'user'->>'type' = 'Bot';
