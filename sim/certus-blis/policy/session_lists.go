package policy

// SessionLists is a port of components/eviction-policy-session-lists (lib.rs, session_list.rs):
// per pool, blocks form one linear chain per session id. A newly tracked block becomes the child
// of its session's current leaf. Only leaves (blocks with no tracked child) are eligible, and
// the victim is the leaf with the oldest stamp across every session of the pool; stamps come
// from a per-pool logical clock that ticks on every new track and every touch, so ties are
// impossible (the crate orders leaves by (stamp, index) in a BTreeSet; here a treap).
//
// Unlike lru and optimized:
//   - Track is idempotent per pool: tracking a key already tracked refreshes its stamp and
//     returns the existing handle, ignoring the semantics passed the second time;
//   - Touch, BatchTouch and Remove of a stale handle (removed, or issued before ClearPool)
//     return ErrInvalidHandle. BatchTouch stops at the first error, having touched the handles
//     before it;
//   - touching a non-leaf refreshes its stamp, which matters only once it becomes a leaf again;
//   - removing a leaf makes its parent the session's leaf, with the parent's old stamp; removing
//     an interior block splices the chain; eviction does not refresh anyone's stamp.
//
// ClearPool resets the pool, its clock included. With session-unaware callers (every block in
// session 0, the model's and today's server wiring) each pool is a single chain whose one leaf
// is the newest block, so eviction is newest-first.
type SessionLists struct {
	pools []*slPool
}

type slNode struct {
	key           CacheKey
	session       SessionID
	parent, child int32 // -1 = none
	stamp         uint64
	active        bool
}

type slPool struct {
	nodes    []slNode
	free     []int32
	byKey    map[CacheKey]int32
	sessions map[SessionID]int32 // session -> its current leaf
	leaves   leafSet
	clock    uint64
	len      int
}

func newSLPool() *slPool {
	return &slPool{byKey: map[CacheKey]int32{}, sessions: map[SessionID]int32{}}
}

// NewSessionLists returns a session-lists policy with no pools.
func NewSessionLists() *SessionLists { return &SessionLists{} }

func (p *slPool) tick() uint64 { p.clock++; return p.clock }

func (p *slPool) alloc(n slNode) int32 {
	if f := len(p.free); f > 0 {
		idx := p.free[f-1]
		p.free = p.free[:f-1]
		p.nodes[idx] = n
		return idx
	}
	p.nodes = append(p.nodes, n)
	return int32(len(p.nodes) - 1)
}

func (p *slPool) isActive(idx uint32) bool {
	return int(idx) < len(p.nodes) && p.nodes[idx].active
}

func (p *slPool) register(key CacheKey, session SessionID) int32 {
	if idx, ok := p.byKey[key]; ok {
		p.touch(uint32(idx))
		return idx
	}
	stamp := p.tick()
	parent, hasParent := p.sessions[session]
	if !hasParent {
		parent = -1
	}
	idx := p.alloc(slNode{key: key, session: session, parent: parent, child: -1, stamp: stamp, active: true})
	if hasParent {
		p.leaves.remove(leafKey{p.nodes[parent].stamp, parent})
		p.nodes[parent].child = idx
	}
	p.sessions[session] = idx
	p.leaves.insert(leafKey{stamp, idx})
	p.byKey[key] = idx
	p.len++
	return idx
}

func (p *slPool) touch(idx uint32) bool {
	if !p.isActive(idx) {
		return false
	}
	n := &p.nodes[idx]
	old := n.stamp
	n.stamp = p.tick()
	if n.child < 0 {
		p.leaves.remove(leafKey{old, int32(idx)})
		p.leaves.insert(leafKey{n.stamp, int32(idx)})
	}
	return true
}

func (p *slPool) unlink(idx int32) CacheKey {
	n := p.nodes[idx]
	if n.child >= 0 {
		p.nodes[n.child].parent = n.parent
	}
	if n.parent >= 0 {
		p.nodes[n.parent].child = n.child
	}
	if n.child < 0 {
		p.leaves.remove(leafKey{n.stamp, idx})
		if n.parent >= 0 {
			p.leaves.insert(leafKey{p.nodes[n.parent].stamp, n.parent})
			p.sessions[n.session] = n.parent
		} else {
			delete(p.sessions, n.session)
		}
	}
	delete(p.byKey, n.key)
	p.nodes[idx].active = false
	p.nodes[idx].parent, p.nodes[idx].child = -1, -1
	p.free = append(p.free, idx)
	p.len--
	return n.key
}

func (sl *SessionLists) pool(id PoolID) (*slPool, error) {
	if int(id) >= len(sl.pools) {
		return nil, ErrInvalidPool{id}
	}
	return sl.pools[id], nil
}

// CreatePool adds a pool and returns its id (ids count up from 0).
func (sl *SessionLists) CreatePool() PoolID {
	sl.pools = append(sl.pools, newSLPool())
	return PoolID(len(sl.pools) - 1)
}

