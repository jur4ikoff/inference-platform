package main

import (
	"context"
	"testing"
	"time"

	"github.com/jur4ikoff/inference-service/internal/config"
	"github.com/jur4ikoff/inference-service/internal/domain"
	"github.com/jur4ikoff/inference-service/internal/manager"
	"github.com/moby/moby/api/types/events"
	"github.com/moby/moby/client"
	"github.com/rs/zerolog"
)

type emptyDeploymentRepository struct {
	manager.DeploymentRepository
}

func (emptyDeploymentRepository) ListDeploymentStates(context.Context) ([]domain.DeploymentState, error) {
	return nil, nil
}

type watchedRuntime struct {
	manager.Runtime
	connected chan context.Context
}

func (r watchedRuntime) WatchContainerEvents(ctx context.Context, _ string) client.EventsResult {
	r.connected <- ctx
	return client.EventsResult{Messages: make(chan events.Message)}
}

func TestDeploymentManagerRunsUntilStopped(t *testing.T) {
	runtime := watchedRuntime{connected: make(chan context.Context, 1)}
	cfg := config.DeploymentManagerConfig{
		SyncInterval: time.Hour, OperationTimeout: time.Second, ReconnectInterval: time.Second,
	}
	deploymentManager, err := manager.NewDeploymentManager(emptyDeploymentRepository{}, runtime, nil, cfg)
	if err != nil {
		t.Fatal(err)
	}
	stop := startDeploymentManager(t.Context(), deploymentManager, zerolog.Nop())
	defer stop()

	select {
	case ctx := <-runtime.connected:
		if err := ctx.Err(); err != nil {
			t.Fatalf("Docker event stream was cancelled before shutdown: %v", err)
		}
		stop()
		if ctx.Err() != context.Canceled {
			t.Fatalf("Docker event stream is still active after shutdown: %v", ctx.Err())
		}
	case <-time.After(2 * time.Second):
		t.Fatal("deployment manager did not start watching Docker events")
	}
}
