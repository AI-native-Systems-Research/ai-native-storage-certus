package policy

// The differential test: seeded random operation sequences run through each Go port and
// through its Rust crate (difftest/, a standalone binary over the real crates), and every op's
// result must print the same line on both sides. Run it with the plugin's suite; it builds
// the binary once with `cargo build --release` (a few seconds when warm) and skips when cargo
// is not on PATH.

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"math/rand"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

var difftestBin struct {
	once sync.Once
	path string
	err  error
}

// rustDriver builds difftest/ once per test binary and returns its executable.
func rustDriver(t *testing.T) string {
	t.Helper()
	if _, err := exec.LookPath("cargo"); err != nil {
		t.Skip("cargo not on PATH: skipping the differential test against the Rust policy crates")
	}
	difftestBin.once.Do(func() {
		manifest, err := filepath.Abs(filepath.Join("difftest", "Cargo.toml"))
		if err != nil {
			difftestBin.err = err
			return
		}
		cmd := exec.Command("cargo", "build", "--release", "--manifest-path", manifest)
		var out bytes.Buffer
		cmd.Stdout, cmd.Stderr = &out, &out
		if err := cmd.Run(); err != nil {
			difftestBin.err = fmt.Errorf("cargo build: %v\n%s", err, out.String())
			return
		}
		difftestBin.path = filepath.Join(filepath.Dir(manifest), "target", "release", "certus-blis-policy-difftest")
	})
	if difftestBin.err != nil {
		t.Fatal(difftestBin.err)
	}
	return difftestBin.path
}

// dtOp is one op as the Rust driver reads it (see difftest/src/main.rs).
type dtOp map[string]any

func hRef(h Handle) [2]uint32 { return [2]uint32{uint32(h.Pool), h.Index} }

func errLine(err error) string {
	switch e := err.(type) {
	case nil:
		return `{"ok":true}`
	case ErrInvalidPool:
		return fmt.Sprintf(`{"err":"InvalidPool(%d)"}`, e.Pool)
	case ErrInvalidHandle:
		return `{"err":"InvalidHandle"}`
	}
	return fmt.Sprintf(`{"err":%q}`, err.Error())
}

// live reports whether h names an active node of p (white-box: the generator uses it to pick
// mostly valid handles and to find live keys to re-track).
func live(p EvictionPolicy, h Handle) (CacheKey, bool) {
	switch q := p.(type) {
	case *LRU:
		if int(h.Pool) < len(q.pools) {
			l := q.pools[h.Pool]
			if int(h.Index) < len(l.nodes) && l.nodes[h.Index].active {
				return l.nodes[h.Index].key, true
			}
		}
	case *Optimized:
		if int(h.Pool) < len(q.pools) {
			l := q.pools[h.Pool].lru
			if int(h.Index) < len(l.nodes) && l.nodes[h.Index].active {
				return l.nodes[h.Index].key, true
			}
		}
	case *SessionLists:
		if int(h.Pool) < len(q.pools) && q.pools[h.Pool].isActive(h.Index) {
			return q.pools[h.Pool].nodes[h.Index].key, true
		}
	}
	return 0, false
}

// halvesNext reports whether the next track on pool halves the optimized sketch, reading the
// port's state as the crate's track does (lib.rs:159-163).
func halvesNext(q *Optimized, pool PoolID) bool {
	op := q.pools[pool]
	m := max(op.maxLen, op.lru.len)
	return m > 0 && (op.accessCount+1)%(uint64(m)*10) == 0
}

func splitmix(x uint64) uint64 {
	x += 0x9E3779B97F4A7C15
	x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9
	x = (x ^ (x >> 27)) * 0x94D049BB133111EB
	return x ^ (x >> 31)
}

type genStats struct {
	counts   map[string]int
	halvings int
}

