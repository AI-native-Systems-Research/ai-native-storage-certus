package certusblis

// Every default the model uses, in one place, with where it comes from. "code" means the
// value is the deployed server's (file:line in this repository); "measured" means a number
// from the test cluster cited by design/certus-blis-plugin.md section 7; "UNCALIBRATED" means
// a placeholder that has not been measured and must be calibrated before a result is quoted.
const (
	// --- topology ---

	// DefaultChannels: --channels as the arms' manifests set it (design section 2). The binary's
	// own default is 8 (apps/certus-server-yaml/src/main.rs:149).
	DefaultChannels = 16
	// DefaultMemoryTierBytes: --memory-tier-size 8 GiB in the arms' manifest
	// (benchmarks/llm-d-kv-offload-arms/certus-server-numa-fc2a2b80-8G.yaml:192).
	DefaultMemoryTierBytes int64 = 8 << 30
	// DefaultMemoryTierUnit: the memory-tier allocator's 4 KiB unit
	// (components/memory-tier/src/allocator.rs); a slot occupies whole units.
	DefaultMemoryTierUnit int64 = 4096

	// --- store path (code) ---

	// DefaultStoreBackpressureMs: --store-backpressure-ms (main.rs:194), one budget per RESERVE
	// batch (lib/shmq-dispatcher/src/translate.rs:880).
	DefaultStoreBackpressureMs = 5000
	// DefaultStoreBackpressurePollMs: the reserve retry sleep (dispatcher lib.rs:3948, POLL).
	DefaultStoreBackpressurePollMs = 20
	// DefaultMaxEvictionAttempts: --max-eviction-attempts (main.rs:188).
	DefaultMaxEvictionAttempts = 2048
	// EvictScanStep and EvictScanMax: the widening DRAM eviction scan (dispatcher lib.rs:463-467).
	EvictScanStep = 4
	EvictScanMax  = 1024

	// --- disk tier (code) ---

	// DefaultSSDEvictionIntervalS, ...Threshold, ...LowWatermark, ...BatchSize: the disk
	// evictor's DispatcherConfig defaults (components/interfaces/src/idispatcher.rs:110-113).
	DefaultSSDEvictionIntervalS       = 5
	DefaultSSDEvictionThreshold       = 0.9
	DefaultSSDEvictionLowWater        = 0.8
	DefaultSSDEvictionBatchSize       = 64
	DefaultCheckpointIntervalS        = 30 // extent-manager automatic checkpoint (extent-manager/src/lib.rs:109)
	ExtentRegionCount                 = 16 // FormatParams::default().region_count (interfaces/src/iextent_manager.rs:87)
	ExtentSectorBytes           int64 = 4096
	ExtentMaxSlabBytes          int64 = 1 << 30 // FormatParams::default().slab_size
	// DefaultReadChunkBytes and DefaultReadQueueDepth: the cold-read scatter-gather
	// (dispatcher lib.rs:2788 chunk_size default 131072; lib.rs:2869 queue_depth 128).
	DefaultReadChunkBytes int64 = 131072
	DefaultReadQueueDepth       = 128

	// --- drives: UNCALIBRATED (design section 7: "to measure per drive") ---

	DefaultDriveCapacityBytes   int64   = 1 << 40 // UNCALIBRATED: data partition size per drive
	DefaultDriveReadBytesPerS   float64 = 3.0e9   // UNCALIBRATED
	DefaultDriveWriteBytesPerS  float64 = 2.0e9   // UNCALIBRATED
	DefaultDriveReadOpLatencyUs float64 = 90      // UNCALIBRATED: per read command
	DefaultDriveWriteOpLatUs    float64 = 30      // UNCALIBRATED: per write segment (QD 1)
	DefaultDriveMaxTransfer     int64   = 131072  // UNCALIBRATED: the drive's MDTS

	// --- control plane: UNCALIBRATED (design section 7: "to measure: the shmq round trip") ---

	// DefaultControlRTTUs is the round trip of one shm-queue request (CHECK excluded; see
	// README). A placeholder, not a measurement.
	DefaultControlRTTUs float64 = 15
	// DefaultLookupCacheTTLUs: CERTUS_LOOKUP_CACHE_TTL_US default 1000 (manager.py:49).
	DefaultLookupCacheTTLUs = 1000

	// CommitGroupMax and CommitGroupKeysMax bound the connector's commit-group record
	// (_COMMIT_GROUP_MAX, _COMMIT_GROUP_KEYS_MAX, manager.py:206-207): keys a group, and keys
	// recorded in all.
	CommitGroupMax     = 64
	CommitGroupKeysMax = 1 << 18

	// --- DRAM <-> GPU copies ---

	// DefaultLoadPerKeyUs: measured, 5.59 us per key, local fetch (design section 7). The
	// 24.4 GB/s asymptote measured with it is a link rate, which the model takes from the
	// simulator's host link (Site.Host), not from its options.
	DefaultLoadPerKeyUs float64 = 5.59
	// DefaultPerPieceUs: derived from the A30 profile of design section 7: a 2.25 MiB block in
	// 36 pieces of 64 KiB copied at ~11 GB/s against ~22 GB/s contiguous costs
	// 2359296 B x (1/11e9 - 1/22e9) s/B = 107 us more, over 35 extra pieces = 3.06 us a piece.
	DefaultPerPieceUs float64 = 3.06
	// DefaultPiecesPerKey: 1 = a contiguous slot. The arms' model was 36 (LBHNC 36 x 64 KiB);
	// the right value depends on the engine's KV layout, which the contract does not carry.
	DefaultPiecesPerKey = 1
	// DefaultStorePerKeyUs: GPU -> DRAM per key. UNCALIBRATED ("to measure"); the load figure
	// is reused until the store direction is profiled.
	DefaultStorePerKeyUs float64 = 5.59

	// --- background memory-tier evictor (DRAM -> SSD demotion), off unless a threshold is set ---

	// The dispatcher's defaults (interfaces/src/idispatcher.rs:121-124): low watermark 0.70,
	// batch 64, a 2 s poll while below the threshold.
	DefaultMemoryEvictorLowWater  = 0.70
	DefaultMemoryEvictorBatch     = 64
	DefaultMemoryEvictorIntervalS = 2

	// --- remote fetch (FETCH, design section 8) ---

	// The connector's wait budget: CERTUS_FETCH_BUDGET_MS 500 from the request's first lookup
	// (manager.py:63-75), extended when the FETCH is sent by CERTUS_FETCH_BUDGET_US_PER_BLOCK
	// 2500 per per-rank key of the trimmed run (manager.py:78-95, 631).
	DefaultFetchBudgetMs         = 500
	DefaultFetchBudgetUsPerBlock = 2500.0
	// The requester's pacing (fetch.rs:47-55): a 128 MiB window per run, 1 GiB in flight across
	// runs, at most 65,536 keys per FETCH.
	DefaultFetchWindowBytes   int64 = 128 << 20
	DefaultFetchInflightBytes int64 = 1 << 30
	DefaultFetchMaxKeys             = 65536
	// The transfer endpoint (certus-transfer-endpoint): 340 entries per message
	// (message.rs:26-42), 4 message credits per connection, 8 send credits (in-flight writes),
	// 4 block readers, a 32 MiB bounce reserve capped at an eighth of the pool
	// (imemory_tier.rs:53-58).
	DefaultFetchMsgEntries        = 340
	DefaultFetchMsgCredits        = 4
	DefaultFetchSendCredits       = 8
	DefaultFetchReaders           = 4
	DefaultFetchBounceBytes int64 = 32 << 20
	// DefaultFetchPerKeyUs: measured, 6.52 us per key on the responder (design section 7).
	DefaultFetchPerKeyUs = 6.52
	// DefaultFetchOneWayUs: one message's one-way latency across the fabric, before its bytes.
	// A placeholder, not a measurement.
	DefaultFetchOneWayUs = 5.0
	// DefaultFetchFarSocketUs: added per window when the requester's instance is on the socket
	// away from the NIC: 226 against 100 us per fetch, measured (design section 7).
	DefaultFetchFarSocketUs = 126.0
	// DefaultFetchQPBps: one connection's RDMA queue pair. One QP carried 14.85 GB/s at 4 MiB,
	// and Certus reached 84% of it (12.5 GB/s; the 4M-gap measurement). A connection's writes
	// share this, beside the NICs' own rates, so one fetch cannot take a whole 200 Gb/s port.
	DefaultFetchQPBps = 12.5e9
	// DefaultFetchMarkTTLs: a fetched block's Fetched mark lasts 30 s (fetch.rs:417-441).
	DefaultFetchMarkTTLs = 30

	// DefaultEventTier is the medium the connector reports (CERTUS_EVENT_MEDIUM unset ->
	// "STORAGE"; certus-shmq-connector/certus_shmq_connector/compat.py:433).
	DefaultEventTier = "STORAGE"
)
