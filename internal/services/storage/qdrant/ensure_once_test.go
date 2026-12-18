package qdrant

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"recall-miner/internal/services/storage/vector"
)

// countingQdrant wraps stagingFake, records every request, and (like real
// Qdrant) answers 404 for point operations on a collection that does not
// exist, so tests can simulate a wiped store.
type countingQdrant struct {
	fake *stagingFake

	mu       sync.Mutex
	requests []string
}

func newCountingQdrant() *countingQdrant {
	return &countingQdrant{fake: newStagingFake()}
}

func (q *countingQdrant) handler(w http.ResponseWriter, r *http.Request) {
	q.mu.Lock()
	q.requests = append(q.requests, r.Method+" "+r.URL.Path)
	q.mu.Unlock()

	if strings.Contains(r.URL.Path, "/points") || strings.HasSuffix(r.URL.Path, "/index") {
		name := collectionFromRequestPath(r.URL.Path)
		q.fake.mu.Lock()
		_, ok := q.fake.collections[name]
		q.fake.mu.Unlock()
		if !ok {
			http.Error(w, `{"status":{"error":"Not found: Collection doesn't exist!"}}`, http.StatusNotFound)
			return
		}
	}
	q.fake.handler(w, r)
}

func (q *countingQdrant) reset() []string {
	q.mu.Lock()
	defer q.mu.Unlock()
	out := q.requests
	q.requests = nil
	return out
}

func (q *countingQdrant) wipe() {
	q.fake.mu.Lock()
	defer q.fake.mu.Unlock()
	q.fake.collections = map[string]int{}
	q.fake.registry = map[string]map[string]any{}
	q.fake.points = map[string]map[string]pointRec{}
}

// ensureRequests are requests that only create or verify collections and
// payload indexes, or clean up staging.
func ensureRequests(requests []string) []string {
	var out []string
	for _, req := range requests {
		method, path, _ := strings.Cut(req, " ")
		switch {
		case strings.HasSuffix(path, "/index"):
			out = append(out, req)
		case (method == http.MethodGet || method == http.MethodPut) && !strings.Contains(path, "/points") && strings.HasPrefix(path, "/collections/"):
			out = append(out, req)
		case strings.HasSuffix(path, "/points/delete"):
			out = append(out, req)
		}
	}
	return out
}

func TestWarmStoreAndQueryMakeNoEnsureRequests(t *testing.T) {
	q := newCountingQdrant()
	srv := httptest.NewServer(http.HandlerFunc(q.handler))
	t.Cleanup(srv.Close)
	client := newQClient(t, srv)
	ctx := context.Background()

	if err := client.CreateCollection(ctx, "db_a", 2); err != nil {
		t.Fatalf("create: %v", err)
	}
	if _, err := client.InsertVector(ctx, "db_a", []float64{1, 0}, map[string]any{"n": "a"}); err != nil {
		t.Fatalf("first store: %v", err)
	}
	if _, err := client.Search(ctx, "db_a", []float64{1, 0}, 3); err != nil {
		t.Fatalf("first search: %v", err)
	}
	q.reset()

	if err := client.CreateCollection(ctx, "db_b", 2); err != nil {
		t.Fatalf("second create: %v", err)
	}
	create := q.reset()
	if extra := ensureRequests(create); len(extra) != 0 {
		t.Fatalf("warm create made ensure requests: %v", extra)
	}
	// registry lookup (not found) + registry upsert + re-read
	if len(create) != 3 {
		t.Fatalf("warm create made %d requests, want 3: %v", len(create), create)
	}

	if _, err := client.InsertVector(ctx, "db_a", []float64{0, 1}, map[string]any{"n": "b"}); err != nil {
		t.Fatalf("second store: %v", err)
	}
	store := q.reset()
	if extra := ensureRequests(store); len(extra) != 0 {
		t.Fatalf("warm store made ensure/cleanup requests: %v", extra)
	}
	// registry entry+marker lookup, existing-point check, upsert
	if len(store) != 3 {
		t.Fatalf("warm store made %d requests, want 3: %v", len(store), store)
	}

	hits, err := client.Search(ctx, "db_a", []float64{1, 0}, 3)
	if err != nil {
		t.Fatalf("second search: %v", err)
	}
	if len(hits) != 2 {
		t.Fatalf("hits = %#v", hits)
	}
	search := q.reset()
	if extra := ensureRequests(search); len(extra) != 0 {
		t.Fatalf("warm search made ensure/cleanup requests: %v", extra)
	}
	// registry entry+marker lookup, search
	if len(search) != 2 {
		t.Fatalf("warm search made %d requests, want 2: %v", len(search), search)
	}
	t.Logf("warm requests per call: create=%d store=%d query=%d", len(create), len(store), len(search))
}

