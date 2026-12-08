package certusblis

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"sort"

	"gopkg.in/yaml.v3"
)

// Options is the plugin's YAML options block. Unknown fields are refused. A numeric field
// left out takes its default (defaults.go); a pointer field distinguishes "unset" from an
// explicit zero.
//
//	drives: {read_bytes_per_second: ..., ...}   # optional: every socket's drives unless it says otherwise
//	host:                       # the layout of every site's node
//	  nic_socket: 0
//	  sockets:
//	    - gpus: [0, 1]
//	      memory_tier_bytes: 8589934592
//	      channels: 16
//	      drives: {count: 4, capacity_bytes: ..., read_bytes_per_second: ..., ...}
//	nodes:                      # optional per-node overrides, by the site's node number
//	  "3": {sockets: [...]}
//	policy: lru
//	timing: {control_rtt_us: 15, load: {per_key_us: 5.59, ...}, store: {...}}
//	store: {backpressure_ms: 5000, backpressure_poll_ms: 20, max_eviction_attempts: 2048}
//	disk_evictor: {interval_s: 5, threshold: 0.9, low_watermark: 0.8, batch_size: 64}
//	checkpoint_interval_s: 30
//	event_tier: STORAGE
type Options struct {
	// Drives is the drive model every socket of every node starts from: a field a socket's own
	// drives block states replaces it for that socket, and a field neither states takes its
	// default. Certus reads a socket's drives from that socket only, so one machine's alike drives
	// are stated once here and a socket or node that differs states only what differs.
	Drives DriveOptions        `yaml:"drives"`
	Host   HostOptions         `yaml:"host"`
	Nodes  map[int]HostOptions `yaml:"nodes"`
	// Policy is the replacement policy behind both pools: "lru" (the default, deployed),
	// "optimized" or "session-lists" (package policy). The model, as the server today, tracks
	// every block in session 0, so session-lists evicts newest-first.
	Policy              string               `yaml:"policy"`
	Timing              TimingOptions        `yaml:"timing"`
	Store               StoreOptions         `yaml:"store"`
	DiskEvictor         DiskEvictorOptions   `yaml:"disk_evictor"`
	MemoryEvictor       MemoryEvictorOptions `yaml:"memory_tier_evictor"`
	CheckpointIntervalS int                  `yaml:"checkpoint_interval_s"`
	EventTier           string               `yaml:"event_tier"`
	// Provenance states where the deployment's own values come from, by option path (for example
	// "drives.read_bytes_per_second"): the manifest records a value the deployment set with this
	// provenance and source, or as a placeholder when none is stated.
	Provenance map[string]ProvenanceNote `yaml:"provenance"`
}

// ProvenanceNote is one option value's provenance: measured, fitted or placeholder, and the source
// that states it (for a measurement, the hardware and the method).
type ProvenanceNote struct {
	Provenance string `yaml:"provenance"`
	Source     string `yaml:"source"`
}

// HostOptions is one node's socket layout.
type HostOptions struct {
	// NICSocket is the socket the node's NIC sits on. Only remote transfer (v2) reads it.
	NICSocket int             `yaml:"nic_socket"`
	Sockets   []SocketOptions `yaml:"sockets"`
}

// SocketOptions is one NUMA socket: its GPUs and, if it runs one, its Certus instance.
type SocketOptions struct {
	GPUs []int `yaml:"gpus"`
	// MemoryTierBytes is the instance's --memory-tier-size; 0 means the default. A socket with
	// no store says so with NoStore.
	MemoryTierBytes int64        `yaml:"memory_tier_bytes"`
	NoStore         bool         `yaml:"no_store"`
	Channels        int          `yaml:"channels"`
	Drives          DriveOptions `yaml:"drives"`
}

// DriveOptions is an instance's data drives, all alike. A zero (or, for a pointer, unset) field
// is unstated.
type DriveOptions struct {
	Count              *int     `yaml:"count"` // default 4, the arms' layout
	CapacityBytes      int64    `yaml:"capacity_bytes"`
	ReadBytesPerSecond float64  `yaml:"read_bytes_per_second"`
	WriteBytesPerSec   float64  `yaml:"write_bytes_per_second"`
	ReadOpLatencyUs    *float64 `yaml:"read_op_latency_us"`
	WriteOpLatencyUs   *float64 `yaml:"write_op_latency_us"`
	MaxTransferBytes   int64    `yaml:"max_transfer_bytes"`
	ReadChunkBytes     int64    `yaml:"read_chunk_bytes"`
	ReadQueueDepth     int      `yaml:"read_queue_depth"`
}

