CREATE INDEX IF NOT EXISTS models_project_created_at_id_idx
    ON models (project, created_at DESC, id DESC);
