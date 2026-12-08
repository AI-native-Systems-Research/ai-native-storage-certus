package certusblis

import (
	"container/heap"
	"math"
)

// timer is one pending item: a due instant and what runs then. Items due at one instant run
// in the order they were armed (seq), so the order never depends on anything but the calls.
type timer struct {
	at        Time
	seq       uint64
	fn        func()
	cancelled bool
	index     int
}

type timerHeap []*timer

func (h timerHeap) Len() int { return len(h) }
func (h timerHeap) Less(i, j int) bool {
	if h[i].at != h[j].at {
		return h[i].at < h[j].at
	}
	return h[i].seq < h[j].seq
}
func (h timerHeap) Swap(i, j int) { h[i], h[j] = h[j], h[i]; h[i].index = i; h[j].index = j }
func (h *timerHeap) Push(x any)   { t := x.(*timer); t.index = len(*h); *h = append(*h, t) }
func (h *timerHeap) Pop() any     { old := *h; t := old[len(old)-1]; *h = old[:len(old)-1]; return t }
func (h timerHeap) top() *timer   { return h[0] }
func (t *timer) cancel()          { t.cancelled = true }
func (t *timer) live() bool       { return t != nil && !t.cancelled }
func usCeil(us float64) Time      { return Time(math.Ceil(us - 1e-9)) }
func maxTime(a, b Time) Time      { return max(a, b) }
func divCeil(a, b int64) int64    { return (a + b - 1) / b }
func bytesUs(b int64, bps float64) float64 {
	if b <= 0 {
		return 0
	}
	return float64(b) / bps * 1e6
}

// at arms fn at instant t. An instant not after now runs within the current call (see
// runDue), so a store never answers NextWake with now or earlier.
func (s *store) at(t Time, fn func()) *timer {
	s.seq++
	tm := &timer{at: t, seq: s.seq, fn: fn}
	heap.Push(&s.timers, tm)
	return tm
}

// after arms fn d microseconds after now.
func (s *store) after(d Time, fn func()) *timer { return s.at(s.now+d, fn) }

// runDue runs every live item due at or before now, including items armed while running.
func (s *store) runDue() {
	for s.timers.Len() > 0 {
		t := s.timers.top()
		if t.cancelled {
			heap.Pop(&s.timers)
			continue
		}
		if t.at > s.now {
			return
		}
		heap.Pop(&s.timers)
		t.cancelled = true // fired: no longer live
		t.fn()
	}
}

func (s *store) nextWake() (Time, bool) {
	for s.timers.Len() > 0 {
		t := s.timers.top()
		if t.cancelled {
			heap.Pop(&s.timers)
			continue
		}
		return t.at, true
	}
	return 0, false
}