// CopyOptions prices one direction of DRAM <-> GPU copies: a device-phase cost per key and per
// contiguous piece, then the bytes as a flow on the GPU's host link.
type CopyOptions struct {
	PerKeyUs     *float64 `yaml:"per_key_us"`
	PerPieceUs   *float64 `yaml:"per_piece_us"`
	PiecesPerKey int      `yaml:"pieces_per_key"`
}

// TimingOptions holds the timing parameters that are not per drive.
type TimingOptions struct {
	ControlRTTUs *float64 `yaml:"control_rtt_us"`
	// LookupCacheTTLUs is the connector's CERTUS_LOOKUP_CACHE_TTL_US; 0 disables the cache.
	LookupCacheTTLUs *int         `yaml:"lookup_cache_ttl_us"`
	Load             CopyOptions  `yaml:"load"`
	Store            CopyOptions  `yaml:"store"`
	Fetch            FetchOptions `yaml:"fetch"`
}

// FetchOptions are the remote fetch's settings (design section 8). A zero field takes its
// default; budget_ms 0 cannot be stated, as the connector's 0 disables fetching: set
// disabled instead.
type FetchOptions struct {
	Disabled       bool     `yaml:"disabled"`
	BudgetMs       int      `yaml:"budget_ms"`
	BudgetUsPerKey *float64 `yaml:"budget_us_per_block"`
	WindowBytes    int64    `yaml:"window_bytes"`
	InflightBytes  int64    `yaml:"inflight_bytes"`
	MaxKeys        int      `yaml:"max_keys"`
	MsgEntries     int      `yaml:"message_entries"`
	MsgCredits     int      `yaml:"message_credits"`
	SendCredits    int      `yaml:"send_credits"`
	Readers        int      `yaml:"readers"`
	BounceBytes    int64    `yaml:"bounce_bytes"`
	PerKeyUs       *float64 `yaml:"per_key_us"`
	OneWayUs       *float64 `yaml:"one_way_us"`
	FarSocketUs    *float64 `yaml:"far_socket_us"`
	QPBytesPerSec  float64  `yaml:"qp_bytes_per_second"`
	MarkTTLs       int      `yaml:"mark_ttl_s"`
}

// StoreOptions are the store path's server flags.
type StoreOptions struct {
	BackpressureMs      *int `yaml:"backpressure_ms"`
	BackpressurePollMs  int  `yaml:"backpressure_poll_ms"`
	MaxEvictionAttempts int  `yaml:"max_eviction_attempts"`
}

// DiskEvictorOptions are the background disk evictor's settings.
type DiskEvictorOptions struct {
	IntervalS    int      `yaml:"interval_s"`
	Threshold    *float64 `yaml:"threshold"` // 0 disables it, as in the server
	LowWatermark *float64 `yaml:"low_watermark"`
	BatchSize    int      `yaml:"batch_size"`
}

// MemoryEvictorOptions are the background memory-tier evictor's flags
// (--memory-tier-eviction-threshold and the dispatcher's defaults for the rest,
// interfaces/src/idispatcher.rs:121-124). A threshold of 0, the default, turns it off.
type MemoryEvictorOptions struct {
	Threshold    float64  `yaml:"threshold"`
	LowWatermark *float64 `yaml:"low_watermark"`
	BatchSize    int      `yaml:"batch_size"`
	IntervalS    int      `yaml:"interval_s"`
}

// params is the resolved, validated configuration: every default applied.
type params struct {
	policy        string
	controlRTT    float64 // us
	lookupTTL     Time
	load, store   copyParams
	backpressure  Time // us
	bpPoll        Time // us
	maxEvictAtt   int
	evictInterval Time
	evictThresh   float64
	evictLow      float64
	evictBatch    int
	checkpoint    Time
	eventTier     string
	fetch         fetchParams
	demoter       demoterParams
}

