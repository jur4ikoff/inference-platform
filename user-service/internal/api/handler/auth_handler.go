package handler

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"

	"github.com/danielgtaylor/huma/v2"
	"github.com/jur4ikoff/user-service/internal/domain"
	"github.com/jur4ikoff/user-service/internal/service"
	"github.com/jur4ikoff/utils/authjwt"
	"github.com/rs/zerolog/log"
)

type authService interface {
	Register(context.Context, service.RegisterInput) (service.RegisteredUser, error)
	Login(context.Context, service.LoginInput) (service.AccessToken, error)
	ChangePassword(context.Context, string) error
	Verify(context.Context, string) (service.Principal, error)
	PublicJWKSet() (authjwt.JWKSet, error)
}

// AuthHandler adapts authentication-related HTTP requests to UserService.
type AuthHandler struct {
	authService   authService
	projectTokens projectTokenService
}

type emailMFAService interface {
	BeginEmailMFA(context.Context) (string, error)
	EnableEmailMFA(context.Context, string, string) error
	VerifyLoginCode(context.Context, string, string) (service.AccessToken, error)
}

type projectTokenService interface {
	Create(context.Context, string) (service.AccessToken, error)
}

func NewAuthHandler(authService authService, projectTokens ...projectTokenService) *AuthHandler {
	h := &AuthHandler{authService: authService}
	if len(projectTokens) > 0 {
		h.projectTokens = projectTokens[0]
	}
	return h
}

func (h *AuthHandler) ProjectToken(ctx context.Context, input *ProjectTokenInput) (*ProjectTokenOutput, error) {
	if h.projectTokens == nil {
		return nil, huma.Error404NotFound("resource not found")
	}
	token, err := h.projectTokens.Create(ctx, input.Body.ProjectName)
	if err != nil {
		return nil, mapServiceError(err)
	}
	return &ProjectTokenOutput{Body: AccessTokenResponse{AccessToken: token.Value, TokenType: "Bearer", ExpiresAt: token.ExpiresAt}}, nil
}

func (h *AuthHandler) JWKS(w http.ResponseWriter, r *http.Request) {
	keys, err := h.authService.PublicJWKSet()
	if err != nil {
		log.Ctx(r.Context()).Error().Err(err).Msg("failed to load public keys")
		http.Error(w, "service unavailable", http.StatusServiceUnavailable)
		return
	}
	log.Ctx(r.Context()).Info().Msg("public keys loaded")
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "public, max-age=60")
	_ = json.NewEncoder(w).Encode(keys)
}

func (h *AuthHandler) Middleware(api huma.API) AuthMiddleware {
	return AuthenticationMiddleware(api, h.authService)
}

func (h *AuthHandler) Register(ctx context.Context, input *RegisterInput) (*RegisterOutput, error) {
	user, err := h.authService.Register(ctx, service.RegisterInput{
		Login:     input.Body.Login,
		Firstname: input.Body.Firstname,
		Lastname:  input.Body.Lastname,
		Email:     input.Body.Email,
		Password:  input.Body.Password,
	})
	if err != nil {
		return nil, mapServiceError(err)
	}

	return &RegisterOutput{
		Body: RegisteredUserResponse{
			Login:        user.Login,
			ID:           string(user.ID),
			PlatformRole: user.PlatformRole,
			Email:        user.Email,
			Firstname:    user.Firstname,
			Lastname:     user.Lastname,
		},
	}, nil
}

func (h *AuthHandler) Login(ctx context.Context, input *LoginInput) (*LoginOutput, error) {
	token, err := h.authService.Login(ctx, service.LoginInput{
		Login:    input.Body.Login,
		Password: input.Body.Password,
	})
	if err != nil {
		return nil, mapServiceError(err)
	}

	output := &LoginOutput{Status: http.StatusOK, CacheControl: "no-store"}
	if token.ChallengeID != "" {
		output.Status = http.StatusAccepted
		output.Body.ChallengeID = token.ChallengeID
		return output, nil
	}
	output.Body = LoginResponse{AccessToken: token.Value, TokenType: "Bearer", ExpiresAt: &token.ExpiresAt}
	return output, nil
}

func (h *AuthHandler) ChangePassword(ctx context.Context, input *ChangePasswordInput) (*struct{}, error) {
	if err := h.authService.ChangePassword(ctx, input.Body.Password); err != nil {
		return nil, mapServiceError(err)
	}
	return nil, nil
}

