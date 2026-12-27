package main

import (
	"testing"
)

func TestNormalizeInputPath(t *testing.T) {
	const root = "/mnt/gfs0/test_dfs_fuzzer"
	cases := []struct {
		path    string
		want    string
		escaped bool
	}{
		{root + "/a", "a", false},
		{root + "//a", "a", false},
		{root, "", true},
		{root + "/", "", true},
		{root + "//", "", true},
		{root + "/.", "", true},
		{root + "/a/b", "a/b", false},
		{root + "2/a", "", true},
		{"/etc/passwd", "", true},
		{"../outside", "", true},
		{"a/../b", "b", false},
		{"./a", "a", false},
		{"", "", false},
	}
	for _, tc := range cases {
		got, escaped := normalizeInputPath(tc.path, root)
		if got != tc.want || escaped != tc.escaped {
			t.Fatalf("normalizeInputPath(%q)=(%q,%v), want (%q,%v)",
				tc.path, got, escaped, tc.want, tc.escaped)
		}
	}
}

func TestNormalizeSymlinkTarget(t *testing.T) {
	const root = "/mnt/nfs0/test_dfs_fuzzer"
	cases := []struct {
		payload  string
		linkPath string
		want     string
	}{
		{root + "/target", "link", "target"},
		{"/etc/passwd", "link", ""},
		{"target", "dir/link", "dir/target"},
		{"../outside", "link", ""},
		{"../sibling", "dir/link", "sibling"},
	}
	for _, tc := range cases {
		if got := normalizeSymlinkTarget(tc.payload, tc.linkPath, root); got != tc.want {
			t.Fatalf("normalizeSymlinkTarget(%q,%q)=%q, want %q",
				tc.payload, tc.linkPath, got, tc.want)
		}
	}
}

func TestRunCountsPathEscapesAndKeepsSymlinkCall(t *testing.T) {
	const root = "/mnt/nfs0/test_dfs_fuzzer"
	in := input{
		SchemaVersion: 1,
		DFS:           "nfs",
		MountRoots:    map[string]string{"0": root},
		Calls: []callRecord{
			{Client: 0, CallName: "open", Path: root + "/a", StartNS: 10, EndNS: 20},
			{Client: 0, CallName: "write", Path: root + "/a", StartNS: 30, EndNS: 40, FdDerived: true},
			{Client: 0, CallName: "rename", Path: "/etc/passwd", Path2: root + "/b", StartNS: 50, EndNS: 60},
			{Client: 0, CallName: "open", Path: "/etc/passwd", StartNS: 70, EndNS: 80},
			{Client: 0, CallName: "rename", Path: root + "/a", Path2: root, StartNS: 85, EndNS: 88},
			{Client: 0, CallName: "symlink", Path: root + "/link", Path2: "/etc/passwd", StartNS: 90, EndNS: 100},
			{Client: 0, CallName: "link", Path: root + "/hard", Path2: "/etc/passwd", StartNS: 110, EndNS: 120},
		},
	}
	out, err := run(in)
	if err != nil {
		t.Fatalf("run: %v", err)
	}
	if out.Diag.PathEscape != 4 {
		t.Fatalf("PathEscape=%d, want 4", out.Diag.PathEscape)
	}
}

func TestRunOrangefsBuildsVerticesAndPairs(t *testing.T) {
	const root0 = "/mnt/ofsA/test_dfs_fuzzer"
	const root1 = "/mnt/ofsB/test_dfs_fuzzer"
	in := input{
		SchemaVersion: 1,
		DFS:           "orangefs",
		MountRoots:    map[string]string{"0": root0, "1": root1},
		FsMd: map[string]map[string]fsEntry{
			"0": {"./f1": {Ino: 4, Mode: 0100644, Size: 5}},
			"1": {"./f1": {Ino: 7, Mode: 0100644, Size: 5}},
		},
		Calls: []callRecord{
			{Client: 0, CallName: "creat", Path: root0 + "/f1", StartNS: 100, EndNS: 200},
			{Client: 1, CallName: "stat", Path: root1 + "/f1", StartNS: 250, EndNS: 350},
		},
		Events: []traceEvent{
			{ProgIdx: 0, FuncID: 1, EntryTS: 110, TSNS: 190, Ret: 0, Mode: 0100000, Path: "f1"},
			{ProgIdx: 1, FuncID: 9, EntryTS: 260, TSNS: 340, Ret: 0, Mode: 0100000, Path: "f1"},
		},
	}
	out, err := run(in)
	if err != nil {
		t.Fatalf("run(orangefs): %v", err)
	}
	if out.Vertices != 2 || out.HBPairs < 1 {
		t.Fatalf("orangefs DAG output = %+v, want Vertices=2 and HBPairs>=1", out)
	}
}
