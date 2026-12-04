ALTER TABLE users
    ADD COLUMN failed_login_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN login_locked_until TIMESTAMPTZ,
    ADD COLUMN mfa_email TEXT;

CREATE TABLE login_challenges (
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK (purpose IN ('enroll', 'login')),
    id_digest BYTEA NOT NULL UNIQUE,
    code_digest BYTEA NOT NULL,
    auth_version BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, purpose)
);
