package repository

import (
	"context"
	"crypto/subtle"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jur4ikoff/user-service/internal/service"
)

const loginAccountColumns = `u.id::text, u.platform_role, u.auth_version,
    u.login, u.email, u.password_hash, COALESCE(u.mfa_email, ''), u.login_locked_until`

func scanLoginAccount(row pgx.Row) (service.LoginAccount, error) {
	var account service.LoginAccount
	var lockedUntil pgtype.Timestamptz
	err := row.Scan(&account.UserID, &account.PlatformRole, &account.AuthVersion,
		&account.Login, &account.Email, &account.PasswordHash, &account.MFAEmail, &lockedUntil)
	account.LockedUntil = lockedUntil.Time
	return account, err
}

func (r *UserRepository) FindLoginAccount(ctx context.Context, login string) (service.LoginAccount, error) {
	account, err := scanLoginAccount(r.pool.QueryRow(ctx, `SELECT `+loginAccountColumns+`
        FROM users u WHERE lower(u.login) = $1`, login))
	return account, userError(err)
}

func (r *UserRepository) RecordLoginFailure(ctx context.Context, account service.LoginAccount, now, lockedUntil time.Time, limit int) error {
	_, err := r.pool.Exec(ctx, `WITH failed AS (
        UPDATE users SET
            failed_login_attempts = CASE WHEN login_locked_until IS NULL THEN failed_login_attempts + 1 ELSE 1 END,
            login_locked_until = CASE WHEN login_locked_until IS NULL AND failed_login_attempts + 1 >= $5 THEN $4::timestamptz END
        WHERE id = $1 AND auth_version = $2 AND (login_locked_until IS NULL OR login_locked_until <= $3)
        RETURNING id, login_locked_until
    )
    DELETE FROM login_challenges c USING failed
    WHERE c.user_id = failed.id AND c.purpose = 'login' AND failed.login_locked_until IS NOT NULL`,
		string(account.UserID), account.AuthVersion, now, lockedUntil, limit)
	return err
}

func (r *UserRepository) CompletePasswordLogin(ctx context.Context, account service.LoginAccount, freshHash string, now time.Time) (service.LoginAccount, error) {
	updated, err := scanLoginAccount(r.pool.QueryRow(ctx, `UPDATE users u SET
        failed_login_attempts = 0, login_locked_until = NULL,
        password_hash = COALESCE(NULLIF($3, ''), u.password_hash),
        auth_version = u.auth_version + CASE WHEN $3 <> '' THEN 1 ELSE 0 END,
        updated_at = CASE WHEN $3 <> '' THEN $4 ELSE u.updated_at END
    WHERE u.id = $1 AND u.auth_version = $2 AND (u.login_locked_until IS NULL OR u.login_locked_until <= $4)
    RETURNING `+loginAccountColumns, string(account.UserID), account.AuthVersion, freshHash, now))
	if errors.Is(err, pgx.ErrNoRows) {
		return service.LoginAccount{}, service.ErrInvalidCredentials
	}
	return updated, err
}

func (r *UserRepository) SaveEmailChallenge(ctx context.Context, challenge service.EmailChallenge, now, resendBefore time.Time) error {
	var eligible bool
	var saved bool
	err := r.pool.QueryRow(ctx, `WITH account AS MATERIALIZED (
        SELECT id FROM users WHERE id = $1 AND auth_version = $5 AND (
            ($2 = 'enroll' AND mfa_email IS NULL) OR
            ($2 = 'login' AND mfa_email IS NOT NULL AND (login_locked_until IS NULL OR login_locked_until <= $6))
        ) FOR UPDATE
    ), saved AS (
        INSERT INTO login_challenges (user_id, purpose, id_digest, code_digest, auth_version, created_at)
        SELECT id, $2, $3, $4, $5, $6 FROM account
        ON CONFLICT (user_id, purpose) DO UPDATE SET
            id_digest = EXCLUDED.id_digest, code_digest = EXCLUDED.code_digest,
            auth_version = EXCLUDED.auth_version, created_at = EXCLUDED.created_at, attempts = 0
        WHERE login_challenges.created_at <= $7 OR login_challenges.auth_version <> EXCLUDED.auth_version
        RETURNING 1
    ) SELECT EXISTS (SELECT FROM account), EXISTS (SELECT FROM saved)`, string(challenge.UserID), challenge.Purpose,
		challenge.IDDigest[:], challenge.CodeDigest[:], challenge.AuthVersion, now, resendBefore).Scan(&eligible, &saved)
	if err != nil {
		return err
	}
	if !eligible {
		return service.ErrInvalidCredentials
	}
	if !saved {
		return service.ErrCodeRateLimit
	}
	return nil
}

