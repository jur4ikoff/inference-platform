package transport

import (
	"context"
	"io"
	"net/http"
	"time"
)

// RetryHTTPReads bounds JWKS fetches and retries only safe HTTP methods.
type RetryHTTPReads struct{ Next http.RoundTripper }

func (t RetryHTTPReads) RoundTrip(request *http.Request) (*http.Response, error) {
	next := t.Next
	if next == nil {
		next = http.DefaultTransport
	}
	if !safeReadMethod(request.Method) {
		return next.RoundTrip(request)
	}
	for attempt := 0; attempt < 2; attempt++ {
		ctx, cancel := context.WithTimeout(request.Context(), time.Second)
		response, err := next.RoundTrip(request.Clone(ctx))
		if err == nil && response == nil {
			cancel()
			return nil, io.ErrUnexpectedEOF
		}
		if attempt == 1 || request.Context().Err() != nil || !shouldRetryHTTP(response, err) {
			return withResponseTimeout(response, cancel), err
		}
		drainRetryResponse(response)
		cancel()
		if err := waitHTTPRetry(request.Context()); err != nil {
			return nil, err
		}
	}
	return nil, io.ErrUnexpectedEOF
}

func shouldRetryHTTP(response *http.Response, err error) bool {
	return err != nil || response.StatusCode == http.StatusBadGateway ||
		response.StatusCode == http.StatusServiceUnavailable || response.StatusCode == http.StatusGatewayTimeout
}

func withResponseTimeout(response *http.Response, cancel context.CancelFunc) *http.Response {
	if response != nil && response.Body != nil {
		response.Body = &cancelBody{ReadCloser: response.Body, cancel: cancel}
	} else {
		cancel()
	}
	return response
}

func drainRetryResponse(response *http.Response) {
	if response != nil && response.Body != nil {
		_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 4096))
		_ = response.Body.Close()
	}
}

func waitHTTPRetry(ctx context.Context) error {
	timer := time.NewTimer(100 * time.Millisecond)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

type cancelBody struct {
	io.ReadCloser
	cancel context.CancelFunc
}

func (b *cancelBody) Close() error { err := b.ReadCloser.Close(); b.cancel(); return err }

func safeReadMethod(method string) bool {
	return method == http.MethodGet || method == http.MethodHead
}
