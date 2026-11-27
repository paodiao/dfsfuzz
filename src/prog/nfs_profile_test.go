package prog

import "testing"

func TestNfsProfileCapabilities(t *testing.T) {
	p := ProfileForName("nfs")
	if p == nil {
		t.Fatal("nfs profile is not registered")
	}
	if p.Events.PathFromTracer {
		t.Error("NFS events do not carry a tracer path")
	}
	if !p.Events.ExtendedFuncs {
		t.Error("NFS supports FuncID 16..20")
	}
	if p.Events.SizeFromTracer {
		t.Error("NFS offset size must come from the FileTree baseline")
	}
	if !p.Feature.V1Planner || !p.Feature.DagFeedback || !p.Feature.CoverageBoard {
		t.Errorf("NFS feature gates = %+v; want V1Planner/DagFeedback/CoverageBoard",
			p.Feature)
	}
	if !p.Feature.ServerPrograms {
		t.Error("NFS server has a (empty) program slot")
	}
	if p.Gen.Stash || p.Gen.Dcache {
		t.Error("NFS has no stash/dcache generation")
	}
	if !p.Check.FullType || !p.Check.SymlinkPath || !p.Check.UserXattrsOnly {
		t.Errorf("NFS checker profile = %+v", p.Check)
	}
	if p.Check.WeakNlink || p.Check.DiagnosticMtime {
		t.Error("NFS nlink/mtime are strict")
	}
	if got, want := len(p.Calls.SubCalls), 22; got != want {
		t.Errorf("NFS sub-call count = %d, want %d", got, want)
	}
	if p.Paths.RootPrefix != "" || p.Tree.Prefix != "" {
		t.Error("NFS namespace prefix must be empty")
	}
}

func TestNfsConfigPrefix(t *testing.T) {
	c := &Hmdfs_config{DfsName: "nfs"}
	if got := c.NamespacePrefix(); got != "" {
		t.Fatalf("NamespacePrefix(nfs) = %q, want empty", got)
	}
	if c.ProfileOrDefault().Name != "nfs" {
		t.Fatalf("ProfileOrDefault(nfs) = %q", c.ProfileOrDefault().Name)
	}
}
