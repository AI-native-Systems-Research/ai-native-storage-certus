package certusblis

import (
	"strconv"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine"
)

// metrics renders the server's series (apps/certus-server-yaml/src/metrics.rs:150-450) for the
// paths the model covers, one sample each, labelled with the instance's node and socket. The
// fetch series are the requester's (metrics.rs:293-386); the responder exports none, as the
// server logs its TransferStats only at shutdown.
//
// certus_evictions_total counts eviction events (Demoted and Removed); the server counts them
// as TakeEvents drains them (translate.rs:1219), the model when they happen. The nvme byte
// counters are what a build with rw-telemetry would report; the deployed image reads zero.
func (s *store) metrics(now Time) engine.Metrics {
	labels := map[string]string{
		"node":   strconv.Itoa(s.site.Node.Node),
		"socket": strconv.Itoa(s.sp.socketIdx),
	}
	c := s.ctr
	used := s.usedSlots * s.slotAligned
	free := s.sp.memBytes - used
	fam := func(name string, kind engine.MetricKind, help string, v float64) engine.Family {
		l := make(map[string]string, len(labels))
		for k, x := range labels {
			l[k] = x
		}
		return engine.Family{Name: name, Kind: kind, Help: help, Samples: []engine.Sample{{Name: name, Labels: l, Value: v}}}
	}
	ctr := func(name, help string, v uint64) engine.Family {
		return fam(name, engine.Counter, help, float64(v))
	}
	var fc fetchCounters
	var pending, live, expired int
	if s.req != nil {
		fc = s.req.ctr
		pending = len(s.req.owned)
		for _, exp := range s.req.marks {
			if now >= exp {
				expired++ // an expired mark is an unused fetch, whether or not it was swept
			} else {
				live++
			}
		}
	}
	return engine.Metrics{At: now, Families: []engine.Family{
		fam("certus_memory_tier_used_bytes", engine.Gauge, "Bytes currently allocated", float64(used)),
		fam("certus_memory_tier_free_bytes", engine.Gauge, "Bytes available for allocation", float64(free)),
		ctr("certus_evictions_total", "Total eviction events", c.evictions),
		ctr("certus_lookup_hits_total", "Total successful lookup operations", c.lookupHits),
		ctr("certus_lookup_misses_total", "Total lookup misses (key not found)", c.lookupMisses),
		ctr("certus_lookup_errors_total", "Lookups neither served nor shown absent", c.lookupErrors),
		ctr("certus_lookup_hits_dram_total", "Lookups served from the local memory tier", c.lookupHitsDRAM),
		ctr("certus_lookup_hits_ssd_total", "Lookups served by reading a local data drive", c.lookupHitsSSD),
		ctr("certus_gpu_bytes_transferred_total", "Total bytes transferred to GPU", c.gpuBytes),
		ctr("certus_nvme_read_bytes_total", "Total bytes read from NVMe", c.nvmeReadBytes),
		ctr("certus_nvme_write_bytes_total", "Total bytes written to NVMe", c.nvmeWriteBytes),
		ctr("certus_nvme_read_ops_total", "Total NVMe read operations", c.nvmeReadOps),
		ctr("certus_nvme_write_ops_total", "Total NVMe write operations", c.nvmeWriteOps),
		ctr("certus_evictions_blocked_by_pin_total", "Eviction candidates skipped because a read pin was held", c.blockedByPin),
		ctr("certus_evictions_blocked_unpersisted_total", "Eviction candidates skipped because write-through had not landed", c.blockedUnpersisted),
		ctr("certus_eviction_scans_exhausted_total", "Clean-eviction scans that freed nothing, so the store had to backpressure", c.scansExhausted),
		ctr("certus_store_backpressure_events_total", "Reserve retries while the memory tier was full", c.backpressure),
		ctr("certus_store_drops_on_full_total", "Populates dropped on a full tier (the POPULATE path; not modelled, so 0)", c.dropsOnFull),
		ctr("certus_store_already_resident_total", "Reserves refused because the key was already cached, not for want of space", c.alreadyResident),
		ctr("certus_lookup_hits_fetched_total", "Lookups whose first serve was a block fetched from a peer", fc.lookupHitsFetched),
		ctr("certus_fetch_requests_total", "FETCH requests started", fc.requests),
		ctr("certus_fetch_keys_requested_total", "Keys FETCH requests named", fc.keysRequested),
		ctr("certus_fetch_keys_started_total", "Keys accepted into a fetch run", fc.keysStarted),
		ctr("certus_fetch_not_started_total", "Keys refused at a fetch's start", fc.notStarted),
		ctr("certus_fetch_hits_total", "Blocks fetched and published", fc.hits),
		ctr("certus_fetch_bytes_total", "Bytes fetched and published", fc.bytes),
		ctr("certus_fetch_misses_total", "Keys the peer did not hold", fc.misses),
		ctr("certus_fetch_failed_total", "Keys lost to a transfer fault", fc.failed),
		ctr("certus_fetch_truncated_total", "Keys dropped when a fetch run was cut", fc.truncated),
		ctr("certus_fetch_window_waits_total", "Fetch runs held back by the global in-flight cap", fc.windowWaits),
		ctr("certus_fetched_unused_total", "Fetched blocks evicted, expired or cleared before a serve", fc.fetchedUnused+uint64(expired)),
		fam("certus_fetch_keys_pending", engine.Gauge, "Keys in a fetch run now", float64(pending)),
		fam("certus_fetch_marks_live", engine.Gauge, "Fetched blocks still marked", float64(live)),
		// Model-only series: no counterpart in the server.
		ctr("certus_model_store_drops_after_backpressure_total", "MODEL ONLY: reserves dropped at the batch deadline, which no server counter sees", c.modelDropsAfterBackpressure),
		ctr("certus_model_write_through_failures_total", "MODEL ONLY: write-throughs whose extent reservation failed (entries left DRAM_STUCK)", c.writeThroughFailed),
		ctr("certus_model_ssd_evictions_total", "MODEL ONLY: entries the disk evictor removed", c.evictionsFromSSD),
		ctr("certus_model_promotions_total", "MODEL ONLY: disk hits promoted into the memory tier", c.promotions),
	}}
}
