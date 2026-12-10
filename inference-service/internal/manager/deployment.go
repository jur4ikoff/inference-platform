package manager

//go:generate go run go.uber.org/mock/mockgen@v0.6.0 -source=deployment.go -destination=deployment_mock_test.go -package=manager -mock_names=DeploymentRepository=MockManagerRepository,Runtime=MockManagerRuntime,RouteRegistry=MockRouteRegistry

import (
	"context"
	"errors"
	"fmt"
	"io"
	"strings"
	"time"

	"github.com/containerd/errdefs"
	"github.com/google/uuid"
	"github.com/jur4ikoff/inference-service/internal/config"
	"github.com/jur4ikoff/inference-service/internal/domain"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/events"
	"github.com/moby/moby/client"
	"github.com/rs/zerolog/log"
)

type DeploymentRepository interface {
	ListDeploymentStates(context.Context) ([]domain.DeploymentState, error)
	GetDeploymentState(context.Context, string) (domain.DeploymentState, error)
	UpdateDeploymentStatus(context.Context, domain.DeploymentState, domain.Status) (bool, error)
}

type Runtime interface {
	GetContainer(context.Context, string) (client.ContainerInspectResult, error)
	WatchContainerEvents(context.Context, string) client.EventsResult
	ContainerEndpoint(client.ContainerInspectResult) (string, error)
}

type RouteRegistry interface {
	Upsert(domain.DeploymentState, string) error
	Remove(uuid.UUID)
	Prune([]domain.DeploymentState)
}

type DeploymentManager struct {
	repo    DeploymentRepository
	runtime Runtime
	config  config.DeploymentManagerConfig
	routes  RouteRegistry
}

func NewDeploymentManager(repo DeploymentRepository, runtime Runtime, routes RouteRegistry, cfg config.DeploymentManagerConfig) (*DeploymentManager, error) {
	if repo == nil || runtime == nil {
		return nil, errors.New("deployment manager requires a repository and runtime")
	}
	if cfg.SyncInterval <= 0 || cfg.OperationTimeout <= 0 || cfg.ReconnectInterval <= 0 {
		return nil, errors.New("deployment manager intervals and operation timeout must be positive")
	}
	return &DeploymentManager{repo: repo, runtime: runtime, routes: routes, config: cfg}, nil
}

func (m *DeploymentManager) Init(ctx context.Context) error {
	count, err := m.reconcile(ctx)
	if err != nil {
		return err
	}
	log.Ctx(ctx).Info().Int("deployments", count).Msg("initial deployment reconciliation completed")
	return nil
}

func (m *DeploymentManager) Run(ctx context.Context) error {
	since := time.Now().UTC()
	for ctx.Err() == nil {
		err := m.watch(ctx, &since)
		if ctx.Err() != nil {
			return nil
		}
		log.Ctx(ctx).Warn().Err(err).Msg("Docker event stream interrupted; reconnecting")
		timer := time.NewTimer(m.config.ReconnectInterval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return nil
		case <-timer.C:
		}
	}
	return nil
}

func (m *DeploymentManager) watch(ctx context.Context, since *time.Time) error {
	streamCtx, cancelStream := context.WithCancel(ctx)
	defer cancelStream()
	stream, err := m.connectEvents(streamCtx, *since)
	if err != nil {
		return err
	}
	m.reconcileAndLog(ctx)
	ticker := time.NewTicker(m.config.SyncInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case err := <-stream.Err:
			// A closed error channel also yields a nil error.
			if err == nil {
				return io.EOF
			}
			return err
		case event, ok := <-stream.Messages:
			if !ok {
				return io.EOF
			}
			if err := m.processEvent(ctx, event, since); err != nil {
				return err
			}
		case <-ticker.C:
			m.reconcileAndLog(ctx)
		}
	}
}

func (m *DeploymentManager) processEvent(ctx context.Context, event events.Message, since *time.Time) error {
	if err := m.HandleEvent(ctx, event); err != nil {
		return fmt.Errorf("handle Docker event: %w", err)
	}
	if timestamp := eventTime(event); timestamp.After(*since) {
		*since = timestamp
	}
	return nil
}

