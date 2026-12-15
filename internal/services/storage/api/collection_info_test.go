package api

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"

	"recall-miner/internal/services/storage/config"
	"recall-miner/internal/services/storage/vector"
)

// infoClient answers GetCollectionInfo with a fixed result.
type infoClient struct {
	*memClient
	info vector.CollectionInfo
	err  error
}

func (c *infoClient) GetCollectionInfo(context.Context, string) (vector.CollectionInfo, error) {
	return c.info, c.err
}

// GET /db/{id} answers 404 only when the backend confirmed the database is absent. The Recall
// API stops using a copy that answers 404, so a backend that is restarting or unreachable must
// answer a temporary 5xx instead.
func TestCollectionInfoNotFoundOnlyWhenTheBackendSaysSo(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want int
	}{
		{"absent", vector.CollectionNotFound("db_1"), http.StatusNotFound},
		{"backend unreachable", errors.New(`Post "http://qdrant:6333/collections/x/points": connection reset by peer`), http.StatusServiceUnavailable},
		{"present", nil, http.StatusOK},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			client := &infoClient{memClient: newMemClient(), info: vector.CollectionInfo{Name: "db_1", Dimension: 3}, err: tc.err}
			h := NewServerWithClient(config.Config{InternalAPIKey: "synthetic"}, slog.New(slog.NewTextHandler(io.Discard, nil)), client)
			req := httptest.NewRequest(http.MethodGet, "/db/db_1", nil)
			req.Header.Set("X-Internal-Api-Key", "synthetic")
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != tc.want {
				t.Fatalf("status = %d, want %d: %s", rec.Code, tc.want, rec.Body.String())
			}
		})
	}
}
