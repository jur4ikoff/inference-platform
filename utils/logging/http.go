package logging

import (
	"net/http"
	"time"

	"github.com/rs/zerolog"
	"github.com/rs/zerolog/log"
)

// DebugHTTPRequest adds debug-level request lifecycle events to the existing log.
// Callers provide a fixed endpoint group so user data never enters the log.
func DebugHTTPRequest(r *http.Request, endpoint string) func() {
	logger := log.Ctx(r.Context())
	if logger.GetLevel() > zerolog.DebugLevel || zerolog.GlobalLevel() > zerolog.DebugLevel {
		return func() {}
	}
	switch r.URL.Path {
	case "/healthz", "/readyz", "/metrics", "/.well-known/jwks.json":
		return func() {}
	}
	start := time.Now()
	logger.Debug().Str("method", r.Method).Str("endpoint", endpoint).Msg("HTTP handler started")
	return func() {
		logger.Debug().Str("method", r.Method).Str("endpoint", endpoint).
			Dur("duration_ms", time.Since(start)).Msg("HTTP handler finished")
	}
}