// Track links key as the new leaf of sem.SessionID's chain, or refreshes it if already tracked.
func (sl *SessionLists) Track(pool PoolID, key CacheKey, sem BlockSemantics) (Handle, error) {
	p, err := sl.pool(pool)
	if err != nil {
		return Handle{}, err
	}
	return Handle{Pool: pool, Index: uint32(p.register(key, sem.SessionID))}, nil
}

// Touch refreshes the handle's stamp; a stale handle is ErrInvalidHandle.
func (sl *SessionLists) Touch(h Handle) error {
	p, err := sl.pool(h.Pool)
	if err != nil {
		return err
	}
	if !p.touch(h.Index) {
		return ErrInvalidHandle{}
	}
	return nil
}

// BatchTouch touches each handle in order and stops at the first error.
func (sl *SessionLists) BatchTouch(hs []Handle) error {
	for _, h := range hs {
		if err := sl.Touch(h); err != nil {
			return err
		}
	}
	return nil
}

// Remove splices the handle's block out of its chain; a stale handle is ErrInvalidHandle.
func (sl *SessionLists) Remove(h Handle) error {
	p, err := sl.pool(h.Pool)
	if err != nil {
		return err
	}
	if !p.isActive(h.Index) {
		return ErrInvalidHandle{}
	}
	p.unlink(int32(h.Index))
	return nil
}

// IdentifyNextToEvict removes and returns the oldest-stamped leaf.
func (sl *SessionLists) IdentifyNextToEvict(pool PoolID) (CacheKey, bool) {
	p, err := sl.pool(pool)
	if err != nil {
		return 0, false
	}
	lk, ok := p.leaves.first()
	if !ok {
		return 0, false
	}
	return p.unlink(lk.idx), true
}

// EvictionCandidates returns up to n leaves, oldest stamp first, without removing them.
func (sl *SessionLists) EvictionCandidates(pool PoolID, n int) []CacheKey {
	p, err := sl.pool(pool)
	if err != nil {
		return nil
	}
	out := make([]CacheKey, 0, min(n, p.leaves.size))
	p.leaves.ascend(func(lk leafKey) bool {
		if len(out) >= n {
			return false
		}
		out = append(out, p.nodes[lk.idx].key)
		return true
	})
	return out
}

// Len is the number of tracked blocks in the pool (leaves and interior alike).
func (sl *SessionLists) Len(pool PoolID) int {
	p, err := sl.pool(pool)
	if err != nil {
		return 0
	}
	return p.len
}

// ClearPool resets the pool, clock included.
func (sl *SessionLists) ClearPool(pool PoolID) {
	if int(pool) < len(sl.pools) {
		sl.pools[pool] = newSLPool()
	}
}

// leafKey orders leaves as the crate's BTreeSet<(stamp, index)> does.
type leafKey struct {
	stamp uint64
	idx   int32
}

func (a leafKey) less(b leafKey) bool {
	return a.stamp < b.stamp || (a.stamp == b.stamp && a.idx < b.idx)
}

// leafSet is an ordered set of leafKeys: a treap with deterministic priorities.
type leafSet struct {
	root *treapNode
	rng  uint64
	size int
}

type treapNode struct {
	k           leafKey
	prio        uint64
	left, right *treapNode
}

// split returns the nodes < k and the nodes >= k.
func split(t *treapNode, k leafKey) (*treapNode, *treapNode) {
	if t == nil {
		return nil, nil
	}
	if t.k.less(k) {
		l, r := split(t.right, k)
		t.right = l
		return t, r
	}
	l, r := split(t.left, k)
	t.left = r
	return l, t
}

func merge(a, b *treapNode) *treapNode {
	if a == nil {
		return b
	}
	if b == nil {
		return a
	}
	if a.prio > b.prio {
		a.right = merge(a.right, b)
		return a
	}
	b.left = merge(a, b.left)
	return b
}

func (s *leafSet) insert(k leafKey) {
	s.rng = s.rng*6364136223846793005 + 1442695040888963407
	l, r := split(s.root, k)
	s.root = merge(merge(l, &treapNode{k: k, prio: s.rng >> 1}), r)
	s.size++
}

func (s *leafSet) remove(k leafKey) {
	l, r := split(s.root, k)
	// r's minimum is k when k is present.
	if r != nil {
		var removed bool
		r, removed = removeMin(r, k)
		if removed {
			s.size--
		}
	}
	s.root = merge(l, r)
}

func removeMin(t *treapNode, k leafKey) (*treapNode, bool) {
	if t.left != nil {
		var ok bool
		t.left, ok = removeMin(t.left, k)
		return t, ok
	}
	if t.k == k {
		return t.right, true
	}
	return t, false
}

func (s *leafSet) first() (leafKey, bool) {
	t := s.root
	if t == nil {
		return leafKey{}, false
	}
	for t.left != nil {
		t = t.left
	}
	return t.k, true
}

func (s *leafSet) ascend(f func(leafKey) bool) {
	var walk func(t *treapNode) bool
	walk = func(t *treapNode) bool {
		if t == nil {
			return true
		}
		return walk(t.left) && f(t.k) && walk(t.right)
	}
	walk(s.root)
}