type demoterParams struct {
	threshold, lowWater float64
	batch               int
	interval            Time
}

type fetchParams struct {
	enabled                 bool
	budget                  Time
	budgetPerKey            float64 // us
	window, inflight        int64
	maxKeys                 int
	msgEntries, msgCredits  int
	sendCredits, readers    int
	bounce                  int64
	perKey, oneWay, farSock float64 // us
	markTTL                 Time
	qpBps                   float64
}

type copyParams struct {
	perKey, perPiece float64 // us
	pieces           int
}

type socketParams struct {
	gpus      []int
	store     bool
	memBytes  int64
	channels  int
	drives    int
	drive     driveParams
	socketIdx int
}

type driveParams struct {
	capacity          int64
	readBps, writeBps float64
	readLat, writeLat float64 // us
	maxTransfer       int64
	readChunk         int64
	readQD            int
}

func decodeOptions(raw []byte) (Options, error) {
	var o Options
	if len(bytes.TrimSpace(raw)) == 0 {
		return o, errors.New("certus: options are required (at least host.sockets)")
	}
	dec := yaml.NewDecoder(bytes.NewReader(raw))
	dec.KnownFields(true)
	if err := dec.Decode(&o); err != nil {
		return o, fmt.Errorf("certus: options: %w", err)
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return o, errors.New("certus: options: more than one YAML document")
	}
	return o, nil
}

func fdef(p *float64, d float64) float64 {
	if p == nil {
		return d
	}
	return *p
}

func i64def(v, d int64) int64 {
	if v == 0 {
		return d
	}
	return v
}

func idef(v, d int) int {
	if v == 0 {
		return d
	}
	return v
}

func ms(v int) Time { return Time(v) * 1000 }

