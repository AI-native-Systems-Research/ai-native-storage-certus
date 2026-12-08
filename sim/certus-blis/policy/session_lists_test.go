package policy

import (
	"errors"
	"reflect"
	"testing"
)

// Only leaves are eligible: a chain's head and interior blocks wait until their descendants go.
func TestSessionListsLeafOnly(t *testing.T) {
	p := NewSessionLists()
	pool := p.CreatePool()
	s7 := BlockSemantics{SessionID: 7}
	p.Track(pool, 0xA, s7)
	p.Track(pool, 0xB, s7)
	p.Track(pool, 0xC, s7)
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{0xC}) {
		t.Fatalf("candidates %v, want only the leaf", got)
	}
	for _, want := range []CacheKey{0xC, 0xB, 0xA} {
		if k, ok := p.IdentifyNextToEvict(pool); !ok || k != want {
			t.Fatalf("victim %#x, want %#x", k, want)
		}
	}
	if _, ok := p.IdentifyNextToEvict(pool); ok {
		t.Fatal("victim from an empty pool")
	}
}

// The victim is the leaf with the oldest stamp across sessions. Touching a non-leaf moves its
// stamp, which counts once it is a leaf again.
func TestSessionListsOldestLeafOrder(t *testing.T) {
	p := NewSessionLists()
	pool := p.CreatePool()
	ha, _ := p.Track(pool, 0xA, BlockSemantics{SessionID: 1}) // stamp 1
	hb, _ := p.Track(pool, 0xB, BlockSemantics{SessionID: 1}) // 2, A's child
	p.Track(pool, 0xD, BlockSemantics{SessionID: 2})          // 3
	p.Track(pool, 0xE, BlockSemantics{SessionID: 3})          // 4
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{0xB, 0xD, 0xE}) {
		t.Fatalf("candidates %v", got)
	}
	p.Touch(hb)                         // B: 5
	if err := p.Touch(ha); err != nil { // A (interior): 6
		t.Fatal(err)
	}
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{0xD, 0xE, 0xB}) {
		t.Fatalf("after touch %v", got)
	}
	p.Remove(hb) // A is the leaf again, with stamp 6
	if err := p.Remove(hb); !errors.Is(err, ErrInvalidHandle{}) {
		t.Fatalf("second remove: %v", err)
	}
	p.Track(pool, 0xF, BlockSemantics{SessionID: 4}) // 7, reusing B's slot
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{0xD, 0xE, 0xA, 0xF}) {
		t.Fatalf("after remove %v", got)
	}
	if h, _ := p.Track(pool, 0xA, BlockSemantics{SessionID: 9}); h != ha || p.Len(pool) != 4 {
		t.Fatalf("re-track not idempotent: %v len %d", h, p.Len(pool))
	}
}

// With every block in session 0 (the model's wiring, and the server's today) a pool is one
// chain and eviction is newest-first.
func TestSessionListsDefaultSessionIsNewestFirst(t *testing.T) {
	p := NewSessionLists()
	pool := p.CreatePool()
	for k := CacheKey(1); k <= 3; k++ {
		p.Track(pool, k, BlockSemantics{})
	}
	for _, want := range []CacheKey{3, 2, 1} {
		if k, _ := p.IdentifyNextToEvict(pool); k != want {
			t.Fatalf("victim %d, want %d", k, want)
		}
	}
}
