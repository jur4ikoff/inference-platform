CREATE INDEX IF NOT EXISTS deployments_project_model_latest_idx
    ON deployments (project, model_id, created_at DESC NULLS LAST, id DESC);
