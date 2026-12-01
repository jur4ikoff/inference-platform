package main

import (
	"context"
	"crypto/md5"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"

	inferencev1 "github.com/jur4ikoff/internal-api/gen/go/inference/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

const (
	fixtureProject  = "transport-benchmark"
	fixtureName     = fixtureProject + "-deployment-1"
	httpURL         = "http://inference-service:9092"
	grpcTarget      = "inference-service:9091"
	deploymentsPath = "/v1/deployments"
	pageSize        = 20
)

type clients struct {
	http *http.Client
	grpc inferencev1.InferenceServiceClient
}

func openClients() (*clients, func(), error) {
	conn, err := grpc.NewClient(grpcTarget, grpc.WithTransportCredentials(insecure.NewCredentials()), grpc.WithDisableRetry())
	if err != nil {
		return nil, nil, err
	}
	transport := &http.Transport{DisableCompression: true, MaxIdleConnsPerHost: 1}
	return &clients{http: &http.Client{Transport: transport}, grpc: inferencev1.NewInferenceServiceClient(conn)}, func() {
		transport.CloseIdleConnections()
		_ = conn.Close()
	}, nil
}

func (c *clients) readHTTP(ctx context.Context, path string, output proto.Message) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, httpURL+path, nil)
	if err != nil {
		return err
	}
	response, err := c.http.Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil {
		return err
	}
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s: %s: %.512s", path, response.Status, body)
	}
	return protojson.Unmarshal(body, output)
}

func scenarios(c *clients) []scenario {
	id := fixtureID(1)
	name := fixtureName
	expectedIDs := make([]string, pageSize)
	for i := range expectedIDs {
		expectedIDs[i] = fixtureID(i + 1)
	}
	slices.Sort(expectedIDs)
	return []scenario{
		{
			name: "GetDeploymentByID",
			call: [2]func(context.Context) (measurement, error){
				func(ctx context.Context) (measurement, error) {
					result, err := c.grpc.GetDeploymentByID(ctx, &inferencev1.GetDeploymentByIDRequest{DeploymentId: id})
					return measurement{deployment: result.GetDeployment()}, err
				},
				func(ctx context.Context) (measurement, error) {
					result := new(inferencev1.GetDeploymentByIDResponse)
					err := c.readHTTP(ctx, deploymentsPath+"/"+id, result)
					return measurement{deployment: result.GetDeployment()}, err
				},
			},
			check: checkDeployment,
		},
		{
			name: "GetDeploymentByName",
			call: [2]func(context.Context) (measurement, error){
				func(ctx context.Context) (measurement, error) {
					result, err := c.grpc.GetDeploymentByName(ctx, &inferencev1.GetDeploymentByNameRequest{Name: name})
					return measurement{deployment: result.GetDeployment()}, err
				},
				func(ctx context.Context) (measurement, error) {
					result := new(inferencev1.GetDeploymentByNameResponse)
					err := c.readHTTP(ctx, deploymentsPath+"/by-name/"+url.PathEscape(name), result)
					return measurement{deployment: result.GetDeployment()}, err
				},
			},
			check: checkDeployment,
		},
		{
			name: "ListDeployments",
			call: [2]func(context.Context) (measurement, error){
				func(ctx context.Context) (measurement, error) {
					result, err := c.grpc.ListDeployments(ctx, &inferencev1.ListDeploymentsRequest{Limit: pageSize})
					return measurement{page: result}, err
				},
				func(ctx context.Context) (measurement, error) {
					result := new(inferencev1.ListDeploymentsResponse)
					err := c.readHTTP(ctx, fmt.Sprintf("%s?limit=%d", deploymentsPath, pageSize), result)
					return measurement{page: result}, err
				},
			},
			check: func(result measurement) error { return checkList(result, expectedIDs) },
		},
	}
}

func fixtureID(n int) string {
	digest := md5.Sum(fmt.Appendf(nil, "inference-seed:deployment:%s:%d", fixtureProject, n))
	return fmt.Sprintf("%x-%x-%x-%x-%x", digest[:4], digest[4:6], digest[6:8], digest[8:10], digest[10:])
}

func checkDeployment(result measurement) error {
	if result.deployment.GetDeploymentId() != fixtureID(1) ||
		result.deployment.GetName() != fixtureName ||
		result.deployment.GetStatus() != inferencev1.ModelStatus_MODEL_STATUS_RUNNING {
		return fmt.Errorf("unexpected deployment: %v", result.deployment)
	}
	return nil
}

func checkList(result measurement, expectedIDs []string) error {
	entries := result.page.GetDeployments()
	if len(entries) != pageSize || result.page.GetNextPageToken() != "" {
		return fmt.Errorf("unexpected deployment count: %d", len(entries))
	}
	for i, entry := range entries {
		id := entry.GetDeploymentId()
		if id != expectedIDs[i] || entry.GetProject() != fixtureProject ||
			entry.GetStatus() != inferencev1.ModelStatus_MODEL_STATUS_RUNNING {
			return fmt.Errorf("unexpected deployment in page: %s", id)
		}
	}
	return nil
}
