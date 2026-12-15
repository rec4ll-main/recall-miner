package handlers

import (
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"

	"recall-miner/internal/client"
	"recall-miner/internal/config"
	"recall-miner/internal/registry"
)

func dbInfoHandlers(t *testing.T, storageURL string) *Handlers {
	t.Helper()
	reg := registry.New()
	reg.Register(registry.RegisterRequest{Name: "db-local", URL: storageURL, Capabilities: []string{"db"}, Metadata: map[string]any{"api": "recall-db-v1"}})
	hc := &http.Client{}
	return New(config.Config{}, slog.New(slog.NewTextHandler(io.Discard, nil)), hc, client.New(hc, "synthetic"), reg, nil)
}

func getDBInfo(h *Handlers) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/db/db_1", nil)
	req.SetPathValue("db_id", "db_1")
	h.DBInfo(rec, req)
	return rec
}

// GET /db/{id} passes on the storage service's status, and a storage service that cannot be
// reached is a temporary 502, never the 404 the Recall API reads as "this copy is gone".
func TestDBInfoAnswers404OnlyWhenStorageSaysSo(t *testing.T) {
	for _, status := range []int{http.StatusNotFound, http.StatusServiceUnavailable} {
		storage := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(`{"error":"x"}`))
		}))
		if got := getDBInfo(dbInfoHandlers(t, storage.URL)).Code; got != status {
			t.Fatalf("storage answered %d: miner answered %d", status, got)
		}
		storage.Close()
	}

	gone := httptest.NewServer(http.NotFoundHandler())
	url := gone.URL
	gone.Close() // nothing listens there now: connection refused
	if got := getDBInfo(dbInfoHandlers(t, url)).Code; got != http.StatusBadGateway {
		t.Fatalf("unreachable storage: miner answered %d, want 502", got)
	}
}
