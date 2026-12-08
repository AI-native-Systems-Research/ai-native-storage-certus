package policy

// LRU is a port of components/eviction-policy-lru: per pool, an index-based doubly-linked
// list (lru_list.rs) whose removed nodes are recycled through a LIFO free list. Track appends
// at the tail, touch moves to the tail, candidates are read from the head
// (eviction-policy-lru/src/lib.rs:95-191). The port keeps the index arithmetic, including
// node reuse, so a stale handle behaves as it does in the crate: a no-op while its node is
// inactive, and a touch of whatever key reused the node afterwards.
type LRU struct {
	pools []*lruList
}

// NewLRU returns an LRU policy with no pools.
func NewLRU() *LRU { return &LRU{} }

type lruNode struct {
	key        CacheKey
	prev, next int32 // -1 = none
	active     bool
}

type lruList struct {
	nodes      []lruNode
	head, tail int32
	free       []int32
	len        int
}

func newLRUList() *lruList { return &lruList{head: -1, tail: -1} }

func (l *lruList) pushBack(key CacheKey) int32 {
	var idx int32
	if n := len(l.free); n > 0 {
		idx = l.free[n-1]
		l.free = l.free[:n-1]
		l.nodes[idx] = lruNode{key: key, prev: l.tail, next: -1, active: true}
	} else {
		idx = int32(len(l.nodes))
		l.nodes = append(l.nodes, lruNode{key: key, prev: l.tail, next: -1, active: true})
	}
	if l.tail >= 0 {
		l.nodes[l.tail].next = idx
	}
	l.tail = idx
	if l.head < 0 {
		l.head = idx
	}
	l.len++
	return idx
}

func (l *lruList) moveToBack(idx int32) {
	if idx < 0 || int(idx) >= len(l.nodes) || !l.nodes[idx].active || l.tail == idx {
		return
	}
	prev, next := l.nodes[idx].prev, l.nodes[idx].next
	if prev >= 0 {
		l.nodes[prev].next = next
	} else {
		l.head = next
	}
	if next >= 0 {
		l.nodes[next].prev = prev
	}
	l.nodes[idx].prev = l.tail
	l.nodes[idx].next = -1
	if l.tail >= 0 {
		l.nodes[l.tail].next = idx
	}
	l.tail = idx
}

func (l *lruList) remove(idx int32) {
	if idx < 0 || int(idx) >= len(l.nodes) || !l.nodes[idx].active {
		return
	}
	prev, next := l.nodes[idx].prev, l.nodes[idx].next
	if prev >= 0 {
		l.nodes[prev].next = next
	} else {
		l.head = next
	}
	if next >= 0 {
		l.nodes[next].prev = prev
	} else {
		l.tail = prev
	}
	l.nodes[idx].active = false
	l.nodes[idx].prev, l.nodes[idx].next = -1, -1
	l.free = append(l.free, idx)
	l.len--
}

func (l *lruList) popFront() (CacheKey, bool) {
	if l.head < 0 {
		return 0, false
	}
	h := l.head
	k := l.nodes[h].key
	l.remove(h)
	return k, true
}

func (l *lruList) peekFrontN(n int) []CacheKey {
	out := make([]CacheKey, 0, min(n, l.len))
	for cur := l.head; cur >= 0 && len(out) < n; cur = l.nodes[cur].next {
		out = append(out, l.nodes[cur].key)
	}
	return out
}

func (p *LRU) pool(id PoolID) (*lruList, error) {
	if int(id) >= len(p.pools) {
		return nil, ErrInvalidPool{id}
	}
	return p.pools[id], nil
}

// CreatePool adds a pool and returns its id (ids count up from 0).
func (p *LRU) CreatePool() PoolID {
	p.pools = append(p.pools, newLRUList())
	return PoolID(len(p.pools) - 1)
}

// Track appends key at the pool's tail (most recent). Semantics are ignored, as in the crate.
func (p *LRU) Track(pool PoolID, key CacheKey, _ BlockSemantics) (Handle, error) {
	l, err := p.pool(pool)
	if err != nil {
		return Handle{}, err
	}
	return Handle{Pool: pool, Index: uint32(l.pushBack(key))}, nil
}

// Touch moves the handle's node to the tail.
func (p *LRU) Touch(h Handle) error {
	l, err := p.pool(h.Pool)
	if err != nil {
		return err
	}
	l.moveToBack(int32(h.Index))
	return nil
}

// BatchTouch touches each handle in order; it stops at the first invalid pool, having
// touched the handles before it, as the crate does.
func (p *LRU) BatchTouch(hs []Handle) error {
	for _, h := range hs {
		if err := p.Touch(h); err != nil {
			return err
		}
	}
	return nil
}

// Remove unlinks the handle's node; removing it twice is a no-op.
func (p *LRU) Remove(h Handle) error {
	l, err := p.pool(h.Pool)
	if err != nil {
		return err
	}
	l.remove(int32(h.Index))
	return nil
}

// IdentifyNextToEvict pops the head.
func (p *LRU) IdentifyNextToEvict(pool PoolID) (CacheKey, bool) {
	l, err := p.pool(pool)
	if err != nil {
		return 0, false
	}
	return l.popFront()
}

// EvictionCandidates returns up to n keys from the head.
func (p *LRU) EvictionCandidates(pool PoolID, n int) []CacheKey {
	l, err := p.pool(pool)
	if err != nil {
		return nil
	}
	return l.peekFrontN(n)
}

// Len is the number of active keys in the pool.
func (p *LRU) Len(pool PoolID) int {
	l, err := p.pool(pool)
	if err != nil {
		return 0
	}
	return l.len
}

// ClearPool empties the pool.
func (p *LRU) ClearPool(pool PoolID) {
	if int(pool) < len(p.pools) {
		p.pools[pool] = newLRUList()
	}
}