// generate builds a sequence of n ops for the named policy, runs it through the Go port as it
// goes, and returns the ops and the port's result lines. target is the pool size the
// generator steers towards; keys are drawn with a heavy-tailed skew over a space of
// 3 × target keys, so some keys are hot enough to pass optimized's admission gate.
func generate(name string, seed int64, n, target int) ([]dtOp, []string, genStats) {
	rng := rand.New(rand.NewSource(seed))
	p, err := New(name)
	if err != nil {
		panic(err)
	}
	st := genStats{counts: map[string]int{}}
	var ops []dtOp
	var lines []string
	issued := map[PoolID][]Handle{} // handles usable on this pool (all of them, stale included)
	pools := 0
	keyspace := 3 * target
	key := func() CacheKey {
		switch rng.Intn(50) {
		case 0:
			return 0
		case 1:
			return ^CacheKey(0)
		case 2:
			return CacheKey(rng.Intn(16)) // small raw keys: the sketch's columns collide
		}
		// heavy-tailed rank: low ranks hot.
		r := int(float64(keyspace) * rng.Float64() * rng.Float64() * rng.Float64())
		return splitmix(uint64(r) + uint64(seed)<<32)
	}
	pool := func() PoolID {
		if rng.Intn(40) == 0 {
			return PoolID(pools + rng.Intn(3)) // invalid
		}
		return PoolID(rng.Intn(pools))
	}
	handle := func(pl PoolID, wantLive bool) Handle {
		hs := issued[pl]
		if len(hs) == 0 || rng.Intn(60) == 0 {
			return Handle{Pool: PoolID(pools + rng.Intn(3)), Index: uint32(rng.Intn(4))}
		}
		for range 8 {
			h := hs[rng.Intn(len(hs))]
			if _, ok := live(p, h); ok == wantLive {
				return h
			}
		}
		return hs[rng.Intn(len(hs))]
	}
	emit := func(op dtOp, line string) {
		st.counts[op["op"].(string)]++
		ops = append(ops, op)
		lines = append(lines, line)
	}
	createPool := func() {
		emit(dtOp{"op": "create_pool"}, fmt.Sprintf(`{"pool":%d}`, p.CreatePool()))
		pools++
	}
	createPool()
	for len(ops) < n {
		pl := PoolID(rng.Intn(pools))
		size := p.Len(pl)
		r := rng.Intn(1000)
		switch {
		case r < 3 && pools < 4:
			createPool()
		case r < 5:
			p.ClearPool(pl)
			if name == "lru" {
				// eviction-policy-lru's list does not range-check a handle (the optimized
				// one does, FR-012), so a handle issued before clear_pool panics the crate
				// once it names a slot past the new end. Never replay one there.
				issued[pl] = nil
			}
			emit(dtOp{"op": "clear_pool", "pool": pl}, `{"ok":true}`)
		case r < 460 && (size < target || rng.Intn(4) == 0):
			if rng.Intn(60) == 0 {
				pl = pool()
			}
			k := key()
			if rng.Intn(10) == 0 { // re-track a live key
				if lk, ok := live(p, handle(pl, true)); ok {
					k = lk
				}
			}
			sess := SessionID(0)
			if rng.Intn(3) != 0 {
				sess = SessionID(rng.Intn(6))
			}
			if q, ok := p.(*Optimized); ok && int(pl) < pools && halvesNext(q, pl) {
				st.halvings++
			}
			h, err := p.Track(pl, k, BlockSemantics{SessionID: sess})
			line := errLine(err)
			if err == nil {
				line = fmt.Sprintf(`{"handle":[%d,%d]}`, h.Pool, h.Index)
				issued[pl] = append(issued[pl], h)
			}
			emit(dtOp{"op": "track", "pool": pl, "key": k, "session": sess}, line)
		case r < 650:
			h := handle(pl, rng.Intn(5) != 0)
			emit(dtOp{"op": "touch", "h": hRef(h)}, errLine(p.Touch(h)))
		case r < 720:
			hs := make([]Handle, rng.Intn(7))
			refs := make([][2]uint32, len(hs))
			for i := range hs {
				hp := pl
				if rng.Intn(4) == 0 {
					hp = PoolID(rng.Intn(pools))
				}
				hs[i] = handle(hp, rng.Intn(6) != 0)
				refs[i] = hRef(hs[i])
			}
			emit(dtOp{"op": "batch_touch", "hs": refs}, errLine(p.BatchTouch(hs)))
		case r < 800:
			h := handle(pl, rng.Intn(6) != 0)
			emit(dtOp{"op": "remove", "h": hRef(h)}, errLine(p.Remove(h)))
		case r < 900:
			if rng.Intn(30) == 0 {
				pl = pool()
			}
			line := `{"victim":null}`
			if k, ok := p.IdentifyNextToEvict(pl); ok {
				line = fmt.Sprintf(`{"victim":%d}`, k)
			}
			emit(dtOp{"op": "next_to_evict", "pool": pl}, line)
		case r < 960:
			if rng.Intn(30) == 0 {
				pl = pool()
			}
			c := rng.Intn(10)
			keys := p.EvictionCandidates(pl, c)
			s := make([]string, len(keys))
			for i, k := range keys {
				s[i] = fmt.Sprint(k)
			}
			emit(dtOp{"op": "candidates", "pool": pl, "n": c}, `{"keys":[`+strings.Join(s, ",")+`]}`)
		default:
			if rng.Intn(30) == 0 {
				pl = pool()
			}
			emit(dtOp{"op": "len", "pool": pl}, fmt.Sprintf(`{"len":%d}`, p.Len(pl)))
		}
	}
	return ops, lines, st
}

