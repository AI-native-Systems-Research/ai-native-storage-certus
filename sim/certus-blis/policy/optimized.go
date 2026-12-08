package policy

// Optimized is a port of components/eviction-policy-optimized: the LRU list of
// eviction-policy-lru (shared here as lruList) with a TinyLFU-style admission gate in front of
// it (eviction-policy-optimized/src/lib.rs:28-60, 140-181). Each pool carries
//
//   - a count-min sketch of 4 rows × 1024 counters of 8 bits. Row r's column is the top 10 bits
//     of key × cmsPrimes[r] (wrapping); increments saturate at 255; the estimate is the minimum
//     over the rows;
//   - an access count and a high-water mark of the list's length.
//
// Track, and only track, feeds the sketch. In order, as the crate does it:
//
//  1. increment the key's counters;
//  2. raise the high-water mark to the list's length before this insertion;
//  3. count the access, and halve every counter (shift right by one) when the high-water mark is
//     non-zero and the access count is a multiple of 10 × the high-water mark. The period is
//     read afresh at every track, so when the high-water mark grows between two halvings the
//     next one falls at the next multiple of the new period, not 10 × length tracks later;
//  4. if the list is empty, append the key at the tail. Otherwise compare the key's estimate,
//     taken after steps 1-3, with the estimate of the key at the head (the next victim): a key
//     whose estimate does not exceed the head's (ties included) is inserted AT the head, where
//     it is the next victim; a key that exceeds it is appended at the tail (most recent).
//
// Touch moves a node to the tail without touching the sketch. As in the crate, track does not
// deduplicate: tracking a key already tracked adds a second node. ClearPool empties the list
// but keeps the sketch, the access count and the high-water mark. A stale handle is a no-op,
// including after ClearPool (the crate range-checks, FR-012).
type Optimized struct {
	pools []*optPool
}

const (
	cmsRows = 4
	cmsCols = 1024
)

var cmsPrimes = [cmsRows]uint64{
	0x9E3779B97F4A7C15,
	0x517CC1B727220A95,
	0x6C62272E07BB0143,
	0xD45D0D6AB7E0F981,
}

type countMinSketch [cmsRows][cmsCols]uint8

func cmsCol(key CacheKey, prime uint64) int { return int((key * prime) >> 54) }

func (s *countMinSketch) increment(key CacheKey) {
	for r, p := range cmsPrimes {
		c := cmsCol(key, p)
		if s[r][c] < 255 {
			s[r][c]++
		}
	}
}

func (s *countMinSketch) estimate(key CacheKey) uint8 {
	m := uint8(255)
	for r, p := range cmsPrimes {
		m = min(m, s[r][cmsCol(key, p)])
	}
	return m
}

func (s *countMinSketch) halve() {
	for r := range s {
		for c := range s[r] {
			s[r][c] >>= 1
		}
	}
}

type optPool struct {
	lru         *lruList
	sketch      countMinSketch
	accessCount uint64
	maxLen      int
}

// NewOptimized returns an optimized policy with no pools.
func NewOptimized() *Optimized { return &Optimized{} }

func (p *Optimized) pool(id PoolID) (*optPool, error) {
	if int(id) >= len(p.pools) {
		return nil, ErrInvalidPool{id}
	}
	return p.pools[id], nil
}

// CreatePool adds a pool and returns its id (ids count up from 0).
func (p *Optimized) CreatePool() PoolID {
	p.pools = append(p.pools, &optPool{lru: newLRUList()})
	return PoolID(len(p.pools) - 1)
}

// Track feeds the sketch and admits the key at the head or the tail (see the type comment).
// Semantics are ignored, as in the crate.
func (p *Optimized) Track(pool PoolID, key CacheKey, _ BlockSemantics) (Handle, error) {
	op, err := p.pool(pool)
	if err != nil {
		return Handle{}, err
	}
	op.sketch.increment(key)
	op.maxLen = max(op.maxLen, op.lru.len)
	op.accessCount++
	if op.maxLen > 0 && op.accessCount%(uint64(op.maxLen)*10) == 0 {
		op.sketch.halve()
	}
	var idx int32
	if headKey, ok := op.lru.peekFrontKey(); ok && op.sketch.estimate(key) <= op.sketch.estimate(headKey) {
		idx = op.lru.pushFront(key)
	} else {
		idx = op.lru.pushBack(key)
	}
	return Handle{Pool: pool, Index: uint32(idx)}, nil
}

// Touch moves the handle's node to the tail; the sketch is not updated.
func (p *Optimized) Touch(h Handle) error {
	op, err := p.pool(h.Pool)
	if err != nil {
		return err
	}
	op.lru.moveToBack(int32(h.Index))
	return nil
}

// BatchTouch touches each handle in order; it stops at the first invalid pool, having
// touched the handles before it, as the crate does.
func (p *Optimized) BatchTouch(hs []Handle) error {
	for _, h := range hs {
		if err := p.Touch(h); err != nil {
			return err
		}
	}
	return nil
}

// Remove unlinks the handle's node; removing it twice is a no-op.
func (p *Optimized) Remove(h Handle) error {
	op, err := p.pool(h.Pool)
	if err != nil {
		return err
	}
	op.lru.remove(int32(h.Index))
	return nil
}

// IdentifyNextToEvict pops the head.
func (p *Optimized) IdentifyNextToEvict(pool PoolID) (CacheKey, bool) {
	op, err := p.pool(pool)
	if err != nil {
		return 0, false
	}
	return op.lru.popFront()
}

// EvictionCandidates returns up to n keys from the head.
func (p *Optimized) EvictionCandidates(pool PoolID, n int) []CacheKey {
	op, err := p.pool(pool)
	if err != nil {
		return nil
	}
	return op.lru.peekFrontN(n)
}

// Len is the number of nodes in the pool's list.
func (p *Optimized) Len(pool PoolID) int {
	op, err := p.pool(pool)
	if err != nil {
		return 0
	}
	return op.lru.len
}

// ClearPool empties the pool's list; the sketch, access count and high-water mark survive.
func (p *Optimized) ClearPool(pool PoolID) {
	if op, err := p.pool(pool); err == nil {
		op.lru = newLRUList()
	}
}

// pushFront inserts key at the head (the next victim), reusing a free node first.
func (l *lruList) pushFront(key CacheKey) int32 {
	var idx int32
	n := lruNode{key: key, prev: -1, next: l.head, active: true}
	if f := len(l.free); f > 0 {
		idx = l.free[f-1]
		l.free = l.free[:f-1]
		l.nodes[idx] = n
	} else {
		idx = int32(len(l.nodes))
		l.nodes = append(l.nodes, n)
	}
	if l.head >= 0 {
		l.nodes[l.head].prev = idx
	}
	l.head = idx
	if l.tail < 0 {
		l.tail = idx
	}
	l.len++
	return idx
}

func (l *lruList) peekFrontKey() (CacheKey, bool) {
	if l.head < 0 {
		return 0, false
	}
	return l.nodes[l.head].key, true
}
