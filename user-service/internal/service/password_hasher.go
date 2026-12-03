package service

import "context"

// PasswordHasher keeps password-algorithm details out of use cases.
type PasswordHasher interface {
	Hash(ctx context.Context, password string) (string, error)
	Compare(ctx context.Context, hash, password string) error
}