func (o Options) params() (params, error) {
	p := params{
		policy:        o.Policy,
		controlRTT:    fdef(o.Timing.ControlRTTUs, DefaultControlRTTUs),
		load:          copyOpts(o.Timing.Load, DefaultLoadPerKeyUs),
		store:         copyOpts(o.Timing.Store, DefaultStorePerKeyUs),
		bpPoll:        ms(idef(o.Store.BackpressurePollMs, DefaultStoreBackpressurePollMs)),
		maxEvictAtt:   idef(o.Store.MaxEvictionAttempts, DefaultMaxEvictionAttempts),
		evictInterval: ms(1000 * idef(o.DiskEvictor.IntervalS, DefaultSSDEvictionIntervalS)),
		evictThresh:   fdef(o.DiskEvictor.Threshold, DefaultSSDEvictionThreshold),
		evictLow:      fdef(o.DiskEvictor.LowWatermark, DefaultSSDEvictionLowWater),
		evictBatch:    idef(o.DiskEvictor.BatchSize, DefaultSSDEvictionBatchSize),
		checkpoint:    ms(1000 * idef(o.CheckpointIntervalS, DefaultCheckpointIntervalS)),
		eventTier:     o.EventTier,
	}
	m := o.MemoryEvictor
	p.demoter = demoterParams{
		threshold: m.Threshold,
		lowWater:  fdef(m.LowWatermark, DefaultMemoryEvictorLowWater),
		batch:     idef(m.BatchSize, DefaultMemoryEvictorBatch),
		interval:  ms(1000 * idef(m.IntervalS, DefaultMemoryEvictorIntervalS)),
	}
	if d := p.demoter; d.threshold < 0 || d.threshold > 1 || d.lowWater < 0 || d.batch <= 0 || d.interval <= 0 {
		return p, errors.New("certus: memory_tier_evictor: threshold in [0, 1], low_watermark >= 0, batch and interval positive")
	}
	f := o.Timing.Fetch
	p.fetch = fetchParams{
		enabled:      !f.Disabled,
		budget:       ms(idef(f.BudgetMs, DefaultFetchBudgetMs)),
		budgetPerKey: fdef(f.BudgetUsPerKey, DefaultFetchBudgetUsPerBlock),
		window:       i64def(f.WindowBytes, DefaultFetchWindowBytes),
		inflight:     i64def(f.InflightBytes, DefaultFetchInflightBytes),
		maxKeys:      idef(f.MaxKeys, DefaultFetchMaxKeys),
		msgEntries:   idef(f.MsgEntries, DefaultFetchMsgEntries),
		msgCredits:   idef(f.MsgCredits, DefaultFetchMsgCredits),
		sendCredits:  idef(f.SendCredits, DefaultFetchSendCredits),
		readers:      idef(f.Readers, DefaultFetchReaders),
		bounce:       i64def(f.BounceBytes, DefaultFetchBounceBytes),
		perKey:       fdef(f.PerKeyUs, DefaultFetchPerKeyUs),
		oneWay:       fdef(f.OneWayUs, DefaultFetchOneWayUs),
		farSock:      fdef(f.FarSocketUs, DefaultFetchFarSocketUs),
		markTTL:      ms(1000 * idef(f.MarkTTLs, DefaultFetchMarkTTLs)),
		qpBps:        f.QPBytesPerSec,
	}
	if p.fetch.qpBps == 0 {
		p.fetch.qpBps = DefaultFetchQPBps
	}
	if fp := p.fetch; fp.budget < 0 || fp.budgetPerKey < 0 || fp.window <= 0 || fp.inflight <= 0 || fp.maxKeys <= 0 ||
		fp.msgEntries <= 0 || fp.msgCredits <= 0 || fp.sendCredits <= 0 || fp.readers <= 0 || fp.bounce <= 0 ||
		fp.perKey < 0 || fp.oneWay < 0 || fp.farSock < 0 || fp.markTTL <= 0 || fp.qpBps <= 0 {
		return p, errors.New("certus: timing.fetch: sizes, counts and the mark TTL must be positive, costs non-negative")
	}
	if p.policy == "" {
		p.policy = "lru"
	}
	if p.eventTier == "" {
		p.eventTier = DefaultEventTier
	}
	bp := DefaultStoreBackpressureMs
	if o.Store.BackpressureMs != nil {
		bp = *o.Store.BackpressureMs
	}
	p.backpressure = ms(bp)
	p.lookupTTL = DefaultLookupCacheTTLUs
	if o.Timing.LookupCacheTTLUs != nil {
		p.lookupTTL = Time(max(0, *o.Timing.LookupCacheTTLUs))
	}
	switch {
	case p.controlRTT < 0:
		return p, errors.New("certus: timing.control_rtt_us is negative")
	case p.load.perKey < 0 || p.load.perPiece < 0 || p.load.pieces < 1 ||
		p.store.perKey < 0 || p.store.perPiece < 0 || p.store.pieces < 1:
		return p, errors.New("certus: timing.load/store: costs must be non-negative and pieces_per_key at least 1")
	case bp < 0 || p.bpPoll <= 0 || p.maxEvictAtt <= 0:
		return p, errors.New("certus: store: backpressure_ms must be >= 0, poll and max_eviction_attempts > 0")
	case p.evictInterval <= 0 || p.evictBatch <= 0 || p.checkpoint <= 0:
		return p, errors.New("certus: disk_evictor interval/batch_size and checkpoint_interval_s must be positive")
	case p.evictThresh < 0 || p.evictLow < 0:
		return p, errors.New("certus: disk_evictor threshold/low_watermark must be >= 0")
	}
	return p, nil
}

func copyOpts(c CopyOptions, perKey float64) copyParams {
	return copyParams{
		perKey:   fdef(c.PerKeyUs, perKey),
		perPiece: fdef(c.PerPieceUs, DefaultPerPieceUs),
		pieces:   idef(c.PiecesPerKey, DefaultPiecesPerKey),
	}
}

