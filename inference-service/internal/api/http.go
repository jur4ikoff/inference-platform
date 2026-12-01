package api

import (
	"net/http"
	"strconv"

	inferencev1 "github.com/jur4ikoff/internal-api/gen/go/inference/v1"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

// ReadHTTP exposes the read operations of the internal inference API over JSON.
func (h *Handler) ReadHTTP() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /v1/deployments/{id}", func(w http.ResponseWriter, r *http.Request) {
		response, err := h.GetDeploymentByID(r.Context(), &inferencev1.GetDeploymentByIDRequest{
			DeploymentId: r.PathValue("id"),
		})
		writeResponse(w, response, err)
	})
	mux.HandleFunc("GET /v1/deployments/by-name/{name}", func(w http.ResponseWriter, r *http.Request) {
		response, err := h.GetDeploymentByName(r.Context(), &inferencev1.GetDeploymentByNameRequest{
			Name: r.PathValue("name"),
		})
		writeResponse(w, response, err)
	})
	mux.HandleFunc("GET /v1/deployments", func(w http.ResponseWriter, r *http.Request) {
		query := r.URL.Query()
		offset, offsetErr := parsePageNumber(query.Get("offset"))
		limit, limitErr := parsePageNumber(query.Get("limit"))
		if offsetErr != nil || limitErr != nil {
			http.Error(w, "offset and limit must be integers", http.StatusBadRequest)
			return
		}
		response, err := h.ListDeployments(r.Context(), &inferencev1.ListDeploymentsRequest{
			Offset: offset, Limit: limit, NextPageToken: query.Get("next_page_token"),
		})
		writeResponse(w, response, err)
	})
	return mux
}

func parsePageNumber(value string) (int32, error) {
	if value == "" {
		return 0, nil
	}
	number, err := strconv.ParseInt(value, 10, 32)
	return int32(number), err
}

func writeResponse(w http.ResponseWriter, response proto.Message, err error) {
	if err != nil {
		httpStatus := http.StatusInternalServerError
		switch status.Code(err) {
		case codes.InvalidArgument:
			httpStatus = http.StatusBadRequest
		case codes.NotFound:
			httpStatus = http.StatusNotFound
		case codes.Unavailable:
			httpStatus = http.StatusServiceUnavailable
		case codes.DeadlineExceeded:
			httpStatus = http.StatusGatewayTimeout
		case codes.Canceled:
			httpStatus = http.StatusRequestTimeout
		}
		http.Error(w, status.Convert(err).Message(), httpStatus)
		return
	}
	body, err := (protojson.MarshalOptions{UseProtoNames: true}).Marshal(response)
	if err != nil {
		http.Error(w, "internal server error", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(body)
}
