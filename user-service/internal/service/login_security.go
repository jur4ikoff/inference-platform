package service

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"math/big"
	"time"

	"github.com/jur4ikoff/user-service/internal/domain"
)

const (
	loginAttemptLimit = 5
	codeAttemptLimit  = 5
	codeTTL           = 5 * time.Minute
	codeSendInterval  = 30 * time.Second
	purposeEnroll     = "enroll"
	purposeLogin      = "login"
)

var (
	ErrInvalidCode   = errors.New("invalid or expired verification code")
	ErrCodeRateLimit = errors.New("verification code recently sent")
	ErrMailDelivery  = errors.New("verification email unavailable")
	ErrMFAEnabled    = errors.New("email two-factor authentication is already enabled")
)

type LoginAccount struct {
	domain.AuthState
	Login, Email, PasswordHash, MFAEmail string
	LockedUntil                          time.Time
}

type EmailChallenge struct {
	UserID               domain.UserID
	Purpose              string
	AuthVersion          int64
	IDDigest, CodeDigest [sha256.Size]byte
}

type LoginSecurityRepository interface {
	FindLoginAccount(context.Context, string) (LoginAccount, error)
	RecordLoginFailure(context.Context, LoginAccount, time.Time, time.Time, int) error
	CompletePasswordLogin(context.Context, LoginAccount, string, time.Time) (LoginAccount, error)
	SaveEmailChallenge(context.Context, EmailChallenge, time.Time, time.Time) error
	DeleteEmailChallenge(context.Context, EmailChallenge) error
	UseEmailChallenge(context.Context, EmailChallenge, time.Time, time.Time, int) (LoginAccount, error)
}

type VerificationMailer interface {
	SendVerificationCode(ctx context.Context, address, code string) error
}

type LoginSecurity struct {
	store    LoginSecurityRepository
	mailer   VerificationMailer
	lockTime time.Duration
}

func NewLoginSecurity(store LoginSecurityRepository, mailer VerificationMailer, lockTime time.Duration) *LoginSecurity {
	return &LoginSecurity{store: store, mailer: mailer, lockTime: lockTime}
}

func (s *UserService) loginWithSecurity(ctx context.Context, login, password string) (AccessToken, error) {
	account, lookupErr := s.security.store.FindLoginAccount(ctx, login)
	if err := s.checkPassword(ctx, account.PasswordHash, password, lookupErr); err != nil {
		if err == ErrInvalidCredentials && lookupErr == nil {
			now := s.clock.Now().UTC()
			if err := s.security.store.RecordLoginFailure(ctx, account, now, now.Add(s.security.lockTime), loginAttemptLimit); err != nil {
				return AccessToken{}, err
			}
		}
		return AccessToken{}, err
	}
	if account.LockedUntil.After(s.clock.Now()) {
		return AccessToken{}, ErrInvalidCredentials
	}
	freshHash, err := s.upgradePassword(ctx, account.PasswordHash, password)
	if err != nil {
		return AccessToken{}, err
	}
	now := s.clock.Now().UTC()
	account, err = s.security.store.CompletePasswordLogin(ctx, account, freshHash, now)
	if err != nil {
		return AccessToken{}, err
	}
	if account.MFAEmail != "" {
		id, err := s.sendCode(ctx, account, purposeLogin, account.MFAEmail)
		return AccessToken{ChallengeID: id}, err
	}
	return s.issueAccessToken(account.AuthState, account.Login, now)
}

func (s *UserService) BeginEmailMFA(ctx context.Context) (string, error) {
	principal, ok := PrincipalFromContext(ctx)
	if !ok {
		return "", ErrInvalidToken
	}
	if s.security == nil {
		return "", ErrMailDelivery
	}
	account, err := s.security.store.FindLoginAccount(ctx, principal.Username)
	if err != nil {
		return "", err
	}
	if account.UserID != principal.UserID || account.AuthVersion != principal.AuthVersion {
		return "", ErrInvalidToken
	}
	if account.MFAEmail != "" {
		return "", ErrMFAEnabled
	}
	return s.sendCode(ctx, account, purposeEnroll, account.Email)
}

func (s *UserService) EnableEmailMFA(ctx context.Context, challengeID, code string) error {
	principal, ok := PrincipalFromContext(ctx)
	if !ok {
		return ErrInvalidToken
	}
	_, err := s.useCode(ctx, principal.UserID, principal.AuthVersion, purposeEnroll, challengeID, code)
	return err
}

func (s *UserService) VerifyLoginCode(ctx context.Context, challengeID, code string) (AccessToken, error) {
	account, err := s.useCode(ctx, "", 0, purposeLogin, challengeID, code)
	if err != nil {
		return AccessToken{}, err
	}
	return s.issueAccessToken(account.AuthState, account.Login, s.clock.Now().UTC())
}

func (s *UserService) sendCode(ctx context.Context, account LoginAccount, purpose, address string) (string, error) {
	if s.security.mailer == nil {
		return "", ErrMailDelivery
	}
	var randomID [32]byte
	if _, err := rand.Read(randomID[:]); err != nil {
		return "", err
	}
	id := base64.RawURLEncoding.EncodeToString(randomID[:])
	number, err := rand.Int(rand.Reader, big.NewInt(100_000_000))
	if err != nil {
		return "", err
	}
	code := fmt.Sprintf("%08d", number.Int64())
	challenge := emailChallenge(id, code)
	challenge.UserID, challenge.Purpose, challenge.AuthVersion = account.UserID, purpose, account.AuthVersion
	now := s.clock.Now().UTC()
	if err := s.security.store.SaveEmailChallenge(ctx, challenge, now, now.Add(-codeSendInterval)); err != nil {
		return "", err
	}
	if err := s.security.mailer.SendVerificationCode(ctx, address, code); err != nil {
		cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
		defer cancel()
		_ = s.security.store.DeleteEmailChallenge(cleanupCtx, challenge)
		return "", ErrMailDelivery
	}
	return id, nil
}

func (s *UserService) useCode(ctx context.Context, owner domain.UserID, authVersion int64, purpose, challengeID, code string) (LoginAccount, error) {
	if s.security == nil {
		return LoginAccount{}, ErrInvalidCode
	}
	challenge := emailChallenge(challengeID, code)
	challenge.UserID, challenge.Purpose, challenge.AuthVersion = owner, purpose, authVersion
	now := s.clock.Now().UTC()
	return s.security.store.UseEmailChallenge(ctx, challenge, now, now.Add(-codeTTL), codeAttemptLimit)
}

func emailChallenge(id, code string) EmailChallenge {
	return EmailChallenge{
		IDDigest:   sha256.Sum256([]byte(id)),
		CodeDigest: sha256.Sum256([]byte(id + ":" + code)),
	}
}
