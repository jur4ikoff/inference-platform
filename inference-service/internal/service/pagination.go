package service

import (
	"context"
	"fmt"
	"github.com/rs/zerolog/log"
	"math"
	"strconv"

	"github.com/jur4ikoff/inference-service/internal/domain"
)

type ListDeploymentsInput struct {
	Offset        int
	Limit         int
	NextPageToken string
}

type DeploymentsPage struct {
	Deployments   []domain.Deployment
	NextPageToken string
}

func (s *DeploymentService) ListDeployments(ctx context.Context, input ListDeploymentsInput) (_ DeploymentsPage, resultErr error) {
	defer func() {
		if resultErr != nil {
			log.Ctx(ctx).Error().Err(resultErr).Str("component", "DeploymentService").Msg("ListDeployments failed")
			return
		}
		log.Ctx(ctx).Info().Str("component", "DeploymentService").Msg("ListDeployments completed")
	}()
	return s.listDeployments(ctx, input, false)
}

func (s *DeploymentService) ListAllDeployments(ctx context.Context, input ListDeploymentsInput) (_ DeploymentsPage, resultErr error) {
	defer func() {
		if resultErr != nil {
			log.Ctx(ctx).Error().Err(resultErr).Str("component", "DeploymentService").Msg("ListAllDeployments failed")
			return
		}
		log.Ctx(ctx).Info().Str("component", "DeploymentService").Msg("ListAllDeployments completed")
	}()
	return s.listDeployments(ctx, input, true)
}

func (s *DeploymentService) listDeployments(ctx context.Context, input ListDeploymentsInput, all bool) (DeploymentsPage, error) {
	input, err := normalizeDeploymentPage(input)
	if err != nil {
		return DeploymentsPage{}, err
	}
	if s.repo == nil {
		return DeploymentsPage{}, domain.ErrDatabaseUnavailable
	}
	// Fetch an extra row to distinguish the last page without a separate count.
	var deployments []domain.Deployment
	if all {
		deployments, err = s.repo.ListAllDeployments(ctx, input.Offset, input.Limit+1)
	} else {
		deployments, err = s.repo.ListDeployments(ctx, input.Offset, input.Limit+1)
	}
	if err != nil {
		return DeploymentsPage{}, err
	}
	page := DeploymentsPage{Deployments: deployments}
	if len(deployments) > input.Limit {
		page.Deployments = deployments[:input.Limit]
		page.NextPageToken = strconv.Itoa(input.Offset + input.Limit)
	}
	return page, nil
}

func normalizeDeploymentPage(input ListDeploymentsInput) (ListDeploymentsInput, error) {
	if input.Limit == 0 {
		input.Limit = 20
	}
	if input.Limit < 1 || input.Limit > 100 {
		return ListDeploymentsInput{}, fmt.Errorf("%w: limit must be between 1 and 100", domain.ErrInvalidPagination)
	}
	if input.NextPageToken != "" {
		offset, err := strconv.Atoi(input.NextPageToken)
		if err != nil || offset < 0 {
			return ListDeploymentsInput{}, fmt.Errorf("%w: next_page_token must be a non-negative 32-bit integer", domain.ErrInvalidPagination)
		}
		input.Offset = offset
	}
	if input.Offset < 0 {
		return ListDeploymentsInput{}, fmt.Errorf("%w: offset must be non-negative", domain.ErrInvalidPagination)
	}
	if input.Offset > math.MaxInt32-input.Limit {
		return ListDeploymentsInput{}, fmt.Errorf("%w: offset is too large", domain.ErrInvalidPagination)
	}
	return input, nil
}
