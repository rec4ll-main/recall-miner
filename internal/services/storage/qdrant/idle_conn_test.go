package qdrant

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"

	"recall-miner/internal/services/storage/config"
)

// dropReusedServer answers the first request on each connection and closes the connection
// without an answer on the second, as Qdrant does when its idle limit expires just as a
// request arrives.
func dropReusedServer(t *testing.T) (url string, answered, dropped *atomic.Int32, bodies *sync.Map) {
	t.Helper()
	answered, dropped, bodies = new(atomic.Int32), new(atomic.Int32), new(sync.Map)
	var seen sync.Map
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if _, sent := r.Header["Idempotency-Key"]; sent {
			t.Error("Idempotency-Key was sent to the server")
		}
		if _, reused := seen.LoadOrStore(r.RemoteAddr, true); reused {
			dropped.Add(1)
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Errorf("hijack: %v", err)
				return
			}
			_ = conn.Close()
			return
		}
		bodies.Store(answered.Add(1), r.Method+" "+string(body))
		_, _ = io.WriteString(w, `{"status":"ok"}`)
	}))
	t.Cleanup(server.Close)
	return server.URL, answered, dropped, bodies
}

func TestRequestIsRepeatedWhenKeptConnectionWasClosed(t *testing.T) {
	for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPut} {
		t.Run(method, func(t *testing.T) {
			url, answered, dropped, bodies := dropReusedServer(t)
			c := NewClient(config.Config{QdrantURL: url})
			for i := 0; i < 2; i++ {
				if err := c.do(context.Background(), method, "/collections/x/points", map[string]any{"n": i}, &genericResponse{}); err != nil {
					t.Fatalf("request %d: %v", i, err)
				}
			}
			if dropped.Load() != 1 || answered.Load() != 2 {
				t.Fatalf("dropped %d, answered %d; want 1 and 2", dropped.Load(), answered.Load())
			}
			if got, _ := bodies.Load(int32(2)); got != method+` {"n":1}` {
				t.Fatalf("repeated request = %v, want the same method and body", got)
			}
		})
	}
}

// A server that always drops the connection must still produce an error, not a retry loop.
func TestNewConnectionFailureIsNotRepeated(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
			_ = conn.Close()
		}
	}))
	defer server.Close()
	c := NewClient(config.Config{QdrantURL: server.URL})
	if err := c.do(context.Background(), http.MethodPost, "/collections/x/points", map[string]any{}, nil); err == nil {
		t.Fatal("want an error")
	}
	if calls.Load() != 1 {
		t.Fatalf("server saw %d requests, want 1", calls.Load())
	}
}

func TestIdleConnectionsCloseBeforeQdrantClosesThem(t *testing.T) {
	transport, ok := NewClient(config.Config{}).http.Transport.(*http.Transport)
	if !ok {
		t.Fatal("client has no transport of its own")
	}
	const qdrantKeepAlive = 5e9 // 5 s
	if d := transport.IdleConnTimeout; d <= 0 || d >= qdrantKeepAlive {
		t.Fatalf("idle timeout = %v, want under 5s", d)
	}
}