func (m *DeploymentManager) reconcileAndLog(ctx context.Context) {
	if err := m.Reconcile(ctx); err != nil && ctx.Err() == nil {
		log.Ctx(ctx).Error().Err(err).Msg("failed to reconcile deployment statuses")
	}
}

func (m *DeploymentManager) Reconcile(ctx context.Context) error {
	_, err := m.reconcile(ctx)
	return err
}

func (m *DeploymentManager) reconcile(ctx context.Context) (int, error) {
	listCtx, cancel := context.WithTimeout(ctx, m.config.OperationTimeout)
	states, err := m.repo.ListDeploymentStates(listCtx)
	cancel()
	if err != nil {
		return 0, fmt.Errorf("list deployments: %w", err)
	}
	if m.routes != nil {
		m.routes.Prune(states)
	}
	var failures []error
	for _, state := range states {
		if ctx.Err() != nil {
			return 0, ctx.Err()
		}
		checkCtx, cancel := context.WithTimeout(ctx, m.config.OperationTimeout)
		err := m.reconcileContainer(checkCtx, state, nil)
		cancel()
		if err != nil {
			failures = append(failures, fmt.Errorf("deployment %s: %w", state.ID, err))
		}
	}
	return len(states), errors.Join(failures...)
}

func (m *DeploymentManager) HandleEvent(ctx context.Context, event events.Message) error {
	if event.Type != events.ContainerEventType || event.Actor.ID == "" {
		return nil
	}
	switch event.Action {
	case events.ActionStart, events.ActionRestart, events.ActionUnPause, events.ActionKill,
		events.ActionDie, events.ActionStop, events.ActionDestroy:
	default:
		return nil
	}
	checkCtx, cancel := context.WithTimeout(ctx, m.config.OperationTimeout)
	defer cancel()
	state, err := m.repo.GetDeploymentState(checkCtx, event.Actor.ID)
	if errors.Is(err, domain.ErrDeploymentNotFound) {
		return nil
	}
	if err != nil {
		return err
	}
	return m.reconcileContainer(checkCtx, state, &event)
}

func (m *DeploymentManager) reconcileContainer(ctx context.Context, previous domain.DeploymentState, event *events.Message) error {
	info, err := m.runtime.GetContainer(ctx, previous.ContainerID)
	next, skip, statusErr := reconciledStatus(previous.Status, info, event, err)
	if statusErr != nil || skip {
		return statusErr
	}
	active := err == nil && routesToContainer(info.Container.State, next)
	if !active && m.routes != nil {
		m.routes.Remove(previous.ID)
	}
	if next != previous.Status {
		updated, err := m.storeDeploymentStatus(ctx, previous, next)
		if err != nil || !updated {
			return err
		}
	}
	if active {
		previous.Status = next
		return m.installContainerRoute(previous, info)
	}
	return nil
}

func reconciledStatus(previous domain.Status, info client.ContainerInspectResult, event *events.Message, err error) (domain.Status, bool, error) {
	switch {
	case errdefs.IsNotFound(err):
		return domain.StatusStopped, false, nil
	case err != nil:
		return previous, false, fmt.Errorf("inspect container: %w", err)
	case info.Container.State == nil:
		return previous, false, errors.New("Docker returned no container state")
	}
	state := info.Container.State
	switch {
	case state.Restarting || state.Status == container.StateRemoving:
		return domain.StatusStopping, false, nil
	case state.Running:
		next, skip := runningContainerStatus(previous, info, event)
		return next, skip, nil
	case state.Status == container.StateExited || state.Status == container.StateDead || state.Dead:
		return domain.StatusStopped, false, nil
	default:
		return previous, false, nil
	}
}

func runningContainerStatus(previous domain.Status, info client.ContainerInspectResult, event *events.Message) (domain.Status, bool) {
	if event != nil {
		switch event.Action {
		case events.ActionKill:
			if !isStopSignal(event.Actor.Attributes["signal"], info.Container.Config) || staleContainerEvent(*event, info.Container.State.StartedAt) {
				return previous, true
			}
			return domain.StatusStopping, false
		case events.ActionStart, events.ActionRestart:
			return domain.StatusStarted, false
		}
	}
	if previous != domain.StatusStopping && previous != domain.StatusRunning {
		return domain.StatusStarted, false
	}
	return previous, false
}

