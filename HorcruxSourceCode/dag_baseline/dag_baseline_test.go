package dagbaseline

import (
	"syscall"
	"testing"
)

func mkCall(name, path, path2 string) *Call {
	return &Call{
		Meta:      &Syscall{Name: name},
		CheckInfo: &FileMetadata{Stime: 100, Etime: 200},
		Path:      path,
		Path2:     path2,
	}
}

func mkProg(calls ...*Call) *Prog { return &Prog{Calls: calls} }

func TestGlusterOffsetSizeUsesFsMd(t *testing.T) {
	ps := []*Prog{mkProg(mkCall("write", "a", ""))}
	fsMds := []map[string]FileMetadata{{
		"a": {StatMd: syscall.Stat_t{Ino: 1, Mode: syscall.S_IFREG, Size: 123}},
	}}
	ev := HmdfsTraceEvent{
		Timestamp: 150, EntryTs: 110, ProgIdx: 0, FuncID: FuncWrite,
		Ino: 1, Off: 0, Size: 7, Mode: syscall.S_IFREG,
	}
	vertices, _ := BuildVerticesFor("glusterfs", 0, 0,
		[]HmdfsTraceEvent{ev}, ps, fsMds, []int64{0})
	if len(vertices) != 1 {
		t.Fatalf("vertices=%d, want 1", len(vertices))
	}
	if vertices[0].Size != 123 {
		t.Fatalf("GFS Size=%d, want fsMd size 123", vertices[0].Size)
	}
}

func TestNFSDoesNotUseFsMdSize(t *testing.T) {
	ps := []*Prog{mkProg(mkCall("write", "a", ""))}
	fsMds := []map[string]FileMetadata{{
		"a": {StatMd: syscall.Stat_t{Ino: 1, Mode: syscall.S_IFREG, Size: 123}},
	}}
	ev := HmdfsTraceEvent{
		Timestamp: 150, EntryTs: 110, ProgIdx: 0, FuncID: FuncWrite,
		Ino: 1, Off: 0, Size: 7, Mode: syscall.S_IFREG,
	}
	vertices, _ := BuildVerticesFor("nfs", 0, 0,
		[]HmdfsTraceEvent{ev}, ps, fsMds, []int64{0})
	if len(vertices) != 1 {
		t.Fatalf("vertices=%d, want 1", len(vertices))
	}
	if vertices[0].Size != 7 {
		t.Fatalf("NFS Size=%d, want event size 7", vertices[0].Size)
	}
}

func TestGlusterSymlinkTargetType(t *testing.T) {
	ps := []*Prog{mkProg(mkCall("symlink", "link", ""))}
	ps[0].Calls[0].Target = "target"
	fsMds := []map[string]FileMetadata{{
		"target": {StatMd: syscall.Stat_t{Ino: 2, Mode: syscall.S_IFDIR, Size: 0}},
	}}
	ev := HmdfsTraceEvent{
		Timestamp: 150, EntryTs: 110, ProgIdx: 0, FuncID: FuncSymlink,
		Ino: 2, Mode: syscall.S_IFDIR, Path: "", Path2: "",
	}
	vertices, _ := BuildVerticesFor("glusterfs", 0, 0,
		[]HmdfsTraceEvent{ev}, ps, fsMds, []int64{0})
	if len(vertices) != 1 {
		t.Fatalf("vertices=%d, want 1", len(vertices))
	}
	if !vertices[0].IsDir {
		t.Fatalf("symlink target should be directory")
	}
}

func TestLinkRolePaths(t *testing.T) {
	ps := []*Prog{mkProg(mkCall("link", "newlink", "source"))}
	fsMds := []map[string]FileMetadata{{
		"source":  {StatMd: syscall.Stat_t{Ino: 2, Mode: syscall.S_IFREG}},
		"newlink": {StatMd: syscall.Stat_t{Ino: 3, Mode: syscall.S_IFREG}},
	}}
	ev := HmdfsTraceEvent{
		Timestamp: 150, EntryTs: 110, ProgIdx: 0, FuncID: FuncLink,
		Ino: 2, Mode: syscall.S_IFREG,
	}
	vertices, _ := BuildVerticesFor("glusterfs", 0, 0,
		[]HmdfsTraceEvent{ev}, ps, fsMds, []int64{0})
	if len(vertices) != 1 {
		t.Fatalf("vertices=%d, want 1", len(vertices))
	}
	if vertices[0].Path != "newlink" || vertices[0].OldPath != "source" {
		t.Fatalf("link paths=%q/%q, want newlink/source",
			vertices[0].Path, vertices[0].OldPath)
	}
}

