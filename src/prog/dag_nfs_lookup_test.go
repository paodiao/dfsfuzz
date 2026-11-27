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
	if got, alt := lookupPathFor(nfsProfile, nil, ev, sym, maps, nil); got != "dir/sub/link" || alt != "" {
		t.Fatalf("symlink lookup = %q/%q, want dir/sub/link", got, alt)
	}

	link := mkLinkCall(t, target, "dirA/old", "dirB/new")
	ev.Ino = 0x2B
	if got, alt := lookupPathFor(nfsProfile, nil, ev, link, maps, nil); got != "dirB/new" || alt != "" {
		t.Fatalf("link destination lookup = %q/%q, want dirB/new", got, alt)
	}
	ev.Ino = 0x2A
	if got, alt := lookupPathFor(nfsProfile, nil, ev, link, maps, nil); got != "dirA/old" || alt != "" {
		t.Fatalf("link source lookup = %q/%q, want dirA/old", got, alt)
	}
}

// TestLookupPathNFSRenameCrossParentSource pins the positive source final of
// a cross-parent rename: after a successful d_move the source inode already
// lives at newP in the post-execution fsMd, but the LOOKUP event is still the
// source and must resolve to oldP.
func TestLookupPathNFSRenameCrossParentSource(t *testing.T) {
	target := dagEventTestTarget(t)
	call := mkRenameCall(t, target, "dirA/a", "dirB/b", 100, 200)
	maps := map[int]map[uint64]string{0: {
		0x2A: "dirA",
		0x2B: "dirB",
		0x2C: "dirB/b", // source inode after the rename
	}}
	ev := &HmdfsTraceEvent{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A,
		EntryIno: 0x2C, EntryTs: 110, Timestamp: 190}
	if got, alt := lookupPathFor(nfsProfile, nil, ev, call, maps, nil); got != "dirA/a" || alt != "" {
		t.Fatalf("NFS cross-parent positive source = %q/%q, want dirA/a", got, alt)
	}
}

// TestLookupPathNFSRootMultiPath pins the NFS-specific root attribution for
// link/rename: both paths' first components are looked up under the test root,
// and the positive child inode or the post-execution fsMd decides the side.
// NFS filters RENAME_TARGET/EXCL lookups, so a negative root lookup is either
// the source first component or a missing destination parent, never a
// destination final; an unresolvable negative is dropped.
func TestLookupPathNFSRootMultiPath(t *testing.T) {
	target := dagEventTestTarget(t)
	maps := map[int]map[uint64]string{0: {
		0x2A: ".",
		0x2B: "dirA",
		0x2C: "dirB",
	}}
	node := map[string]bool{
		"dirA": true, "dirB": true,
		"dirA/old": false, "dirB/new": false,
	}
	link := mkLinkCall(t, target, "dirA/old", "dirB/new")
	ren := mkRenameCall(t, target, "dirA/old", "dirB/new", 100, 200)
	for _, call := range []*Call{link, ren} {
		name := call.Meta.Name
		ev := &HmdfsTraceEvent{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A,
			EntryIno: 0x2C, EntryTs: 110, Timestamp: 190}
		if got, alt := lookupPathFor(nfsProfile, node, ev, call, maps, nil); got != "dirB" || alt != "" {
			t.Fatalf("%s positive new root component = %q/%q, want dirB", name, got, alt)
		}
		ev.EntryIno = 0x2B
		if got, alt := lookupPathFor(nfsProfile, node, ev, call, maps, nil); got != "dirA" || alt != "" {
			t.Fatalf("%s positive old root component = %q/%q, want dirA", name, got, alt)
		}

		ev.EntryIno = 0
		if got, alt := lookupPathFor(nfsProfile, node, ev, call, maps, nil); got != "" || alt != "" {
			t.Fatalf("%s ambiguous negative root = %q/%q, want drop", name, got, alt)
		}
		if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirA": true}, ev, call, maps, nil); got != "dirB" || alt != "" {
			t.Fatalf("%s negative new root component = %q/%q, want dirB", name, got, alt)
		}
		if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirB": true}, ev, call, maps, nil); got != "dirA" || alt != "" {
			t.Fatalf("%s negative old root component = %q/%q, want dirA", name, got, alt)
		}
		if got, alt := lookupPathFor(nfsProfile, map[string]bool{}, ev, call, maps, nil); got != "dirA" || alt != "" {
			t.Fatalf("%s negative both-missing root = %q/%q, want dirA (source first)", name, got, alt)
		}
	}
}

