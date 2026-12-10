package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/jur4ikoff/inference-service/internal/api"
	"github.com/jur4ikoff/inference-service/internal/config"
	"github.com/jur4ikoff/inference-service/internal/manager"
	deploymentmetrics "github.com/jur4ikoff/inference-service/internal/metrics"
	"github.com/jur4ikoff/inference-service/internal/repository"
	"github.com/jur4ikoff/inference-service/internal/runtime"
	"github.com/jur4ikoff/inference-service/internal/service"
	"github.com/jur4ikoff/utils/logging"
	"github.com/jur4ikoff/utils/metrics"
	"github.com/jur4ikoff/utils/postgres"
	"github.com/jur4ikoff/utils/telemetry"
	"github.com/rs/zerolog"
	"google.golang.org/grpc"
)

const shutdownTimeout = 15 * time.Second

func main() {
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "inference-service failed: %v\n", err)
		os.Exit(1)
	}
}

func run() error {
	ctx, stopSignals := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stopSignals()

	cfg, err := config.Load()
	if err != nil {
		return fmt.Errorf("load configuration: %w", err)
	}
	routes, err := manager.NewProxyManager(cfg.Proxy)
	if err != nil {
		return fmt.Errorf("configure model proxy: %w", err)
	}

	logger, err := logging.NewLogger(
		cfg.Environment,
		cfg.LogLevel,
		cfg.ServiceName,
		cfg.Version,
	)
	if err != nil {
		return fmt.Errorf("create logger: %w", err)
	}
	ctx = logger.WithContext(ctx)
	shutdownTracing, err := telemetry.Init(ctx, cfg.ServiceName, cfg.Version, cfg.Environment)
	if err != nil {
		return fmt.Errorf("initialize tracing: %w", err)
	}
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := shutdownTracing(shutdownCtx); err != nil {
			logger.Error().Err(err).Msg("shutdown tracing")
		}
	}()

	return runInference(ctx, stopSignals, cfg, routes, logger)
}

func runInference(ctx context.Context, stopSignals context.CancelFunc, cfg config.Config, routes *manager.ProxyManager, logger zerolog.Logger) error {
	pool, deploymentRepo, err := openDeploymentDatabase(ctx, cfg, logger)
	if err != nil {
		return err
	}
	var repo service.DeploymentRepository
	var monitorRepo manager.DeploymentRepository
	if pool != nil {
		defer pool.Close()
		repo, monitorRepo = deploymentRepo, deploymentRepo
	}

	runtimeClient, err := runtime.NewRuntimeService(cfg.RuntimeService)
	if err != nil {
		return fmt.Errorf("create Docker client: %w", err)
	}
	defer func() {
		if err := runtimeClient.Close(); err != nil {
			logger.Error().Err(err).Msg("failed to close Docker client")
		}
	}()

	deploymentService := service.NewDeploymentService(repo, cfg.Service, runtimeClient)
	appMetrics, err := newAppMetrics(pool, runtimeClient)
	if err != nil {
		return err
	}
	server := api.NewServer(deploymentService, cfg, appMetrics, logger)

	if err = deploymentService.Init(ctx); err != nil {
		return fmt.Errorf("init deployment service: %w", err)
	}

	deploymentManager, err := initDeploymentManager(ctx, monitorRepo, runtimeClient, routes, cfg.DeploymentManager)
	if err != nil {
		return err
	}
	return serve(ctx, stopSignals, cfg, logger, server, deploymentManager, deploymentService, routes, appMetrics)
}

