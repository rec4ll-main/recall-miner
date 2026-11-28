package app

import (
	"context"
	"net/http"
	"time"
)

// Right after the miner starts, its services (vector database, embedding,
// rerank, generation) take a few seconds to register with it. A probe from the
// Recall API that arrived in that gap used to be refused at once (422 or 503) and
// counted as a failed probe. For the first startupHoldWindow after start, a
// request whose service has not registered yet now waits for it, at most
// startupHoldMax (well inside the API's 30 s probe timeout), and then runs
// exactly as before. After the window nothing waits, so a service that goes
// down later is still reported at once.
const startupHoldWindow = 90 * time.Second

// Variables only so tests can shorten them.
var (
	startupHoldMax  = 20 * time.Second
	startupHoldPoll = 200 * time.Millisecond
)

// holdAtStartup wraps a probe route that needs capability. It sits inside
// validatorAuth (only signed API requests wait) and outside the concurrency caps (a
// waiting request holds no slot).
func (s *server) holdAtStartup(capability string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.waitForCapability(r.Context(), capability, time.Now())
		next.ServeHTTP(w, r)
	})
}

// waitForCapability returns once capability is ready, the request is cancelled,
// startupHoldMax has passed, or the startup window has ended. holdUntil is zero
// (no waiting) unless the miner was started through New.
func (s *server) waitForCapability(ctx context.Context, capability string, now time.Time) {
	if s.holdUntil.IsZero() || !now.Before(s.holdUntil) {
		return
	}
	end := now.Add(startupHoldMax)
	if s.holdUntil.Before(end) {
		end = s.holdUntil
	}
	for !s.handlers.CapabilityReady(capability) {
		left := time.Until(end)
		if left <= 0 {
			return
		}
		if left > startupHoldPoll {
			left = startupHoldPoll
		}
		if !sleep(ctx, left) {
			return
		}
	}
}