func (h *AuthHandler) BeginEmailMFA(ctx context.Context, _ *struct{}) (*EmailMFAOutput, error) {
	svc, ok := h.authService.(emailMFAService)
	if !ok {
		return nil, mapServiceError(service.ErrMailDelivery)
	}
	id, err := svc.BeginEmailMFA(ctx)
	if err != nil {
		return nil, mapServiceError(err)
	}
	output := &EmailMFAOutput{CacheControl: "no-store"}
	output.Body.ChallengeID = id
	return output, nil
}

func (h *AuthHandler) EnableEmailMFA(ctx context.Context, input *EmailCodeInput) (*struct{}, error) {
	svc, ok := h.authService.(emailMFAService)
	if !ok {
		return nil, mapServiceError(service.ErrMailDelivery)
	}
	if err := svc.EnableEmailMFA(ctx, input.Body.ChallengeID, input.Body.Code); err != nil {
		return nil, mapServiceError(err)
	}
	return nil, nil
}

func (h *AuthHandler) VerifyLoginCode(ctx context.Context, input *EmailCodeInput) (*VerifyLoginOutput, error) {
	svc, ok := h.authService.(emailMFAService)
	if !ok {
		return nil, mapServiceError(service.ErrMailDelivery)
	}
	token, err := svc.VerifyLoginCode(ctx, input.Body.ChallengeID, input.Body.Code)
	if err != nil {
		return nil, mapServiceError(err)
	}
	return &VerifyLoginOutput{CacheControl: "no-store", Body: AccessTokenResponse{
		AccessToken: token.Value, TokenType: "Bearer", ExpiresAt: token.ExpiresAt,
	}}, nil
}

// Authenticate handles internal auth_request subrequests from the reverse proxy.
func (h *AuthHandler) Authenticate(w http.ResponseWriter, r *http.Request) {
	rawToken, ok := bearerToken(r.Header.Get("Authorization"))
	if !ok {
		http.Error(w, "missing or invalid bearer token", http.StatusUnauthorized)
		return
	}
	principal, err := h.authService.Verify(r.Context(), rawToken)
	if err != nil {
		http.Error(w, "missing or invalid bearer token", http.StatusUnauthorized)
		return
	}
	w.Header().Set("X-User-ID", string(principal.UserID))
	w.WriteHeader(http.StatusNoContent)
}

func mapServiceError(err error) error {
	for _, mapping := range serviceErrors {
		if errors.Is(err, mapping.cause) {
			return huma.NewError(mapping.status, mapping.detail)
		}
	}
	return huma.Error500InternalServerError("internal server error")
}

var serviceErrors = []struct {
	cause  error
	status int
	detail string
}{
	{service.ErrInvalidToken, http.StatusUnauthorized, "missing or invalid bearer token"},
	{service.ErrForbidden, http.StatusForbidden, "access denied"},
	{service.ErrInvalidInput, http.StatusBadRequest, "invalid request"},
	{domain.ErrLastAdministrator, http.StatusConflict, "operation would remove the last administrator or project teamlead"},
	{domain.ErrLastTeamlead, http.StatusConflict, "operation would remove the last administrator or project teamlead"},
	{domain.ErrProjectExists, http.StatusConflict, "project name is already reserved"},
	{domain.ErrProjectNotFound, http.StatusNotFound, "resource not found"},
	{domain.ErrMemberNotFound, http.StatusNotFound, "resource not found"},
	{domain.ErrRoleNotFound, http.StatusNotFound, "resource not found"},
	{domain.ErrRoleAlreadyExists, http.StatusConflict, "role name is already registered"},
	{domain.ErrRoleAssigned, http.StatusConflict, "role is protected or assigned"},
	{domain.ErrSystemRole, http.StatusConflict, "role is protected or assigned"},
	{domain.ErrEmailAlreadyTaken, http.StatusConflict, "email is already registered"},
	{domain.ErrLoginAlreadyTaken, http.StatusConflict, "login is already registered"},
	{service.ErrInvalidCredentials, http.StatusUnauthorized, "invalid email or password"},
	{service.ErrInvalidCode, http.StatusUnauthorized, "invalid or expired verification code"},
	{service.ErrCodeRateLimit, http.StatusTooManyRequests, "verification code recently sent"},
	{service.ErrMFAEnabled, http.StatusConflict, "email two-factor authentication is already enabled"},
	{service.ErrPasswordWorkBusy, http.StatusServiceUnavailable, "authentication temporarily unavailable"},
	{service.ErrMailDelivery, http.StatusServiceUnavailable, "authentication temporarily unavailable"},
	{domain.ErrUserNotFound, http.StatusNotFound, "user not found"},
}
