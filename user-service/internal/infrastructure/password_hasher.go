package infrastructure

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/jur4ikoff/user-service/internal/service"
	"golang.org/x/crypto/argon2"
	"golang.org/x/crypto/bcrypt"
)

const (
	argonMemoryKiB   uint32 = 19 * 1024
	argonIterations  uint32 = 2
	argonParallelism uint8  = 1
	saltLength              = 16
	keyLength               = 32
)

var errInvalidPasswordHash = errors.New("invalid password hash")

// PasswordHasher uses Argon2id for new hashes. The bounded semaphore prevents
// password endpoints from turning unbounded requests into unbounded memory use.
type PasswordHasher struct {
	work    chan struct{}
	waiting chan struct{}
	wait    time.Duration
	params  argonParams
	fast    bool
}

// NewPasswordHasher creates a hasher for callers that do not configure a queue.
func NewPasswordHasher(workers int) *PasswordHasher {
	return NewPasswordHasherWithQueue(min(max(workers, 1), 8), 32, 3*time.Second, false)
}

func NewPasswordHasherWithQueue(workers, queueSize int, wait time.Duration, localFast bool) *PasswordHasher {
	params := argonParams{memory: argonMemoryKiB, iterations: argonIterations, parallelism: argonParallelism}
	if localFast {
		params.memory = 8 * 1024
		params.iterations = 1
	}
	return &PasswordHasher{
		work:    make(chan struct{}, workers),
		waiting: make(chan struct{}, queueSize),
		wait:    wait,
		params:  params,
		fast:    localFast,
	}
}

func (h *PasswordHasher) Hash(ctx context.Context, password string) (string, error) {
	if err := h.acquire(ctx); err != nil {
		return "", err
	}
	defer h.release()
	salt := make([]byte, saltLength)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	key := argon2.IDKey([]byte(password), salt, h.params.memory, h.params.iterations, h.params.parallelism, keyLength)
	return h.params.encode(salt, key), nil
}

func (h *PasswordHasher) Compare(ctx context.Context, encoded, password string) error {
	if strings.HasPrefix(encoded, "$2") {
		if len([]byte(password)) > 72 {
			return errInvalidPasswordHash
		}
		if err := h.acquire(ctx); err != nil {
			return err
		}
		defer h.release()
		return bcrypt.CompareHashAndPassword([]byte(encoded), []byte(password))
	}
	params, salt, expected, err := parseArgon2id(encoded)
	if err != nil {
		return errInvalidPasswordHash
	}
	if err := h.acquire(ctx); err != nil {
		return err
	}
	defer h.release()
	actual := argon2.IDKey([]byte(password), salt, params.memory, params.iterations, params.parallelism, uint32(len(expected)))
	if subtle.ConstantTimeCompare(actual, expected) != 1 {
		return errInvalidPasswordHash
	}
	return nil
}

func (h *PasswordHasher) NeedsRehash(encoded string) bool {
	if h.fast {
		return false
	}
	params, _, _, err := parseArgon2id(encoded)
	return err != nil || params != h.params
}

// DummyHash encodes public placeholder bytes with the current Argon2id costs.
// Checking it costs the same as checking a new account's hash.
func (h *PasswordHasher) DummyHash() string {
	return h.params.encode(make([]byte, saltLength), make([]byte, keyLength))
}

func (h *PasswordHasher) acquire(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	select {
	case h.work <- struct{}{}:
		return nil
	default:
	}
	select {
	case h.waiting <- struct{}{}:
		defer func() { <-h.waiting }()
	default:
		return service.ErrPasswordWorkBusy
	}
	timer := time.NewTimer(h.wait)
	defer timer.Stop()
	select {
	case h.work <- struct{}{}:
		if err := ctx.Err(); err != nil {
			h.release()
			return err
		}
		return nil
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return service.ErrPasswordWorkBusy
	}
}
func (h *PasswordHasher) release() { <-h.work }

type argonParams struct {
	memory, iterations uint32
	parallelism        uint8
}

func (p argonParams) encode(salt, key []byte) string {
	return fmt.Sprintf("$argon2id$v=19$m=%d,t=%d,p=%d$%s$%s", p.memory, p.iterations, p.parallelism,
		base64.RawStdEncoding.EncodeToString(salt), base64.RawStdEncoding.EncodeToString(key))
}

func parseArgon2id(encoded string) (argonParams, []byte, []byte, error) {
	parts := strings.Split(encoded, "$")
	if len(parts) != 6 || parts[0] != "" || parts[1] != "argon2id" || parts[2] != "v=19" {
		return argonParams{}, nil, nil, errInvalidPasswordHash
	}
	var memory, iterations uint32
	var parallelism uint8
	if _, err := fmt.Sscanf(parts[3], "m=%d,t=%d,p=%d", &memory, &iterations, &parallelism); err != nil || !safeArgonParams(memory, iterations, parallelism) {
		return argonParams{}, nil, nil, errInvalidPasswordHash
	}
	salt, err := decodeArgonValue(parts[4])
	if err != nil {
		return argonParams{}, nil, nil, errInvalidPasswordHash
	}
	key, err := decodeArgonValue(parts[5])
	if err != nil {
		return argonParams{}, nil, nil, errInvalidPasswordHash
	}
	return argonParams{memory: memory, iterations: iterations, parallelism: parallelism}, salt, key, nil
}

func safeArgonParams(memory, iterations uint32, parallelism uint8) bool {
	return memory >= 8*1024 && memory <= 64*1024 && iterations >= 1 && iterations <= 10 &&
		parallelism >= 1 && parallelism <= 4
}

func decodeArgonValue(encoded string) ([]byte, error) {
	value, err := base64.RawStdEncoding.DecodeString(encoded)
	if err != nil || len(value) < 16 || len(value) > 64 {
		return nil, errInvalidPasswordHash
	}
	return value, nil
}
