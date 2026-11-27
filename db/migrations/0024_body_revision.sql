-- 0024: keep a body the repository edited after it was ingested (issue #180).
--
-- Re-reading an issue or pull request overwrites `issue.body` / `pull_request.body`. #121 ended or
-- retracted the edges an edit took away, but the text they were extracted from was gone, and an
-- answer quoting the current text gave no sign that it wasn't what was there when the evidence
-- was read. One row per observed change: the text that was replaced, both hashes, when GitHub
-- says it changed (`source_updated_at`) and when TraceMind noticed (`noticed_at`). Nothing is ever
-- overwritten or deleted here except by the repository node's own cascade.
--
-- No backfill: a body replaced before this migration is not recoverable, and none is invented.

BEGIN;

CREATE TABLE body_revision (
    id                bigserial PRIMARY KEY,
    node_id           bigint      NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    old_body          text,
    old_sha256        text        NOT NULL CHECK (old_sha256 ~ '^[0-9a-f]{64}$'),
    new_sha256        text        NOT NULL CHECK (new_sha256 ~ '^[0-9a-f]{64}$'),
    source_updated_at timestamptz,
    noticed_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (old_sha256 <> new_sha256)
);

CREATE INDEX body_revision_node_idx ON body_revision (node_id, noticed_at);

COMMENT ON TABLE body_revision IS
    'Bodies the repository edited after ingestion (#180): the replaced text and both sha256 hashes. Append-only.';

COMMIT;