func TestDifferentialAgainstRustCrates(t *testing.T) {
	bin := rustDriver(t)
	cases := []struct{ n, target int }{{300, 8}, {3000, 40}, {30000, 120}}
	seeds := []int64{1, 2, 3, 4, 5}
	for _, name := range []string{"lru", "optimized", "session-lists"} {
		total := genStats{counts: map[string]int{}}
		for _, c := range cases {
			for _, seed := range seeds {
				ops, goLines, st := generate(name, seed, c.n, c.target)
				for k, v := range st.counts {
					total.counts[k] += v
				}
				total.halvings += st.halvings
				in, err := json.Marshal(map[string]any{"policy": name, "ops": ops})
				if err != nil {
					t.Fatal(err)
				}
				cmd := exec.Command(bin)
				cmd.Stdin = bytes.NewReader(in)
				cmd.Stderr = os.Stderr
				out, err := cmd.Output()
				if err != nil {
					t.Fatalf("%s seed %d n %d: rust driver: %v", name, seed, c.n, err)
				}
				sc := bufio.NewScanner(bytes.NewReader(out))
				sc.Buffer(nil, 1<<20)
				i := 0
				for ; sc.Scan(); i++ {
					if i >= len(goLines) {
						t.Fatalf("%s seed %d n %d: rust printed more lines than ops", name, seed, c.n)
					}
					if got := sc.Text(); got != goLines[i] {
						opj, _ := json.Marshal(ops[i])
						t.Fatalf("%s seed %d n %d: op %d %s: rust %s, go %s", name, seed, c.n, i, opj, got, goLines[i])
					}
				}
				if i != len(goLines) {
					t.Fatalf("%s seed %d n %d: rust printed %d lines for %d ops", name, seed, c.n, i, len(goLines))
				}
			}
		}
		t.Logf("%s: ops %v, sketch halvings %d", name, total.counts, total.halvings)
		for _, op := range []string{"create_pool", "track", "touch", "batch_touch", "remove", "next_to_evict", "candidates", "len", "clear_pool"} {
			if total.counts[op] == 0 {
				t.Errorf("%s: op %s never generated", name, op)
			}
		}
		if name == "optimized" && total.halvings < 10 {
			t.Errorf("optimized: only %d sketch halvings; the sequences do not exercise aging", total.halvings)
		}
	}
}
