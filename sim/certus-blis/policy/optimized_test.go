package policy

import (
	"reflect"
	"testing"
)

func optEstimate(p *Optimized, pool PoolID, k CacheKey) uint8 {
	return p.pools[pool].sketch.estimate(k)
}

// A key whose estimate does not exceed the head's (a tie included) goes in at the head, as the
// next victim; one whose estimate exceeds it goes in at the tail.
func TestOptimizedAdmissionGate(t *testing.T) {
	p := NewOptimized()
	pool := p.CreatePool()
	p.Track(pool, 1, BlockSemantics{}) // empty list: appended
	p.Track(pool, 2, BlockSemantics{}) // estimate 1 = head's 1: refused, at the head
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{2, 1}) {
		t.Fatalf("cold key not held at the head: %v", got)
	}
	// Heat key 9: three tracks, each removed again.
	for range 3 {
		h, _ := p.Track(pool, 9, BlockSemantics{})
		p.Remove(h)
	}
	if e := optEstimate(p, pool, 9); e != 3 {
		t.Fatalf("estimate of 9 = %d, want 3", e)
	}
	p.Track(pool, 9, BlockSemantics{}) // estimate 4 > head's: admitted at the tail
	p.Track(pool, 3, BlockSemantics{}) // cold: at the head
	if got := p.EvictionCandidates(pool, 5); !reflect.DeepEqual(got, []CacheKey{3, 2, 1, 9}) {
		t.Fatalf("hot key not admitted at the tail: %v", got)
	}
	if k, _ := p.IdentifyNextToEvict(pool); k != 3 {
		t.Fatalf("victim %d, want the cold key 3", k)
	}
}

// The sketch halves when the access count reaches a multiple of 10 × the high-water mark of the
// list's length (taken before each insertion).
func TestOptimizedAging(t *testing.T) {
	p := NewOptimized()
	pool := p.CreatePool()
	p.Track(pool, 1, BlockSemantics{}) // access 1, high-water 0
	for range 8 {                      // accesses 2-9, high-water 1, so the period is 10
		h, _ := p.Track(pool, 7, BlockSemantics{})
		p.Remove(h)
	}
	if e := optEstimate(p, pool, 7); e != 8 {
		t.Fatalf("before aging: estimate %d, want 8", e)
	}
	p.Track(pool, 7, BlockSemantics{}) // access 10: 9, halved to 4
	if e, e1 := optEstimate(p, pool, 7), optEstimate(p, pool, 1); e != 4 || e1 != 0 {
		t.Fatalf("after aging: estimates %d and %d, want 4 and 0", e, e1)
	}
	// ClearPool keeps the sketch.
	p.ClearPool(pool)
	if e := optEstimate(p, pool, 7); e != 4 {
		t.Fatalf("after clear: estimate %d, want 4", e)
	}
}
