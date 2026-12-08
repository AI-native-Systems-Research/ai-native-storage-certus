package certusblis

import "testing"

// The options-level drives block is every socket's starting point on every node: a socket states
// only what differs, field by field; a per-node override replaces the node's whole layout and
// its sockets inherit the default too; an explicit zero on a pointer field overrides the default;
// a field nothing states takes the model's default.
func TestDrivesDefaultIsInheritedFieldByField(t *testing.T) {
	o, err := decodeOptions([]byte(`
drives: {count: 2, read_bytes_per_second: 5.97e9, write_bytes_per_second: 3.57e9, read_op_latency_us: 50,
  write_op_latency_us: 40, capacity_bytes: 3200000000000, max_transfer_bytes: 262144, read_chunk_bytes: 65536, read_queue_depth: 32}
host:
  nic_socket: 0
  sockets:
    - gpus: [0]
    - gpus: [1]
      drives: {read_bytes_per_second: 5.25e9, read_op_latency_us: 0}
nodes:
  1:
    sockets:
      - gpus: [0]
        drives: {count: 8}
`))
	if err != nil {
		t.Fatal(err)
	}
	type want struct {
		drives            int
		readBps, writeBps float64
		readLat           float64
	}
	check := func(node int, ws []want) {
		t.Helper()
		sps, err := o.hostFor(node)
		if err != nil {
			t.Fatal(err)
		}
		if len(sps) != len(ws) {
			t.Fatalf("node %d: %d sockets, want %d", node, len(sps), len(ws))
		}
		for i, w := range ws {
			sp := sps[i]
			got := want{sp.drives, sp.drive.readBps, sp.drive.writeBps, sp.drive.readLat}
			if got != w {
				t.Fatalf("node %d socket %d: %+v, want %+v", node, i, got, w)
			}
			d := sp.drive
			if d.writeLat != 40 || d.capacity != 3200000000000 || d.maxTransfer != 262144 || d.readChunk != 65536 || d.readQD != 32 {
				t.Fatalf("node %d socket %d: %+v, want the default block's other fields", node, i, d)
			}
		}
	}
	check(0, []want{{2, 5.97e9, 3.57e9, 50}, {2, 5.25e9, 3.57e9, 0}})
	check(1, []want{{8, 5.97e9, 3.57e9, 50}})
}

// Without an options-level block, a socket's drives resolve as before: its own fields, then the
// model's defaults.
func TestDrivesWithoutDefaultKeepTheModelDefaults(t *testing.T) {
	o, err := decodeOptions([]byte("host:\n  sockets:\n    - gpus: [0]\n"))
	if err != nil {
		t.Fatal(err)
	}
	sps, err := o.hostFor(0)
	if err != nil {
		t.Fatal(err)
	}
	d := sps[0].drive
	if sps[0].drives != 4 || d.readBps != DefaultDriveReadBytesPerS || d.writeBps != DefaultDriveWriteBytesPerS || d.readLat != DefaultDriveReadOpLatencyUs {
		t.Fatalf("resolved %d drives %+v, want the model defaults", sps[0].drives, d)
	}
}
