package service

import (
	"context"
	"github.com/rs/zerolog/log"
	"math"
	"strings"

	"github.com/jur4ikoff/model-service/internal/domain"
)

type ListModelsInput struct {
	Project string
	Offset  int
	Limit   int
}

type ModelsPage struct {
	Models        []domain.Model
	NextPageToken *int
	Statuses      map[string]string
}

func (s *ModelService) List(ctx context.Context, input ListModelsInput) (_ ModelsPage, resultErr error) {
	defer func() {
		if resultErr != nil {
			log.Ctx(ctx).Error().Err(resultErr).Str("component", "ModelService").Msg("List failed")
			return
		}
	}()
	input.Project = strings.TrimSpace(input.Project)
	if input.Project == "" {
		return ModelsPage{}, ErrInvalidInput
	}
	if input.Limit == 0 {
		input.Limit = 20
	}
	if !validModelPage(input) {
		return ModelsPage{}, ErrInvalidInput
	}
	// Fetch one extra row to detect the next page without counting all models.
	models, err := s.models.List(ctx, input.Project, input.Offset, input.Limit+1)
	if err != nil {
		return ModelsPage{}, err
	}
	page := ModelsPage{}
	if len(models) > input.Limit {
		nextOffset := input.Offset + input.Limit
		page.NextPageToken = &nextOffset
		models = models[:input.Limit]
	}
	statuses, err := s.deploymentStatuses(ctx, input.Project, models)
	if err != nil {
		return ModelsPage{}, err
	}
	page.Statuses = statuses
	page.Models = make([]domain.Model, len(models))
	copy(page.Models, models)
	return page, nil
}

func (s *ModelService) deploymentStatuses(ctx context.Context, project string, models []domain.Model) (map[string]string, error) {
	result := make(map[string]string, len(models))
	if len(models) == 0 {
		return result, nil
	}
	if s.runtime == nil {
		return nil, ErrRuntimeUnavailable
	}
	ids := make([]string, len(models))
	for i, model := range models {
		ids[i] = model.ID
		result[model.ID] = "stopped"
	}
	statuses, err := s.runtime.GetLatestDeploymentStatuses(ctx, project, ids)
	if err != nil {
		return nil, err
	}
	for _, model := range models {
		if value, ok := statuses[model.ID]; ok {
			result[model.ID] = modelStatus(value)
		}
	}
	return result, nil
}

func modelStatus(status string) string {
	switch status {
	case "pending", "starting":
		return "starting"
	case "running":
		return "running"
	case "stopping":
		return "stopping"
	case "stopped":
		return "stopped"
	case "failed":
		return "failed"
	default:
		return "unknown"
	}
}

func validModelPage(input ListModelsInput) bool {
	return input.Offset >= 0 && input.Limit >= 1 && input.Limit <= 100 && input.Offset <= math.MaxInt-input.Limit
}
