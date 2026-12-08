// Package policy is the model's replacement-policy interface and its ports of Certus's three
// eviction-policy crates.
//
// Interface mirrors IEvictionPolicy (components/interfaces/src/ieviction_policy.rs): one
// policy instance holds several pools, a tracked key gets a Handle, and the handle — not the
// key — is what touch and remove name. Keys are u64, as Certus's CacheKey is.
//
// The ports, by New's name:
//   - "lru" (LRU): components/eviction-policy-lru, the deployed policy;
//   - "optimized" (Optimized): components/eviction-policy-optimized, LRU behind a count-min
//     admission gate;
//   - "session-lists" (SessionLists): components/eviction-policy-session-lists, per-session
//     chains of which only leaves are evictable.
//
// Each port is held to its crate by a differential test (difftest_test.go): seeded random
// operation sequences run through the Go port and through the crate (the Rust binary in
// difftest/) must print identical results, op by op. The test skips when cargo is not on PATH.
package policy

import "fmt"

// CacheKey is a tracked key, Certus's CacheKey.
type CacheKey = uint64

// PoolID names one pool within a policy instance.
type PoolID uint32

// SessionID is the session a block belongs to (BlockSemantics.session_id).
type SessionID uint64

// BlockSemantics is what a caller states about a block when tracking it.
type BlockSemantics struct {
	SessionID SessionID
}

// Handle is a tracked key's place in its pool (EvictionHandle).
type Handle struct {
	Pool  PoolID
	Index uint32
}

// ErrInvalidPool is returned for an operation on a pool the policy never created.
type ErrInvalidPool struct{ Pool PoolID }

func (e ErrInvalidPool) Error() string { return fmt.Sprintf("invalid pool id: %d", e.Pool) }

// ErrInvalidHandle is returned for a stale or never-issued handle by a policy that reports
// one (session-lists); lru and optimized treat such a handle as a silent no-op, as their
// crates do.
type ErrInvalidHandle struct{}

func (ErrInvalidHandle) Error() string { return "invalid or already-removed handle" }

// EvictionPolicy mirrors IEvictionPolicy.
type EvictionPolicy interface {
	CreatePool() PoolID
	Track(pool PoolID, key CacheKey, sem BlockSemantics) (Handle, error)
	Touch(h Handle) error
	BatchTouch(hs []Handle) error
	Remove(h Handle) error
	// IdentifyNextToEvict removes and returns the pool's next victim.
	IdentifyNextToEvict(pool PoolID) (CacheKey, bool)
	// EvictionCandidates returns up to n keys in eviction order, without removing them.
	EvictionCandidates(pool PoolID, n int) []CacheKey
	Len(pool PoolID) int
	ClearPool(pool PoolID)
}

// New returns the named policy: "lru" (also the empty name), "optimized" or "session-lists",
// the short names apps/eviction-replay-benchmark accepts for the three crates.
func New(name string) (EvictionPolicy, error) {
	switch name {
	case "", "lru":
		return NewLRU(), nil
	case "optimized":
		return NewOptimized(), nil
	case "session-lists":
		return NewSessionLists(), nil
	}
	return nil, fmt.Errorf("unknown policy %q (lru, optimized, session-lists)", name)
}