// TestLookupPathNFSDestinationIntermediate pins the destination parent walk:
// a rename/link parent component may live under the new path only. The positive
// child inode selects it; for a negative lookup the shared parent plus the
// post-execution fsMd selects the missing side.
func TestLookupPathNFSDestinationIntermediate(t *testing.T) {
	target := dagEventTestTarget(t)
	maps := map[int]map[uint64]string{0: {
		0x2A: ".",
		0x2B: "dirA",
		0x2C: "dirB",
		0x2D: "dirB/sub",
	}}
	call := mkRenameCall(t, target, "dirA/a", "dirB/sub/b", 100, 200)
	node := map[string]bool{
		"dirA": true, "dirA/a": false,
		"dirB": true, "dirB/sub": true, "dirB/sub/b": false,
	}
	ev := &HmdfsTraceEvent{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2C,
		EntryIno: 0x2D, EntryTs: 110, Timestamp: 190}
	if got, alt := lookupPathFor(nfsProfile, node, ev, call, maps, nil); got != "dirB/sub" || alt != "" {
		t.Fatalf("positive destination intermediate = %q/%q, want dirB/sub", got, alt)
	}
	ev.EntryIno = 0
	missing := map[string]bool{"dirA": true, "dirA/a": false, "dirB": true}
	if got, alt := lookupPathFor(nfsProfile, missing, ev, call, maps, nil); got != "dirB/sub" || alt != "" {
		t.Fatalf("negative destination intermediate = %q/%q, want dirB/sub", got, alt)
	}

	// Shared ancestor: the old final and the new intermediate are both
	// children of dirA; the missing new component is the failed lookup.
	shared := mkRenameCall(t, target, "dirA/a", "dirA/sub/b", 100, 200)
	ev.Ino = 0x2B
	if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirA": true, "dirA/a": false}, ev, shared, maps, nil); got != "dirA/sub" || alt != "" {
		t.Fatalf("shared-ancestor negative destination intermediate = %q/%q, want dirA/sub", got, alt)
	}
}

// TestLookupPathNFSFinalNegative pins the NFS final-component rule: the
// destination final lookup is filtered, so a negative same-parent lookup is
// the source even when the destination still exists in the post-execution
// snapshot. A positive source whose inode already moved to the destination is
// still attributed to the source.
func TestLookupPathNFSFinalNegative(t *testing.T) {
	target := dagEventTestTarget(t)
	maps := map[int]map[uint64]string{0: {
		0x2A: "dirA",
		0x2B: "dirA/b",
	}}
	ren := mkRenameCall(t, target, "dirA/a", "dirA/b", 100, 200)
	ev := &HmdfsTraceEvent{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A,
		EntryTs: 110, Timestamp: 190}
	if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirA": true, "dirA/b": false}, ev, ren, maps, nil); got != "dirA/a" || alt != "" {
		t.Fatalf("NFS rename negative source = %q/%q, want dirA/a", got, alt)
	}
	if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirA": true}, ev, ren, maps, nil); got != "dirA/a" || alt != "" {
		t.Fatalf("NFS rename negative source (missing both) = %q/%q, want dirA/a", got, alt)
	}

	ev.EntryIno = 0x2B
	if got, alt := lookupPathFor(nfsProfile, map[string]bool{}, ev, ren, maps, nil); got != "dirA/a" || alt != "" {
		t.Fatalf("NFS rename positive source = %q/%q, want dirA/a", got, alt)
	}

	link := mkLinkCall(t, target, "dirA/old", "dirA/new")
	ev.Ino = 0x2A
	ev.EntryIno = 0
	if got, alt := lookupPathFor(nfsProfile, map[string]bool{"dirA": true, "dirA/old": false}, ev, link, maps, nil); got != "dirA/old" || alt != "" {
		t.Fatalf("NFS link negative source = %q/%q, want dirA/old", got, alt)
	}
}

// TestBuildVerticesNFSRenameRoot checks the profile/nodeType plumbing: a
// rename whose two parent directories are looked up under the seeded root must
// produce dirA and dirB lookup vertices, not two dirA vertices.
func TestBuildVerticesNFSRenameRoot(t *testing.T) {
	target := dagEventTestTarget(t)
	call := mkRenameCall(t, target, "dirA/a", "dirB/b", 100, 200)
	p := &Prog{Target: target, Calls: []*Call{call}}
	hmcfg := &Hmdfs_config{Profile: nfsProfile, TestDirIno: 0x2A}
	fsMds := []map[string]FileMetadata{
		{
			"./dirA":   {StatMd: syscall.Stat_t{Ino: 0x2B, Mode: syscall.S_IFDIR}},
			"./dirB":   {StatMd: syscall.Stat_t{Ino: 0x2C, Mode: syscall.S_IFDIR}},
			"./dirA/a": {StatMd: syscall.Stat_t{Ino: 0x2D}},
			"./dirB/b": {StatMd: syscall.Stat_t{Ino: 0x2D}},
		},
	}
	events := []HmdfsTraceEvent{
		{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A, EntryIno: 0x2B,
			EntryTs: 110, Timestamp: 190},
		{ProgIdx: 0, FuncID: FuncLookup, Ino: 0x2A, EntryIno: 0x2C,
			EntryTs: 120, Timestamp: 195},
	}
	vertices, diag := BuildVertices(events, []*Prog{p}, fsMds, hmcfg, []int64{0})
	if diag.MatchFailed != 0 {
		t.Fatalf("unexpected match failures: %d", diag.MatchFailed)
	}
	got := map[string]bool{}
	for i := range vertices {
		if vertices[i].FuncID == FuncLookup {
			got[vertices[i].Path] = true
		}
	}
	for _, want := range []string{"dirA", "dirB"} {
		if !got[want] {
			t.Fatalf("NFS rename root lookups = %v, missing %s", got, want)
		}
	}
	if got["dirA/a"] || got["dirB/b"] {
		t.Fatalf("NFS rename root lookups leaked a final path: %v", got)
	}
}
