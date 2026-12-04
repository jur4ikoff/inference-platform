package main

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"

	inferencev1 "github.com/jur4ikoff/internal-api/gen/go/inference/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

const deploymentsPath = "/v1/deployments"

type clients struct {
	http    *http.Client
	httpURL string
	grpc    inferencev1.InferenceServiceClient
}

func openClients(httpURL, grpcTarget string) (*clients, func(), error) {
	conn, err := grpc.NewClient(grpcTarget, grpc.WithTransportCredentials(insecure.NewCredentials()), grpc.WithDisableRetry())
	if err != nil {
		return nil, nil, err
	}
	transport := &http.Transport{DisableCompression: true, MaxIdleConnsPerHost: 1}
	return &clients{
			http:    &http.Client{Transport: transport},
			httpURL: httpURL,
			grpc:    inferencev1.NewInferenceServiceClient(conn),
		}, func() {
			transport.CloseIdleConnections()
			_ = conn.Close()
		}, nil
}

func (c *clients) readHTTP(ctx context.Context, path string, output proto.Message) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, c.httpURL+path, nil)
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

func scenarios(c *clients, fixture *mockInference) []scenario {
	id := fixture.byID.Deployment.DeploymentId
	name := fixture.byName.Deployment.Name
	idPath := deploymentsPath + "/" + id
	namePath := deploymentsPath + "/by-name/" + url.PathEscape(name)
	listPath := deploymentsPath + "?limit=" + strconv.Itoa(pageSize)
	return []scenario{
		{
			name: "GetDeploymentByID",
			call: [2]func(context.Context) (proto.Message, error){
				func(ctx context.Context) (proto.Message, error) {
					return c.grpc.GetDeploymentByID(ctx, &inferencev1.GetDeploymentByIDRequest{DeploymentId: id})
				},
				func(ctx context.Context) (proto.Message, error) {
					result := new(inferencev1.GetDeploymentByIDResponse)
					return result, c.readHTTP(ctx, idPath, result)
				},
			},
			expected: fixture.byID,
		},
		{
			name: "GetDeploymentByName",
			call: [2]func(context.Context) (proto.Message, error){
				func(ctx context.Context) (proto.Message, error) {
					return c.grpc.GetDeploymentByName(ctx, &inferencev1.GetDeploymentByNameRequest{Name: name})
				},
				func(ctx context.Context) (proto.Message, error) {
					result := new(inferencev1.GetDeploymentByNameResponse)
					return result, c.readHTTP(ctx, namePath, result)
				},
			},
			expected: fixture.byName,
		},
		{
			name: "ListDeployments",
			call: [2]func(context.Context) (proto.Message, error){
				func(ctx context.Context) (proto.Message, error) {
					return c.grpc.ListDeployments(ctx, &inferencev1.ListDeploymentsRequest{Limit: pageSize})
				},
				func(ctx context.Context) (proto.Message, error) {
					result := new(inferencev1.ListDeploymentsResponse)
					return result, c.readHTTP(ctx, listPath, result)
				},
			},
			expected: fixture.list,
		},
	}
}