func TestEnsureMemoReensuresAfterNotFound(t *testing.T) {
	q := newCountingQdrant()
	srv := httptest.NewServer(http.HandlerFunc(q.handler))
	t.Cleanup(srv.Close)
	client := newQClient(t, srv)
	ctx := context.Background()

	if err := client.CreateCollection(ctx, "db_a", 2); err != nil {
		t.Fatalf("create: %v", err)
	}
	if _, err := client.InsertVector(ctx, "db_a", []float64{1, 0}, nil); err != nil {
		t.Fatalf("store: %v", err)
	}

	// The store is wiped behind the client's back.
	q.wipe()

	// The read sees the registry missing, re-creates it once and reports the
	// database as not found (as before this change), instead of failing on
	// a 404 forever.
	_, err := client.Search(ctx, "db_a", []float64{1, 0}, 3)
	if !errors.Is(err, vector.ErrCollectionNotFound) {
		t.Fatalf("search after wipe: err = %v, want not found", err)
	}
	q.fake.mu.Lock()
	_, registryBack := q.fake.collections[registryCollection]
	q.fake.mu.Unlock()
	if !registryBack {
		t.Fatalf("registry collection was not re-created after 404")
	}

	// A new database re-creates the physical collection too.
	if err := client.CreateCollection(ctx, "db_a", 2); err != nil {
		t.Fatalf("create after wipe: %v", err)
	}
	if _, err := client.InsertVector(ctx, "db_a", []float64{1, 0}, nil); err != nil {
		t.Fatalf("store after wipe: %v", err)
	}
	hits, err := client.Search(ctx, "db_a", []float64{1, 0}, 3)
	if err != nil || len(hits) != 1 {
		t.Fatalf("search after re-create: hits=%#v err=%v", hits, err)
	}

	// And it is memoized again afterwards.
	q.reset()
	if _, err := client.Search(ctx, "db_a", []float64{1, 0}, 3); err != nil {
		t.Fatal(err)
	}
	if extra := ensureRequests(q.reset()); len(extra) != 0 {
		t.Fatalf("ensure requests after self-heal: %v", extra)
	}
}

func TestStoreRunsStagingRecoveryWhenMarkerExists(t *testing.T) {
	q := newCountingQdrant()
	srv := httptest.NewServer(http.HandlerFunc(q.handler))
	t.Cleanup(srv.Close)
	client := newQClient(t, srv)
	ctx := context.Background()

	if err := client.CreateCollection(ctx, "db_a", 2); err != nil {
		t.Fatalf("create: %v", err)
	}
	oldEmbed := "550e8400-e29b-41d4-a716-4466554400aa"
	if err := client.RestoreVector(ctx, "db_a", oldEmbed, []float64{9, 9}, nil); err != nil {
		t.Fatalf("seed: %v", err)
	}
	entry, err := client.registryEntry(ctx, "db_a")
	if err != nil {
		t.Fatal(err)
	}
	stg := stagingTenant("db_a")
	staged := "550e8400-e29b-41d4-a716-446655440001"
	if err := client.upsertTenantPoint(ctx, entry.PhysicalCollection, stg, staged, []float64{1, 0}, nil); err != nil {
		t.Fatal(err)
	}
	if err := client.upsertStagingMark(ctx, "db_a", entry.PhysicalCollection, 2, 1, stagingStatusPromoting); err != nil {
		t.Fatal(err)
	}

	// A write on a database with a pending stage finishes the promotion first.
	added := "550e8400-e29b-41d4-a716-446655440002"
	if err := client.RestoreVector(ctx, "db_a", added, []float64{0, 1}, nil); err != nil {
		t.Fatalf("store with pending stage: %v", err)
	}
	if _, ok, err := client.loadStagingMark(ctx, "db_a"); err != nil || ok {
		t.Fatalf("staging mark still present ok=%v err=%v", ok, err)
	}
	hits, err := client.Search(ctx, "db_a", []float64{1, 0}, 10)
	if err != nil {
		t.Fatal(err)
	}
	ids := map[string]bool{}
	for _, hit := range hits {
		ids[hit.ID] = true
	}
	if !ids[staged] || !ids[added] || ids[oldEmbed] {
		t.Fatalf("ids after recovery = %#v", ids)
	}
}

func TestCollectionFromRequestPath(t *testing.T) {
	for path, want := range map[string]string{
		"/collections/recall_vec_registry":                      "recall_vec_registry",
		"/collections/recall_vec_dim_4/points?wait=true":        "recall_vec_dim_4",
		"/collections/recall_vec_dim_4/points/delete?wait=true": "recall_vec_dim_4",
		"/collections/recall_vec_dim_4/index":                   "recall_vec_dim_4",
		"/cluster":                                              "",
	} {
		if got := collectionFromRequestPath(path); got != want {
			t.Errorf("collectionFromRequestPath(%q) = %q, want %q", path, got, want)
		}
	}
}