func serve(ctx context.Context, stopSignals context.CancelFunc, cfg config.Config, logger zerolog.Logger, server *grpc.Server, deploymentManager *manager.DeploymentManager, deploymentService *service.DeploymentService, routes *manager.ProxyManager, appMetrics *metrics.Metrics) error {
	listener, err := net.Listen("tcp", cfg.GRPCAddr)
	if err != nil {
		return fmt.Errorf("open gRPC port: %w", err)
	}
	defer listener.Close()
	logger.Info().Str("address", listener.Addr().String()).Msg("GRPC server starting")
	httpMux := http.NewServeMux()
	httpMux.Handle("GET /metrics", appMetrics.Handler())
	httpMux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	httpMux.Handle("/", appMetrics.InstrumentHTTP(routes))
	httpServer := &http.Server{
		Addr: cfg.HTTPAddr, Handler: telemetry.HTTPHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			r = r.WithContext(telemetry.WithLogger(r.Context(), logger))
			defer logging.DebugHTTPRequest(r, "inference-proxy")()
			httpMux.ServeHTTP(w, r)
		}), "inference-proxy"), ReadHeaderTimeout: 5 * time.Second,
		BaseContext: func(net.Listener) context.Context { return context.WithoutCancel(ctx) },
	}
	httpListener, err := net.Listen("tcp", cfg.HTTPAddr)
	if err != nil {
		return fmt.Errorf("open HTTP proxy port: %w", err)
	}
	defer httpListener.Close()
	defer httpServer.Close()
	logger.Info().Str("address", httpListener.Addr().String()).Msg("HTTP model proxy starting")
	httpServers := []*http.Server{httpServer}
	httpListeners := []net.Listener{httpListener}
	if cfg.InternalHTTPAddr != "" {
		readHandler := api.NewHandler(deploymentService).ReadHTTP()
		readServer := &http.Server{
			Handler: http.TimeoutHandler(telemetry.HTTPHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				readHandler.ServeHTTP(w, r.WithContext(telemetry.WithLogger(r.Context(), logger)))
			}), "inference-api"), cfg.RequestTimeout, "request timed out"),
			ReadHeaderTimeout: 5 * time.Second,
			BaseContext:       httpServer.BaseContext,
		}
		readListener, err := net.Listen("tcp", cfg.InternalHTTPAddr)
		if err != nil {
			return fmt.Errorf("open internal HTTP API port: %w", err)
		}
		defer readListener.Close()
		defer readServer.Close()
		httpServers = append(httpServers, readServer)
		httpListeners = append(httpListeners, readListener)
		logger.Info().Str("address", readListener.Addr().String()).Msg("Internal HTTP API starting")
	}

	stopDeploymentManager := startDeploymentManager(ctx, deploymentManager, logger)
	defer stopDeploymentManager()

	serveFailure := waitForServers(ctx, stopSignals, server, listener, httpServers, httpListeners, logger)

	shutdownServers(server, httpServers, logger)
	return serveFailure
}

func openDeploymentDatabase(ctx context.Context, cfg config.Config, logger zerolog.Logger) (*pgxpool.Pool, *repository.DeploymentRepository, error) {
	if cfg.DatabaseURL == "" {
		return nil, nil, nil
	}
	startupCtx, cancelStartup := context.WithTimeout(ctx, cfg.DatabaseConnectTimeout)
	pool, err := postgres.NewPool(startupCtx, cfg.DatabaseURL, cfg.DatabaseMaxConns, cfg.DatabaseMinConns)
	if err != nil {
		cancelStartup()
		return nil, nil, fmt.Errorf("create PostgreSQL pool: %w", err)
	}

	deploymentRepo := repository.NewDeploymentRepository(pool)
	err = deploymentRepo.Check(startupCtx)
	cancelStartup()
	if err != nil {
		pool.Close()
		return nil, nil, fmt.Errorf("check PostgreSQL connection: %w", err)
	}
	logger.Info().Msg("PostgreSQL connection established")
	return pool, deploymentRepo, nil
}