func (r *UserRepository) DeleteEmailChallenge(ctx context.Context, challenge service.EmailChallenge) error {
	_, err := r.pool.Exec(ctx, `DELETE FROM login_challenges WHERE id_digest = $1`, challenge.IDDigest[:])
	return err
}

func (r *UserRepository) UseEmailChallenge(ctx context.Context, challenge service.EmailChallenge, now, createdAfter time.Time, limit int) (service.LoginAccount, error) {
	tx, err := r.pool.Begin(ctx)
	if err != nil {
		return service.LoginAccount{}, err
	}
	defer func() { _ = tx.Rollback(ctx) }()

	account, err := lockChallengeAccount(ctx, tx, challenge, now)
	if err != nil {
		return service.LoginAccount{}, err
	}

	var digest []byte
	err = tx.QueryRow(ctx, `SELECT code_digest FROM login_challenges
        WHERE id_digest = $1 AND auth_version = $2 AND created_at > $3 AND attempts < $4 FOR UPDATE`,
		challenge.IDDigest[:], account.AuthVersion, createdAfter, limit).Scan(&digest)
	if errors.Is(err, pgx.ErrNoRows) {
		return service.LoginAccount{}, service.ErrInvalidCode
	}
	if err != nil {
		return service.LoginAccount{}, err
	}
	if subtle.ConstantTimeCompare(digest, challenge.CodeDigest[:]) != 1 {
		return service.LoginAccount{}, rejectChallengeCode(ctx, tx, challenge)
	}
	if _, err := tx.Exec(ctx, `DELETE FROM login_challenges WHERE id_digest = $1`, challenge.IDDigest[:]); err != nil {
		return service.LoginAccount{}, err
	}
	if challenge.Purpose == "enroll" {
		if _, err := tx.Exec(ctx, `UPDATE users SET mfa_email = email, auth_version = auth_version + 1, updated_at = $2 WHERE id = $1`,
			string(account.UserID), now); err != nil {
			return service.LoginAccount{}, err
		}
	}
	if err := tx.Commit(ctx); err != nil {
		return service.LoginAccount{}, err
	}
	return account, nil
}

func lockChallengeAccount(ctx context.Context, tx pgx.Tx, challenge service.EmailChallenge, now time.Time) (service.LoginAccount, error) {
	// Serialize verification, password changes and challenge replacement on the user row.
	account, err := scanLoginAccount(tx.QueryRow(ctx, `SELECT `+loginAccountColumns+`
        FROM users u JOIN login_challenges c ON c.user_id = u.id
        WHERE c.id_digest = $1 AND c.purpose = $2 FOR UPDATE OF u`, challenge.IDDigest[:], challenge.Purpose))
	if errors.Is(err, pgx.ErrNoRows) {
		return service.LoginAccount{}, service.ErrInvalidCode
	}
	if err != nil {
		return service.LoginAccount{}, err
	}
	if challenge.Purpose == "enroll" && (account.UserID != challenge.UserID || account.AuthVersion != challenge.AuthVersion || account.MFAEmail != "") ||
		challenge.Purpose == "login" && (account.MFAEmail == "" || account.LockedUntil.After(now)) {
		return service.LoginAccount{}, service.ErrInvalidCode
	}
	return account, nil
}

func rejectChallengeCode(ctx context.Context, tx pgx.Tx, challenge service.EmailChallenge) error {
	if _, err := tx.Exec(ctx, `UPDATE login_challenges SET attempts = attempts + 1 WHERE id_digest = $1`, challenge.IDDigest[:]); err != nil {
		return err
	}
	if err := tx.Commit(ctx); err != nil {
		return err
	}
	return service.ErrInvalidCode
}