func TestNFSRootSeedUsesInoKey(t *testing.T) {
	ps := []*Prog{mkProg(mkCall("stat", "a", ""))}
	fsMds := []map[string]FileMetadata{{
		"a": {StatMd: syscall.Stat_t{Ino: 0x2B, Mode: syscall.S_IFREG, Size: 3}},
	}}
	ev := HmdfsTraceEvent{
		Timestamp: 150, EntryTs: 110, ProgIdx: 0, FuncID: FuncLookup,
		Ino: 0x10000002A, EntryIno: 0x2B, Mode: syscall.S_IFREG,
	}
	vertices, _ := BuildVerticesFor("nfs", 0, 0x10000002A,
		[]HmdfsTraceEvent{ev}, ps, fsMds, []int64{0})
	if len(vertices) != 1 || vertices[0].Path != "a" {
		t.Fatalf("root lookup vertices=%v, want path a", vertices)
	}
}

func TestFdDerivedRenameTimeline(t *testing.T) {
	renameCall := mkCall("rename", "a", "b")
	writeCall := mkCall("write", "a", "")
	writeCall.CheckInfo.Stime = 240
	writeCall.CheckInfo.Etime = 280
	writeCall.FdDerived = true
	ps := []*Prog{mkProg(renameCall, writeCall)}
	fsMds := []map[string]FileMetadata{{
		"b": {StatMd: syscall.Stat_t{Ino: 2, Mode: syscall.S_IFREG, Size: 1}},
	}}
	events := []HmdfsTraceEvent{
		{Timestamp: 150, EntryTs: 100, ProgIdx: 0, FuncID: FuncRename, Ret: 0},
		{Timestamp: 260, EntryTs: 240, ProgIdx: 0, FuncID: FuncWrite,
			Ino: 2, Off: 0, Size: 1, Mode: syscall.S_IFREG},
	}
	vertices, _ := BuildVerticesFor("hmdfs", 0, 0, events, ps, fsMds,
		[]int64{0})
	for _, vertex := range vertices {
		if vertex.FuncID != FuncWrite {
			continue
		}
		if vertex.Path != "b" {
			t.Fatalf("FD-derived write path=%q, want b", vertex.Path)
		}
		return
	}
	t.Fatal("FD-derived write vertex missing")
}

func TestExplicitPathNotRenameRewritten(t *testing.T) {
	renameCall := mkCall("rename", "a", "b")
	writeCall := mkCall("write", "a", "")
	writeCall.CheckInfo.Stime = 240
	writeCall.CheckInfo.Etime = 280
	ps := []*Prog{mkProg(renameCall, writeCall)}
	fsMds := []map[string]FileMetadata{{
		"a": {StatMd: syscall.Stat_t{Ino: 1, Mode: syscall.S_IFREG, Size: 1}},
		"b": {StatMd: syscall.Stat_t{Ino: 2, Mode: syscall.S_IFREG, Size: 1}},
	}}
	events := []HmdfsTraceEvent{
		{Timestamp: 150, EntryTs: 100, ProgIdx: 0, FuncID: FuncRename, Ret: 0},
		{Timestamp: 260, EntryTs: 240, ProgIdx: 0, FuncID: FuncWrite,
			Ino: 1, Off: 0, Size: 1, Mode: syscall.S_IFREG},
	}
	vertices, _ := BuildVerticesFor("hmdfs", 0, 0, events, ps, fsMds,
		[]int64{0})
	for _, vertex := range vertices {
		if vertex.FuncID != FuncWrite {
			continue
		}
		if vertex.Path != "a" {
			t.Fatalf("explicit write path=%q, want a", vertex.Path)
		}
		return
	}
	t.Fatal("explicit write vertex missing")
}

