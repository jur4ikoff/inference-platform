-- name: ActiveDeploymentExists :one
SELECT EXISTS (
    SELECT 1 FROM deployments
    WHERE project = $1 AND model_id = $2
      AND status = ANY(sqlc.arg(statuses)::text[])
);

-- name: CreateDeployment :one
INSERT INTO deployments (
    id, container_id, model_id, project, username, name, deployment_name, status, spec
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
RETURNING id, container_id, model_id, project, username, name, deployment_name, status, spec, created_at, updated_at;

-- name: GetDeploymentByID :one
SELECT id, container_id, model_id, project, username, name, deployment_name, status, spec, created_at, updated_at
FROM deployments WHERE id = $1;

-- name: GetDeploymentByName :one
SELECT id, container_id, model_id, project, username, name, deployment_name, status, spec, created_at, updated_at
FROM deployments WHERE name = $1;

-- name: ListDeploymentStates :many
SELECT id, container_id, status, project, deployment_name, name FROM deployments ORDER BY id;

-- name: ListDeployments :many
SELECT id, container_id, model_id, project, username, name, deployment_name, status, spec, created_at, updated_at
FROM deployments
WHERE status = ANY(sqlc.arg(statuses)::text[])
ORDER BY id
LIMIT sqlc.arg(page_limit)::integer OFFSET sqlc.arg(page_offset)::integer;

-- name: ListAllDeployments :many
SELECT id, container_id, model_id, project, username, name, deployment_name, status, spec, created_at, updated_at
FROM deployments
ORDER BY created_at DESC NULLS LAST, id DESC
LIMIT sqlc.arg(page_limit)::integer OFFSET sqlc.arg(page_offset)::integer;

-- name: GetLatestDeploymentStatuses :many
SELECT m.model_id::uuid AS model_id, COALESCE(latest.status, 'STOPPED')::text AS status
FROM unnest(sqlc.arg(model_ids)::uuid[]) AS m(model_id)
LEFT JOIN LATERAL (
    SELECT d.status
    FROM deployments d
    WHERE d.project = sqlc.arg(project) AND d.model_id = m.model_id
    ORDER BY d.created_at DESC NULLS LAST, d.id DESC
    LIMIT 1
) AS latest ON true;

-- name: GetDeploymentState :one
SELECT id, container_id, status, project, deployment_name, name FROM deployments WHERE container_id = $1;

-- name: UpdateDeploymentStatus :execrows
UPDATE deployments
SET status = sqlc.arg(new_status), updated_at = clock_timestamp()
WHERE id = sqlc.arg(id)
  AND container_id = sqlc.arg(container_id)
  AND status = sqlc.arg(expected_status)
  AND status <> sqlc.arg(new_status);
