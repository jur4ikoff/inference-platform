package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"runtime"
	"syscall"
	"time"

	"google.golang.org/protobuf/proto"
)

type sample struct {
	ElapsedNS int64 `json:"elapsed_ns"`
	LatencyNS int64 `json:"latency_ns"`
}

type phase struct {
	Operations int   `json:"operations"`
	DurationNS int64 `json:"duration_ns"`
}

type transportResult struct {
	Name        string   `json:"name"`
	Warmup      phase    `json:"warmup"`
	Measurement phase    `json:"measurement"`
	Teardown    phase    `json:"teardown"`
	Samples     []sample `json:"samples"`
}

type overhead struct {
	Operations      int     `json:"operations"`
	WallNSPerOp     float64 `json:"wall_ns_per_op"`
	ObservedNSPerOp float64 `json:"observed_ns_per_op"`
}

type scenarioResult struct {
	Name       string            `json:"name"`
	ElapsedNS  int64             `json:"elapsed_ns"`
	Transports []transportResult `json:"transports"`
}

type report struct {
	Stand      string           `json:"stand"`
	StartedAt  time.Time        `json:"started_at"`
	ElapsedNS  int64            `json:"elapsed_ns"`
	GoVersion  string           `json:"go_version"`
	Platform   string           `json:"platform"`
	GOMAXPROCS int              `json:"gomaxprocs"`
	Overhead   overhead         `json:"overhead"`
	Scenarios  []scenarioResult `json:"scenarios"`
}

type scenario struct {
	name     string
	call     [2]func(context.Context) (proto.Message, error)
	expected proto.Message
}

func main() {
	warmup := flag.Int("warmup", 5, "warmup requests per transport and scenario")
	samples := flag.Int("samples", 100, "measured requests per transport and scenario (minimum 100)")
	flag.Parse()
	if *warmup < 1 || *samples < 100 || flag.NArg() != 0 {
		flag.Usage()
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	runtime.GOMAXPROCS(1)
	result, err := runOnMock(ctx, *warmup, *samples)
	stop()
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(result)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func runOnMock(ctx context.Context, warmupCount, sampleCount int) (*report, error) {
	fixture := newMockInference()
	httpAddress, grpcAddress, stopServer, err := startMock(ctx, fixture)
	if err != nil {
		return nil, err
	}
	defer stopServer()
	c, closeClients, err := openClients("http://"+httpAddress, grpcAddress)
	if err != nil {
		return nil, err
	}
	defer closeClients()
	return runBenchmark(ctx, scenarios(c, fixture), warmupCount, sampleCount)
}

func runBenchmark(ctx context.Context, specs []scenario, warmupCount, sampleCount int) (*report, error) {
	started := time.Now()
	result := &report{
		Stand:      "mock",
		StartedAt:  started.UTC(),
		GoVersion:  runtime.Version(),
		Platform:   runtime.GOOS + "/" + runtime.GOARCH,
		GOMAXPROCS: runtime.GOMAXPROCS(0),
	}
	for _, spec := range specs {
		measurement, err := runScenario(ctx, spec, warmupCount, sampleCount)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", spec.name, err)
		}
		result.Scenarios = append(result.Scenarios, measurement)
	}
	result.Overhead = measureOverhead()
	result.ElapsedNS = time.Since(started).Nanoseconds()
	return result, nil
}

func runScenario(ctx context.Context, spec scenario, warmupCount, sampleCount int) (scenarioResult, error) {
	started := time.Now()
	result := scenarioResult{Name: spec.name, Transports: make([]transportResult, 2)}
	for i, name := range []string{"gRPC + Protobuf", "HTTP/1.1 + JSON"} {
		result.Transports[i].Name = name
		result.Transports[i].Samples = make([]sample, 0, sampleCount)
	}
	if err := runPairs(ctx, started, spec, result.Transports, warmupCount, false); err != nil {
		return scenarioResult{}, err
	}
	if err := runPairs(ctx, started, spec, result.Transports, sampleCount, true); err != nil {
		return scenarioResult{}, err
	}
	result.ElapsedNS = time.Since(started).Nanoseconds()
	return result, nil
}

func runPairs(ctx context.Context, origin time.Time, spec scenario, results []transportResult, count int, measured bool) error {
	for pair := range count {
		for position := range spec.call {
			index := (pair + position) % len(spec.call)
			callCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
			var response proto.Message
			observation, err := observe(origin, func() error {
				var err error
				response, err = spec.call[index](callCtx)
				return err
			})
			cancel()
			if err != nil {
				return fmt.Errorf("%s request %d: %w", results[index].Name, pair+1, err)
			}
			if !proto.Equal(response, spec.expected) {
				return fmt.Errorf("verify %s request %d: response differs from fixture", results[index].Name, pair+1)
			}
			result := &results[index]
			if measured {
				result.Samples = append(result.Samples, observation)
				result.Measurement.Operations++
				result.Measurement.DurationNS += observation.LatencyNS
			} else {
				result.Warmup.Operations++
				result.Warmup.DurationNS += observation.LatencyNS
			}
		}
	}
	return nil
}

func observe(origin time.Time, operation func() error) (sample, error) {
	started := time.Now()
	err := operation()
	finished := time.Now()
	return sample{
		ElapsedNS: finished.Sub(origin).Nanoseconds(),
		LatencyNS: finished.Sub(started).Nanoseconds(),
	}, err
}

func measureOverhead() overhead {
	const count = 100_000
	samples := make([]sample, 0, count)
	noOp := func() error { return nil }
	started := time.Now()
	for range count {
		observation, _ := observe(started, noOp)
		samples = append(samples, observation)
	}
	elapsed := time.Since(started)
	var observed int64
	for _, observation := range samples {
		observed += observation.LatencyNS
	}
	return overhead{
		Operations:      count,
		WallNSPerOp:     float64(elapsed.Nanoseconds()) / count,
		ObservedNSPerOp: float64(observed) / count,
	}
}