func staleContainerEvent(event events.Message, started string) bool {
	// Replayed events from an earlier run must not stop a restarted container.
	startedAt, err := time.Parse(time.RFC3339Nano, started)
	timestamp := eventTime(event)
	return err == nil && !timestamp.IsZero() && timestamp.Before(startedAt)
}

func routesToContainer(state *container.State, status domain.Status) bool {
	return state != nil && state.Running && !state.Paused && !state.Restarting &&
		(status == domain.StatusStarted || status == domain.StatusRunning)
}

func isStopSignal(signal string, cfg *container.Config) bool {
	normalize := func(value string) string {
		value = strings.TrimPrefix(strings.ToUpper(strings.TrimSpace(value)), "SIG")
		// Docker reports numeric Linux signals, while image settings often use names.
		if number, ok := map[string]string{
			"HUP": "1", "INT": "2", "QUIT": "3", "ILL": "4", "TRAP": "5",
			"ABRT": "6", "IOT": "6", "BUS": "7", "FPE": "8", "KILL": "9",
			"USR1": "10", "SEGV": "11", "USR2": "12", "PIPE": "13", "ALRM": "14",
			"TERM": "15", "STKFLT": "16", "CHLD": "17", "CONT": "18", "STOP": "19",
			"TSTP": "20", "TTIN": "21", "TTOU": "22", "URG": "23", "XCPU": "24",
			"XFSZ": "25", "VTALRM": "26", "PROF": "27", "WINCH": "28", "IO": "29",
			"POLL": "29", "PWR": "30", "SYS": "31",
		}[value]; ok {
			return number
		}
		return value
	}
	signal = normalize(signal)
	switch signal {
	case "15", "2", "9":
		return true
	}
	return signal != "" && cfg != nil && cfg.StopSignal != "" && signal == normalize(cfg.StopSignal)
}

func eventTime(event events.Message) time.Time {
	if event.TimeNano != 0 {
		return time.Unix(0, event.TimeNano)
	}
	if event.Time != 0 {
		return time.Unix(event.Time, 0)
	}
	return time.Time{}
}

func (m *DeploymentManager) connectEvents(streamCtx context.Context, since time.Time) (client.EventsResult, error) {
	connected := make(chan client.EventsResult, 1)
	cursor := since.Format(time.RFC3339Nano)
	go func() {
		connected <- m.runtime.WatchContainerEvents(streamCtx, cursor)
	}()
	timer := time.NewTimer(m.config.OperationTimeout)
	defer timer.Stop()
	var stream client.EventsResult
	select {
	case <-streamCtx.Done():
		return client.EventsResult{}, streamCtx.Err()
	case <-timer.C:
		return client.EventsResult{}, errors.New("timed out connecting to Docker events")
	case stream = <-connected:
	}
	timer.Stop()
	if stream.Messages == nil && stream.Err == nil {
		return client.EventsResult{}, errors.New("Docker returned an empty event stream")
	}
	return stream, nil
}

func (m *DeploymentManager) storeDeploymentStatus(ctx context.Context, previous domain.DeploymentState, next domain.Status) (bool, error) {
	updated, err := m.repo.UpdateDeploymentStatus(ctx, previous, next)
	if err != nil || !updated {
		return updated, err
	}
	log.Ctx(ctx).Info().Str("deployment_id", previous.ID.String()).
		Str("container_id", previous.ContainerID).Str("from", string(previous.Status)).
		Str("to", string(next)).Msg("deployment status changed")
	return true, nil
}

func (m *DeploymentManager) installContainerRoute(state domain.DeploymentState, info client.ContainerInspectResult) error {
	if m.routes == nil {
		return nil
	}
	endpoint, err := m.runtime.ContainerEndpoint(info)
	if err != nil {
		return fmt.Errorf("resolve container endpoint: %w", err)
	}
	return m.routes.Upsert(state, endpoint)
}
