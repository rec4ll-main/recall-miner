package app

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"recall-miner/internal/config"
	"recall-miner/internal/registry"
)

func shortHold(t *testing.T, max time.Duration) {
	t.Helper()
	oldMax, oldPoll := startupHoldMax, startupHoldPoll
	startupHoldMax, startupHoldPoll = max, 10*time.Millisecond
	t.Cleanup(func() { startupHoldMax, startupHoldPoll = oldMax, oldPoll })
}

func registerEmbedding(srv *server) {
	srv.handlers.Registry().Register(registry.RegisterRequest{
		Name: "gpu", URL: "http://model-proxy:9100", Capabilities: []string{"embedding"}, Models: []string{"m"},
	})
}

func TestStartupHoldWaitsForLateService(t *testing.T) {
	shortHold(t, 5*time.Second)
	srv := testServer(t)
	srv.holdUntil = time.Now().Add(startupHoldWindow)
	go func() { time.Sleep(150 * time.Millisecond); registerEmbedding(srv) }()
	start := time.Now()
	srv.waitForCapability(context.Background(), "embedding", time.Now())
	if took := time.Since(start); took < 100*time.Millisecond || took > 2*time.Second {
		t.Fatalf("waited %v, want about 150ms", took)
	}
	if !srv.handlers.CapabilityReady("embedding") {
		t.Fatal("returned before the service registered")
	}
}

func TestStartupHoldNeverWaitsWhenOff(t *testing.T) {
	shortHold(t, 5*time.Second)
	for name, until := range map[string]time.Time{
		"no hold (tests, tools)": {},
		"window over":            time.Now().Add(-time.Second),
	} {
		srv := testServer(t)
		srv.holdUntil = until
		start := time.Now()
		srv.waitForCapability(context.Background(), "embedding", time.Now())
		if took := time.Since(start); took > 50*time.Millisecond {
			t.Fatalf("%s: waited %v", name, took)
		}
	}
}

func TestStartupHoldIsBounded(t *testing.T) {
	shortHold(t, 200*time.Millisecond)
	srv := testServer(t)
	srv.holdUntil = time.Now().Add(startupHoldWindow)
	start := time.Now()
	srv.waitForCapability(context.Background(), "rerank", time.Now()) // never registers
	if took := time.Since(start); took < 150*time.Millisecond || took > time.Second {
		t.Fatalf("waited %v, want about 200ms (the per-request cap)", took)
	}

	// The window's end caps the wait too.
	srv.holdUntil = time.Now().Add(100 * time.Millisecond)
	shortHold(t, 5*time.Second)
	start = time.Now()
	srv.waitForCapability(context.Background(), "rerank", time.Now())
	if took := time.Since(start); took > time.Second {
		t.Fatalf("waited %v past the end of the window", took)
	}

	// A cancelled request stops waiting.
	srv.holdUntil = time.Now().Add(startupHoldWindow)
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	start = time.Now()
	srv.waitForCapability(ctx, "rerank", time.Now())
	if took := time.Since(start); took > time.Second {
		t.Fatalf("cancelled request waited %v", took)
	}
}

func TestStartupHoldSkipsDisabledGeneration(t *testing.T) {
	shortHold(t, 5*time.Second)
	srv := testServer(t) // GENERATION_ENABLED false: /generate is refused for that reason, at once
	srv.holdUntil = time.Now().Add(startupHoldWindow)
	start := time.Now()
	srv.waitForCapability(context.Background(), "generate", time.Now())
	if took := time.Since(start); took > 50*time.Millisecond {
		t.Fatalf("waited %v for disabled generation", took)
	}
}

func TestCapabilityReadyDB(t *testing.T) {
	srv := testServer(t)
	if srv.handlers.CapabilityReady("db") {
		t.Fatal("ready with no db service")
	}
	srv.handlers.Registry().Register(registry.RegisterRequest{
		Name: "db-a", URL: "http://db-a:9000", Capabilities: []string{"db"}, Metadata: map[string]any{"api": "recall-db-v1"},
	})
	if !srv.handlers.CapabilityReady("db") {
		t.Fatal("not ready with a db service registered")
	}
}

// A signed /generate probe that arrives before the generation service has
// registered: refused with 503 without the hold (what failed probes looked like),
// served once the service registers with it.
func TestStartupHoldSignedGenerateBeforeServiceRegisters(t *testing.T) {
	data, err := os.ReadFile("../../testdata/chutes-t4-receipts.json")
	if err != nil {
		t.Fatal(err)
	}
	var receipts []e2eReceipt
	if err := json.Unmarshal(data, &receipts); err != nil {
		t.Fatal(err)
	}
	var ok200 e2eReceipt
	for _, r := range receipts {
		if r.Status == 200 {
			ok200 = r
			break
		}
	}
	if ok200.Status != 200 {
		t.Fatal("no 200 receipt in testdata")
	}
	miner, prober := mustKey(t, "//Alice"), mustKey(t, "//Bob")
	body := []byte(`{"query":"At what temperature does water boil at sea level?","contexts":[{"id":"public-fact-1","text":"Water boils at 100 degrees Celsius at sea level."}]}`)

	for _, hold := range []bool{false, true} {
		shortHold(t, 5*time.Second)
		sidecar := &e2eSidecar{current: ok200}
		sidecarServer := httptest.NewServer(sidecar)
		t.Setenv("CHUTES_MODEL", "")
		t.Setenv("CHUTES_BACKEND_NAME", "")
		cfg := config.FromEnv()
		cfg.GenerationEnabled = true
		cfg.GenerationBackendTimeout = 30 * time.Second
		cfg.GenerationSidecarMargin = 2 * time.Second
		cfg.InternalAPIKey = "synthetic-internal-key-not-a-secret-0123456789"
		cfg.MinerHotkey = miner.Address
		cfg.ApplicationProberHotkey = prober.Address
		cfg.EpistulaEnvelopeRequired = true
		cfg.ResponseSigningEnabled = true
		cfg.MetricsStorage = "none"
		s := newServer(cfg, slog.New(slog.NewTextHandler(io.Discard, nil)))
		s.keypair = &miner
		if hold {
			s.holdUntil = time.Now().Add(startupHoldWindow)
		}
		router := s.routes()

		go func() {
			time.Sleep(200 * time.Millisecond)
			reg, _ := json.Marshal(map[string]any{"name": "chutes", "url": sidecarServer.URL, "capabilities": []string{"generate"},
				"models": []string{e2eModel}, "metadata": map[string]any{"generation_connector": "chutes"}, "machine_id": "synthetic"})
			req := httptest.NewRequest(http.MethodPost, "/internal/services/register", bytes.NewReader(reg))
			req.Header.Set("X-Internal-Api-Key", cfg.InternalAPIKey)
			req.Header.Set("Content-Type", "application/json")
			router.ServeHTTP(httptest.NewRecorder(), req)
		}()

		req := signedGenerate(t, prober, miner.Address, body)
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, req)
		want := http.StatusServiceUnavailable
		if hold {
			want = http.StatusOK
		}
		if rec.Code != want {
			t.Fatalf("hold=%v: status %d want %d (%s)", hold, rec.Code, want, rec.Body.String())
		}
		if hold {
			verifySignedResponse(t, miner, req, body, rec)
		}
		time.Sleep(300 * time.Millisecond) // let the registration goroutine finish before closing
		sidecarServer.Close()
	}
}
