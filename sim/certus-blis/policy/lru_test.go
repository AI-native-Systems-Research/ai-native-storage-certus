package policy

import (
	"reflect"
	"testing"
)

// The cases mirror lru_list.rs's own tests, so the port answers as the crate does.

func TestLRUOrder(t *testing.T) {
	p := NewLRU()
	pool := p.CreatePool()
	a, _ := p.Track(pool, 1, BlockSemantics{})
	p.Track(pool, 2, BlockSemantics{})
	p.Track(pool, 3, BlockSemantics{})
	if got := p.EvictionCandidates(pool, 10); !reflect.DeepEqual(got, []CacheKey{1, 2, 3}) {
		t.Fatalf("candidates %v", got)
	}
	p.Touch(a)
	if got := p.EvictionCandidates(pool, 2); !reflect.DeepEqual(got, []CacheKey{2, 3}) {
		t.Fatalf("after touch %v", got)
	}
	if k, ok := p.IdentifyNextToEvict(pool); !ok || k != 2 {
		t.Fatalf("next %d %v", k, ok)
	}
	if p.Len(pool) != 2 {
		t.Fatalf("len %d", p.Len(pool))
	}
}

func TestLRURemoveAndReuse(t *testing.T) {
	p := NewLRU()
	pool := p.CreatePool()
	a, _ := p.Track(pool, 1, BlockSemantics{})
	b, _ := p.Track(pool, 2, BlockSemantics{})
	p.Track(pool, 3, BlockSemantics{})
	p.Remove(b)
	p.Remove(b) // idempotent
	if got := p.EvictionCandidates(pool, 10); !reflect.DeepEqual(got, []CacheKey{1, 3}) {
		t.Fatalf("after remove %v", got)
	}
	c, _ := p.Track(pool, 4, BlockSemantics{})
	if c.Index != b.Index {
		t.Fatalf("free list not reused: %d vs %d", c.Index, b.Index)
	}
	p.Remove(a)
	p.Touch(a) // inactive: no-op
	if got := p.EvictionCandidates(pool, 10); !reflect.DeepEqual(got, []CacheKey{3, 4}) {
		t.Fatalf("after reuse %v", got)
	}
	p.ClearPool(pool)
	if p.Len(pool) != 0 {
		t.Fatal("clear")
	}
}

func TestLRUPoolsIndependent(t *testing.T) {
	p := NewLRU()
	a, b := p.CreatePool(), p.CreatePool()
	p.Track(a, 1, BlockSemantics{})
	p.Track(b, 2, BlockSemantics{})
	if got := p.EvictionCandidates(b, 5); !reflect.DeepEqual(got, []CacheKey{2}) {
		t.Fatalf("pool b %v", got)
	}
	if _, err := p.Track(7, 1, BlockSemantics{}); err == nil {
		t.Fatal("invalid pool accepted")
	}
}