func newAppMetrics(pool *pgxpool.Pool, runtimeClient *runtime.RuntimeService) (*metrics.Metrics, error) {
	appMetrics := metrics.New()
	project := os.Getenv("PLATFORM_COMPOSE_PROJECT")
	if project == "" {
		project = "inference-platform"
	}
	projects := os.Getenv("CONTAINER_METRICS_PROJECTS")
	if projects == "" {
		projects = project + ",stress-test,inference-platform-tests"
	}
	if err := appMetrics.Register(deploymentmetrics.NewContainerLimitsCollector(runtimeClient, projects)); err != nil {
		return nil, fmt.Errorf("register container limit metrics: %w", err)
	}
	if pool != nil {
		if err := appMetrics.Register(deploymentmetrics.NewDeploymentsCollector(pool, runtimeClient)); err != nil {
			return nil, fmt.Errorf("register deployment metrics: %w", err)
		}
	}
	return appMetrics, nil
}

func initDeploymentManager(ctx context.Context, repo manager.DeploymentRepository, runtimeClient *runtime.RuntimeService, routes *manager.ProxyManager, cfg config.DeploymentManagerConfig) (*manager.DeploymentManager, error) {
	if repo == nil {
		return nil, nil
	}
	deploymentManager, err := manager.NewDeploymentManager(repo, runtimeClient, routes, cfg)
	if err != nil {
		return nil, fmt.Errorf("create deployment manager: %w", err)
	}
	if err := deploymentManager.Init(ctx); err != nil {
		return nil, fmt.Errorf("initial deployment reconciliation: %w", err)
	}
	return deploymentManager, nil
}

func shutdownServers(server *grpc.Server, httpServers []*http.Server, logger zerolog.Logger) {
	serverCount := 1 + len(httpServers)
	logger.Info().Dur("timeout", shutdownTimeout).Msg("shutting down servers")
	stopped := make(chan struct{}, serverCount)
	go func() {
		server.GracefulStop()
		stopped <- struct{}{}
	}()
	shutdownCtx, cancelShutdown := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancelShutdown()
	for _, srv := range httpServers {
		go func() {
			if err := srv.Shutdown(shutdownCtx); err != nil {
				_ = srv.Close()
			}
			stopped <- struct{}{}
		}()
	}
	for count := 0; count < serverCount; {
		select {
		case <-stopped:
			count++
		case <-shutdownCtx.Done():
			logger.Warn().Msg("server shutdown timeout reached; forcing stop")
			server.Stop()
			for _, srv := range httpServers {
				_ = srv.Close()
			}
			for count < serverCount {
				<-stopped
				count++
			}
		}
	}
	logger.Info().Msg("servers stopped")
}

func waitForServers(ctx context.Context, stopSignals context.CancelFunc, server *grpc.Server, listener net.Listener, httpServers []*http.Server, httpListeners []net.Listener, logger zerolog.Logger) error {
	serverCount := 1 + len(httpServers)
	serveErr := make(chan error, serverCount)
	go func() {
		serveErr <- server.Serve(listener)
	}()
	for i, srv := range httpServers {
		go func() {
			err := srv.Serve(httpListeners[i])
			if errors.Is(err, http.ErrServerClosed) {
				err = nil
			}
			serveErr <- err
		}()
	}

	var serveFailure error
	select {
	case err := <-serveErr:
		if err != nil {
			serveFailure = fmt.Errorf("serve: %w", err)
			logger.Error().Err(err).Msg("server stopped unexpectedly")
		}
	case <-ctx.Done():
		stopSignals()
	}
	return serveFailure
}

func startDeploymentManager(ctx context.Context, deploymentManager *manager.DeploymentManager, logger zerolog.Logger) func() {
	if deploymentManager == nil {
		return func() {}
	}
	managerCtx, stopManager := context.WithCancel(context.WithoutCancel(ctx))
	managerDone := make(chan struct{})
	stopDeploymentManager := func() {
		stopManager()
		<-managerDone
	}
	defer stopDeploymentManager()
	go func() {
		defer close(managerDone)
		if err := deploymentManager.Run(managerCtx); err != nil {
			logger.Error().Err(err).Msg("deployment manager stopped with an error")
		}
	}()
	logger.Info().Msg("deployment manager started")
	return stopDeploymentManager
}
