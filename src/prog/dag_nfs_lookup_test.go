package prog

import (
	"syscall"
	"testing"
)

// TestBuildVerticesNFSRootParent pins the NFS test-root seed: the root is not
// in fsMd, so BuildVertices must map TestDirIno to "." before resolving a
// first-level lookup. Without the seed lookupPath falls back to the full
// syscall path (dirA/file) for the dirA component.
func TestBuildVerticesNFSRootParent(t *testing.T) {
	target := dagEventTestTarget(t)
	call := mkPathCall(t, target, "stat", "dirA/file", 100, 200)
	p := &Prog{Target: target, Calls: []*Call{call}}

	hmcfg := &Hmdfs_config{Profile: nfsProfile, TestDirIno: 0x2A}
	fsMds := []map[string]FileMetadata{
		{"./dirA": {StatMd: syscall.Stat_t{Ino: 0x2B, Mode: syscall.S_IFDIR}}},
	}
	events := []HmdfsTraceEvent{
		{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A, EntryTs: 110, Timestamp: 190},
		{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A, EntryIno: 0x2B,
			EntryTs: 120, Timestamp: 195},
	}
	vertices, diag := BuildVertices(events, []*Prog{p}, fsMds, hmcfg, []int64{0})
	if diag.MatchFailed != 0 {
		t.Fatalf("unexpected match failures: %d", diag.MatchFailed)
	}
	lookups := 0
	for i := range vertices {
		if vertices[i].FuncID != FuncLookup {
			continue
		}
		lookups++
		if vertices[i].Path != "dirA" {
			t.Fatalf("NFS root lookup path = %q, want dirA", vertices[i].Path)
		}
	}
	if lookups != 2 {
		t.Fatalf("NFS root lookup vertices = %d, want 2", lookups)
	}
}

// TestLookupPathNFSLinkSymlink pins the path-argument roles: symlink's lookup
// belongs to linkpath (arg1), while link may resolve either its source (arg0)
// or destination (arg1), selected by the event's parent inode.
func TestLookupPathNFSLinkSymlink(t *testing.T) {
	target := dagEventTestTarget(t)
	maps := map[int]map[uint64]string{
		0: {
			0x2A: "dirA",
			0x2B: "dirB",
			0x2C: "dir/sub",
		},
	}

	sym := mkSymlinkCall(t, target, "../target", "dir/sub/link")
	ev := &HmdfsTraceEvent{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2C,
		EntryTs: 110, Timestamp: 190}
	if got, alt := lookupPath(ev, sym, maps, nil); got != "dir/sub/link" || alt != "" {
		t.Fatalf("symlink lookup = %q/%q, want dir/sub/link", got, alt)
	}

	link := mkLinkCall(t, target, "dirA/old", "dirB/new")
	ev.Ino = 0x2B
	if got, alt := lookupPath(ev, link, maps, nil); got != "dirB/new" || alt != "" {
		t.Fatalf("link destination lookup = %q/%q, want dirB/new", got, alt)
	}
	ev.Ino = 0x2A
	if got, alt := lookupPath(ev, link, maps, nil); got != "dirA/old" || alt != "" {
		t.Fatalf("link source lookup = %q/%q, want dirA/old", got, alt)
	}
}
