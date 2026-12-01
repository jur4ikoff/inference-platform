WITH fixture AS (
    SELECT
        :'seed_project'::text AS project,
        sequence.n,
        md5('inference-seed:deployment:' || :'seed_project' || ':' || sequence.n)::uuid AS id,
        md5('inference-seed:model:' || :'seed_project' || ':' || sequence.n)::uuid AS model_id
    FROM generate_series(1, :'seed_count'::integer) AS sequence(n)
), inserted AS (
    INSERT INTO deployments
        (id, container_id, model_id, project, username, name, deployment_name, status, spec)
    SELECT
        id,
        'seed-' || id,
        model_id,
        project,
        'seed-user',
        project || '-deployment-' || n,
        'seed-model-' || n,
        :'seed_status',
        '{"provider_type":"HUGGING_FACE","provider_hugging_face":{"repo":"ggml-org/tiny-llamas"}}'::jsonb
    FROM fixture
    WHERE true
    ON CONFLICT (id) DO NOTHING
    RETURNING id
)
SELECT
    (SELECT count(*) FROM inserted) AS inserted,
    (SELECT count(*) FROM fixture) - (SELECT count(*) FROM inserted) AS already_present;
