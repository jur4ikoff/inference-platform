package infrastructure

import (
	"context"
	"errors"
	"testing"
	"testing/synctest"
	"time"

	"github.com/jur4ikoff/user-service/internal/service"
)

func TestPasswordHasherWaitsForAvailableWorker(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx := t.Context()
		hasher := NewPasswordHasher(1)
		hash, err := hasher.Hash(ctx, "test-password")
		if err != nil {
			t.Fatal(err)
		}
		if err := hasher.acquire(ctx); err != nil {
			t.Fatal(err)
		}
		result := make(chan error, 1)
		go func() { result <- hasher.Compare(ctx, hash, "test-password") }()
		synctest.Wait()
		if len(hasher.waiting) != 1 {
			t.Fatal("password comparison did not wait for a worker")
		}
		hasher.release()
		if err := <-result; err != nil {
			t.Fatalf("valid password rejected: %v", err)
		}
	})
}

func TestPasswordHasherBoundsWaiting(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		hasher := NewPasswordHasherWithQueue(1, 1, time.Second, false)
		ctx := t.Context()
		if err := hasher.acquire(ctx); err != nil {
			t.Fatal(err)
		}
		defer hasher.release()
		if err := hasher.acquire(ctx); !errors.Is(err, service.ErrPasswordWorkBusy) {
			t.Fatalf("queue timeout: got %v, want capacity error", err)
		}
		if len(hasher.waiting) != 0 {
			t.Fatal("timed-out request did not release its queue slot")
		}
		cancelled, cancel := context.WithCancel(ctx)
		defer cancel()
		result := make(chan error, 1)
		go func() { result <- hasher.acquire(cancelled) }()
		synctest.Wait()
		cancel()
		if err := <-result; !errors.Is(err, context.Canceled) {
			t.Fatalf("cancelled wait: got %v", err)
		}
	})
}

func TestPasswordHasherQueuesThousandRequests(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const queued = 1000
		hasher := NewPasswordHasherWithQueue(1, queued, 8*time.Second, false)
		ctx := t.Context()
		if err := hasher.acquire(ctx); err != nil {
			t.Fatal(err)
		}
		results := make(chan error, queued)
		for range queued {
			go func() {
				err := hasher.acquire(ctx)
				if err == nil {
					hasher.release()
				}
				results <- err
			}()
		}
		synctest.Wait()
		pending := len(hasher.waiting)
		overflow := hasher.acquire(ctx)
		hasher.release()
		if pending != queued || !errors.Is(overflow, service.ErrPasswordWorkBusy) {
			t.Errorf("queue holds %d/%d requests, overflow returned %v", pending, queued, overflow)
		}
		for range queued {
			if err := <-results; err != nil {
				t.Fatalf("queued request failed: %v", err)
			}
		}
	})
}

func TestLocalFastPasswordHasherPreservesExistingHashes(t *testing.T) {
	const password = "test-password"
	standard := NewPasswordHasher(1)
	fast := NewPasswordHasherWithQueue(1, 32, time.Second, true)
	standardHash, err := standard.Hash(t.Context(), password)
	if err != nil {
		t.Fatal(err)
	}
	if err := fast.Compare(t.Context(), standardHash, password); err != nil || fast.NeedsRehash(standardHash) {
		t.Fatalf("local fast mode rejected or marked a standard hash for rehashing: %v", err)
	}
	fastHash, err := fast.Hash(t.Context(), password)
	if err != nil {
		t.Fatal(err)
	}
	params, _, _, err := parseArgon2id(fastHash)
	if err != nil || params != (argonParams{memory: 8 * 1024, iterations: 1, parallelism: 1}) {
		t.Fatalf("unexpected fast hash parameters: %+v, %v", params, err)
	}
	if err := standard.Compare(t.Context(), fastHash, password); err != nil || !standard.NeedsRehash(fastHash) {
		t.Fatalf("standard mode did not verify and mark a fast hash for upgrade: %v", err)
	}
}