// hostFor returns the resolved socket layout of one node.
func (o Options) hostFor(node int) ([]socketParams, error) {
	h := o.Host
	if n, ok := o.Nodes[node]; ok {
		h = n
	}
	if len(h.Sockets) == 0 {
		return nil, fmt.Errorf("certus: node %d: no sockets in the options", node)
	}
	if h.NICSocket < 0 || h.NICSocket >= len(h.Sockets) {
		return nil, fmt.Errorf("certus: node %d: nic_socket %d is not a socket", node, h.NICSocket)
	}
	seen := map[int]int{}
	var out []socketParams
	for i, s := range h.Sockets {
		if len(s.GPUs) == 0 {
			return nil, fmt.Errorf("certus: node %d socket %d: no gpus", node, i)
		}
		for _, g := range s.GPUs {
			if g < 0 {
				return nil, fmt.Errorf("certus: node %d socket %d: gpu %d", node, i, g)
			}
			if j, dup := seen[g]; dup {
				return nil, fmt.Errorf("certus: node %d: gpu %d on sockets %d and %d", node, g, j, i)
			}
			seen[g] = i
		}
		d := s.Drives.over(o.Drives)
		sp := socketParams{
			gpus:      append([]int(nil), s.GPUs...),
			store:     !s.NoStore,
			memBytes:  s.MemoryTierBytes,
			channels:  idef(s.Channels, DefaultChannels),
			drives:    4,
			socketIdx: i,
			drive: driveParams{
				capacity:    d.CapacityBytes,
				readBps:     d.ReadBytesPerSecond,
				writeBps:    d.WriteBytesPerSec,
				readLat:     fdef(d.ReadOpLatencyUs, DefaultDriveReadOpLatencyUs),
				writeLat:    fdef(d.WriteOpLatencyUs, DefaultDriveWriteOpLatUs),
				maxTransfer: d.MaxTransferBytes,
				readChunk:   d.ReadChunkBytes,
				readQD:      idef(d.ReadQueueDepth, DefaultReadQueueDepth),
			},
		}
		if d.Count != nil {
			sp.drives = *d.Count
		}
		if sp.memBytes == 0 {
			sp.memBytes = DefaultMemoryTierBytes
		}
		if sp.drive.capacity == 0 {
			sp.drive.capacity = DefaultDriveCapacityBytes
		}
		if sp.drive.readBps == 0 {
			sp.drive.readBps = DefaultDriveReadBytesPerS
		}
		if sp.drive.writeBps == 0 {
			sp.drive.writeBps = DefaultDriveWriteBytesPerS
		}
		if sp.drive.maxTransfer == 0 {
			sp.drive.maxTransfer = DefaultDriveMaxTransfer
		}
		if sp.drive.readChunk == 0 {
			sp.drive.readChunk = DefaultReadChunkBytes
		}
		switch {
		case sp.memBytes < 0 || sp.channels < 0 || sp.drives < 0:
			return nil, fmt.Errorf("certus: node %d socket %d: negative size, channels or drive count", node, i)
		case sp.drive.capacity < 0 || sp.drive.readBps < 0 || sp.drive.writeBps < 0 ||
			sp.drive.readLat < 0 || sp.drive.writeLat < 0 || sp.drive.maxTransfer < 0 ||
			sp.drive.readChunk < 0 || sp.drive.readQD < 0:
			return nil, fmt.Errorf("certus: node %d socket %d: drive parameters must be positive", node, i)
		}
		out = append(out, sp)
	}
	return out, nil
}

// over returns d with each field it leaves unstated taken from base.
func (d DriveOptions) over(base DriveOptions) DriveOptions {
	if d.Count == nil {
		d.Count = base.Count
	}
	if d.CapacityBytes == 0 {
		d.CapacityBytes = base.CapacityBytes
	}
	if d.ReadBytesPerSecond == 0 {
		d.ReadBytesPerSecond = base.ReadBytesPerSecond
	}
	if d.WriteBytesPerSec == 0 {
		d.WriteBytesPerSec = base.WriteBytesPerSec
	}
	if d.ReadOpLatencyUs == nil {
		d.ReadOpLatencyUs = base.ReadOpLatencyUs
	}
	if d.WriteOpLatencyUs == nil {
		d.WriteOpLatencyUs = base.WriteOpLatencyUs
	}
	if d.MaxTransferBytes == 0 {
		d.MaxTransferBytes = base.MaxTransferBytes
	}
	if d.ReadChunkBytes == 0 {
		d.ReadChunkBytes = base.ReadChunkBytes
	}
	if d.ReadQueueDepth == 0 {
		d.ReadQueueDepth = base.ReadQueueDepth
	}
	return d
}

// nodeOverrides returns the override keys in order, so validation reports deterministically.
func (o Options) nodeOverrides() []int {
	var ks []int
	for k := range o.Nodes {
		ks = append(ks, k)
	}
	sort.Ints(ks)
	return ks
}
