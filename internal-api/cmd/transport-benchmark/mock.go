package main

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"time"

	inferencev1 "github.com/jur4ikoff/internal-api/gen/go/inference/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/timestamppb"
)

const pageSize = 20

type mockInference struct {
	inferencev1.UnimplementedInferenceServiceServer
	byID   *inferencev1.GetDeploymentByIDResponse
	byName *inferencev1.GetDeploymentByNameResponse
	list   *inferencev1.ListDeploymentsResponse
}

func newMockInference() *mockInference {
	const project = "transport-benchmark"
	started := timestamppb.New(time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC))
	spec := &inferencev1.DeploymentSpec{
		ProviderType:        "HUGGING_FACE",
		ProviderHuggingFace: &inferencev1.HuggingFaceProvider{Repo: "ggml-org/tiny-llamas"},
	}
	deployments := make([]*inferencev1.Deployment, pageSize)
	for i := range deployments {
		id := fmt.Sprintf("00000000-0000-4000-8000-%012x", i+1)
		deployments[i] = &inferencev1.Deployment{
			DeploymentId:   id,
			ContainerId:    "mock-" + id,
			ModelId:        fmt.Sprintf("00000000-0000-4000-9000-%012x", i+1),
			Project:        project,
			Username:       "mock-user",
			Name:           project + "-deployment-" + strconv.Itoa(i+1),
			DeploymentName: "mock-model-" + strconv.Itoa(i+1),
			Status:         inferencev1.ModelStatus_MODEL_STATUS_RUNNING,
			Spec:           spec,
			StartedAt:      started,
			UpdatedAt:      started,
		}
	}
	return &mockInference{
		byID:   &inferencev1.GetDeploymentByIDResponse{Deployment: deployments[0]},
		byName: &inferencev1.GetDeploymentByNameResponse{Deployment: deployments[0]},
		list:   &inferencev1.ListDeploymentsResponse{Deployments: deployments},
	}
}

func (m *mockInference) GetDeploymentByID(_ context.Context, request *inferencev1.GetDeploymentByIDRequest) (*inferencev1.GetDeploymentByIDResponse, error) {
	if request.GetDeploymentId() != m.byID.Deployment.DeploymentId {
		return nil, status.Error(codes.NotFound, "deployment is outside the benchmark fixture")
	}
	return m.byID, nil
}

func (m *mockInference) GetDeploymentByName(_ context.Context, request *inferencev1.GetDeploymentByNameRequest) (*inferencev1.GetDeploymentByNameResponse, error) {
	if request.GetName() != m.byName.Deployment.Name {
		return nil, status.Error(codes.NotFound, "deployment is outside the benchmark fixture")
	}
	return m.byName, nil
}

func (m *mockInference) ListDeployments(_ context.Context, request *inferencev1.ListDeploymentsRequest) (*inferencev1.ListDeploymentsResponse, error) {
	if request.GetLimit() != pageSize || request.GetOffset() != 0 || request.GetNextPageToken() != "" {
		return nil, status.Error(codes.InvalidArgument, "request must match the benchmark page")
	}
	return m.list, nil
}

func (m *mockInference) httpHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET "+deploymentsPath+"/"+m.byID.Deployment.DeploymentId, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, m.byID)
	})
	mux.HandleFunc("GET "+deploymentsPath+"/by-name/"+m.byName.Deployment.Name, func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, m.byName)
	})
	mux.HandleFunc("GET "+deploymentsPath, func(w http.ResponseWriter, r *http.Request) {
		query := r.URL.Query()
		if query.Get("limit") != strconv.Itoa(pageSize) || (query.Get("offset") != "" && query.Get("offset") != "0") || query.Get("next_page_token") != "" {
			http.Error(w, "request must match the benchmark page", http.StatusBadRequest)
			return
		}
		writeJSON(w, m.list)
	})
	return mux
}

func writeJSON(w http.ResponseWriter, response proto.Message) {
	body, err := (protojson.MarshalOptions{UseProtoNames: true}).Marshal(response)
	if err != nil {
		http.Error(w, "could not encode fixture", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(body)
}

func startMock(ctx context.Context, fixture *mockInference) (httpAddress, grpcAddress string, stop func(), err error) {
	var config net.ListenConfig
	httpListener, err := config.Listen(ctx, "tcp4", "127.0.0.1:0")
	if err != nil {
		return "", "", nil, fmt.Errorf("listen for HTTP: %w", err)
	}
	grpcListener, err := config.Listen(ctx, "tcp4", "127.0.0.1:0")
	if err != nil {
		_ = httpListener.Close()
		return "", "", nil, fmt.Errorf("listen for gRPC: %w", err)
	}
	httpServer := &http.Server{Handler: fixture.httpHandler(), ReadHeaderTimeout: time.Second}
	grpcServer := grpc.NewServer()
	inferencev1.RegisterInferenceServiceServer(grpcServer, fixture)
	httpDone := make(chan struct{})
	go func() {
		defer close(httpDone)
		_ = httpServer.Serve(httpListener)
	}()
	grpcDone := make(chan struct{})
	go func() {
		defer close(grpcDone)
		_ = grpcServer.Serve(grpcListener)
	}()
	return httpListener.Addr().String(), grpcListener.Addr().String(), func() {
		_ = httpServer.Close()
		grpcServer.Stop()
		<-httpDone
		<-grpcDone
	}, nil
}