func TestMfToleranceNsAndBuckets(t *testing.T) {
	SetMfTolFromRatio(1.0)
	if got := MfTolNs(); got != 60000 {
		t.Fatalf("MfTolNs=%d, want 60000", got)
	}
	// A legacy tick ratio must not rescale the ns tolerance.
	SetMfTolFromRatio(0.29)
	if got := MfTolNs(); got != 60000 {
		t.Fatalf("MfTolNs=%d after legacy ratio, want 60000", got)
	}
	cases := []struct {
		ns   int64
		want int
	}{
		{6999, 0}, {7000, 1}, {20999, 1}, {21000, 2},
		{51999, 2}, {52000, 3}, {139999, 3}, {140000, 4},
		{349999, 4}, {350000, 5}, {999999, 5}, {1000000, 6},
	}
	for _, tc := range cases {
		if got := matchDistBucket(tc.ns); got != tc.want {
			t.Fatalf("matchDistBucket(%d)=%d, want %d", tc.ns, got, tc.want)
		}
	}
}

func TestNormalizeMergeViewPath(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"merge_view", "merge_view"},
		{"./merge_view", "merge_view"},
		{"/merge_view", "merge_view"},
		{"merge_view/", "merge_view/"},
		{"merge_view/a", "merge_view/a"},
		{"./merge_view/a", "merge_view/a"},
		{"/merge_view/a", "merge_view/a"},
		{"a", "merge_view/a"},
		{"./a", "merge_view/a"},
		{"/a", "merge_view/a"},
		{"", "merge_view/"},
	}
	for _, tc := range cases {
		if got := NormalizeMergeViewPath(tc.in); got != tc.want {
			t.Fatalf("NormalizeMergeViewPath(%q)=%q, want %q",
				tc.in, got, tc.want)
		}
	}
}

func TestMatchEventToCallNilMeta(t *testing.T) {
	ev := HmdfsTraceEvent{
		Timestamp: 150,
		EntryTs:   110,
		ProgIdx:   0,
		FuncID:    FuncWrite,
	}
	cases := []struct {
		name string
		call *Call
	}{
		{"nil call", nil},
		{"nil meta", &Call{
			CheckInfo: &FileMetadata{Stime: 100, Etime: 200},
			Path:      "merge_view/a",
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := mkProg(tc.call)
			if got := matchEventToCall(&ev, p, []int64{0}); got != -2 {
				t.Fatalf("matchEventToCall=%d, want -2", got)
			}
		})
	}
}

func TestNearestWindowSkipsNilMeta(t *testing.T) {
	SetMfTolFromRatio(1.0) // pin the 60µs matcher tolerance
	p := mkProg(
		mkCall("write", "merge_view/a", ""),
		&Call{CheckInfo: &FileMetadata{Stime: 300, Etime: 400}},
	)
	ev := HmdfsTraceEvent{
		Timestamp: 100000,
		ProgIdx:   0,
		FuncID:    FuncWrite,
	}
	if got := matchEventToCall(&ev, p, []int64{0}); got != -4 {
		t.Fatalf("matchEventToCall=%d, want -4", got)
	}
	delta, stime, etime, _, _, found := nearestWindowOfFunc(
		&ev, p, []int64{0})
	if !found || delta != 99800 || stime != 100 || etime != 200 {
		t.Fatalf("nearestWindowOfFunc=(%d,%d,%d,found=%v), "+
			"want (99800,100,200,true)",
			delta, stime, etime, found)
	}
}

func TestBuildVerticesNilMetaDoesNotPanic(t *testing.T) {
	p := mkProg(&Call{
		CheckInfo: &FileMetadata{Stime: 100, Etime: 200},
		Path:      "merge_view/a",
	})
	ev := HmdfsTraceEvent{
		Timestamp: 150,
		EntryTs:   110,
		ProgIdx:   0,
		FuncID:    FuncWrite,
		Ino:       1,
		Off:       0,
		Size:      1,
		Mode:      syscall.S_IFREG,
	}
	vertices, diag := BuildVerticesFor("hmdfs", 0, 0,
		[]HmdfsTraceEvent{ev}, []*Prog{p}, nil, []int64{0})
	if len(vertices) != 0 {
		t.Fatalf("vertices=%d, want 0", len(vertices))
	}
	if diag.MatchFailed != 1 || diag.MatchFailNoFunc != 1 {
		t.Fatalf("MatchFailed/MatchFailNoFunc=%d/%d, want 1/1",
			diag.MatchFailed, diag.MatchFailNoFunc)
	}
}
