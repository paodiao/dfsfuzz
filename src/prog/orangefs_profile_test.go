package prog

import "testing"

func TestOrangefsProfileCapabilities(t *testing.T) {
	p := ProfileForName("orangefs")
	if p == nil {
		t.Fatal("ProfileForName(\"orangefs\") returned nil")
	}
	if p.Name != "orangefs" || p.Trace.Name != "orangefs" {
		t.Fatalf("unexpected profile name/trace: %q / %q", p.Name, p.Trace.Name)
	}
	if len(p.Calls.SubCalls) != 19 {
		t.Fatalf("OrangefsSubCalls len = %d, want 19", len(p.Calls.SubCalls))
	}

	// Unsupported pvfs2fuse calls must be absent from every call slice.
	forbidden := []string{"link", "getxattr", "setxattr"}
	slices := map[string][]string{
		"SubCalls":             p.Calls.SubCalls,
		"ChoiceCalls":          p.Calls.ChoiceCalls,
		"FileOnlyCalls":        p.Calls.FileOnlyCalls,
		"FileOrDirCalls":       p.Calls.FileOrDirCalls,
		"TargetFileCalls":      p.Calls.TargetFileCalls,
		"NamespaceCalls":       p.Calls.NamespaceCalls,
		"DataModCalls":         p.Calls.DataModCalls,
		"DataObserverCalls":    p.Calls.DataObserverCalls,
		"RootCalls":            p.Calls.RootCalls,
		"VariantCalls":         p.Calls.VariantCalls,
		"CausalRootCalls":      p.Calls.CausalRootCalls,
		"DCTRootCalls":         p.Plan.DCTRootCalls,
		"DCTVariantCalls":      p.Plan.DCTVariantCalls,
		"DirectedRootCalls":    p.Plan.DirectedRootCalls,
		"DirectedVariantCalls": p.Plan.DirectedVariantCalls,
	}
	for name, list := range slices {
		for _, bad := range forbidden {
			if profileExactListContains(list, bad) {
				t.Errorf("orangefs %s unexpectedly contains %q", name, bad)
			}
		}
	}

	// Symlink and readlink remain enabled.
	for _, want := range []string{"symlink", "readlink"} {
		if !profileExactListContains(p.Calls.SubCalls, want) {
			t.Errorf("orangefs SubCalls missing %q", want)
		}
	}

	if !p.Events.PathFromTracer || !p.Events.ExtendedFuncs || p.Events.SupportsSameInode || p.Events.SizeFromTracer {
		t.Fatalf("unexpected orangefs EventProfile: %+v", p.Events)
	}
	if !p.Plan.DualPathCausalEnabled || !p.Plan.PathStateTracking {
		t.Fatalf("unexpected orangefs PlanProfile flags: %+v", p.Plan)
	}
	if !p.Feature.V1Planner || !p.Feature.ServerPrograms || !p.Feature.DagFeedback || !p.Feature.CoverageBoard {
		t.Fatalf("unexpected orangefs FeatureProfile: %+v", p.Feature)
	}
	if !p.Check.FullType || !p.Check.WeakNlink || !p.Check.SymlinkPath || p.Check.UserXattrsOnly {
		t.Fatalf("unexpected orangefs CheckerProfile: %+v", p.Check)
	}

	// callFuncClass must reject unsupported extended calls while accepting symlink/readlink.
	for _, bad := range forbidden {
		if _, ok := callFuncClass(p, bad, false); ok {
			t.Errorf("callFuncClass(orangefs, %q) = ok, want false", bad)
		}
	}
	if fid, ok := callFuncClass(p, "symlink", false); !ok || fid != FuncSymlink {
		t.Errorf("callFuncClass(orangefs, symlink) = (%d, %v), want (%d, true)", fid, ok, FuncSymlink)
	}
	if fid, ok := callFuncClass(p, "readlink", false); !ok || fid != FuncReadlink {
		t.Errorf("callFuncClass(orangefs, readlink) = (%d, %v), want (%d, true)", fid, ok, FuncReadlink)
	}
	if fid, ok := callFuncClass(p, "open", false); !ok || fid != FuncFileOpen {
		t.Errorf("callFuncClass(orangefs, open, file) = (%d, %v), want (%d, true)", fid, ok, FuncFileOpen)
	}
	if _, ok := callFuncClass(p, "open", true); ok {
		t.Errorf("callFuncClass(orangefs, open, dir) = ok, want false (pvfs2fuse has no opendir)")
	}
	// OrangeFS open must be file-only across TargetConstraint, coverage board,
	// causalRootFitsFor, and freshSameFormsFor without changing GlusterFS/HMDFS.
	if got := p.TargetConstraint("open"); got != relTargetFile {
		t.Errorf("orangefs TargetConstraint(open) = %d, want relTargetFile", got)
	}
	if types := producibleTypesFor(p, "open"); len(types) != 1 || types[0] {
		t.Errorf("producibleTypesFor(orangefs, open) = %v, want [false]", types)
	}
	if types := producibleTypesFor(glusterfsProfile, "open"); len(types) != 2 {
		t.Errorf("producibleTypesFor(glusterfs, open) = %v, want [false true]", types)
	}
	dirNode := &FileNode{Type: NodeTypeDir, FullPath: "d1"}
	fileNode := &FileNode{Type: NodeTypeFile, FullPath: "f1"}
	if causalRootFitsFor(p, "open", dirNode) {
		t.Errorf("causalRootFitsFor(orangefs, open, dir) = true, want false")
	}
	if !causalRootFitsFor(p, "open", fileNode) {
		t.Errorf("causalRootFitsFor(orangefs, open, file) = false, want true")
	}
	if !causalRootFitsFor(glusterfsProfile, "open", dirNode) {
		t.Errorf("causalRootFitsFor(glusterfs, open, dir) = false, want true")
	}
	for _, call := range []string{"fsync", "fdatasync"} {
		if causalRootFitsFor(p, call, dirNode) {
			t.Errorf("causalRootFitsFor(orangefs, %s, dir) = true, want false", call)
		}
		if !causalRootFitsFor(p, call, fileNode) {
			t.Errorf("causalRootFitsFor(orangefs, %s, file) = false, want true", call)
		}
	}
	if !comboStaticallyUnreachableFor(p, "mkdir", "open", PathSame) {
		t.Errorf("comboStaticallyUnreachableFor(orangefs, mkdir, open, Same) = false, want true")
	}
	if comboStaticallyUnreachableFor(glusterfsProfile, "mkdir", "open", PathSame) {
		t.Errorf("comboStaticallyUnreachableFor(glusterfs, mkdir, open, Same) = true, want false")
	}
	for _, fp := range freshSameFormsFor(p) {
		if fp.variant == "open" && fp.isDir {
			t.Errorf("orangefs freshSameForms unexpectedly includes dir open: %+v", fp)
		}
	}

	// Namespace prefix and FileTree must default to empty root like GlusterFS.
	hc := &Hmdfs_config{DfsName: "orangefs"}
	if got := hc.NamespacePrefix(); got != "" {
		t.Fatalf("NamespacePrefix = %q, want empty", got)
	}
	if ft := NewFileTreeForConfig(hc); ft == nil {
		t.Fatal("NewFileTreeForConfig returned nil")
	}
}

func TestOrangefsLivePlanValidationAndMemberConstraints(t *testing.T) {
	ofsCfg := &Hmdfs_config{
		DfsName:   "orangefs",
		Profile:   orangefsProfile,
		Init_dir:  map[string][]string{"c1": {"d1", "d1/sub"}},
		Init_file: map[string][]string{"c1": {"d1/f1"}},
	}
	gfsCfg := &Hmdfs_config{
		DfsName:   "glusterfs",
		Profile:   glusterfsProfile,
		Init_dir:  ofsCfg.Init_dir,
		Init_file: ofsCfg.Init_file,
	}
	ft := NewFileTreeForConfig(ofsCfg)
	ft.InitFromHmdfsConfig(ofsCfg)
	lcs := &LayeredChoiceStrategy{FileTree: ft}

	dirOpenRootPlan := &directedPlan{
		Cell: directedCell{
			Combo:    comboKey{Root: "open", Variant: "stat", Rel: PathSame},
			Temporal: TemporalConcurrent,
			RetB:     RetSuccess,
			OffB:     offsetBucketNA,
			DepthB:   DepthBucketOf("d1"),
			TypeB:    true,
		},
		BaseA: "d1",
		BaseB: "d1",
	}
	if validateDirectedPlanLive(ofsCfg, lcs, dirOpenRootPlan) {
		t.Errorf("validateDirectedPlanLive accepted dir-targeted open root on orangefs")
	}
	if !validateDirectedPlanLive(gfsCfg, lcs, dirOpenRootPlan) {
		t.Errorf("validateDirectedPlanLive rejected dir-targeted open root on glusterfs")
	}

	dirOpenVariantPlan := &directedPlan{
		Cell: directedCell{
			Combo:    comboKey{Root: "stat", Variant: "open", Rel: PathSame},
			Temporal: TemporalConcurrent,
			RetB:     RetSuccess,
			OffB:     offsetBucketNA,
			DepthB:   DepthBucketOf("d1"),
			TypeB:    true,
		},
		BaseA: "d1",
		BaseB: "d1",
	}
	if validateDirectedPlanLive(ofsCfg, lcs, dirOpenVariantPlan) {
		t.Errorf("validateDirectedPlanLive accepted dir-targeted open variant on orangefs")
	}
	if !validateDirectedPlanLive(gfsCfg, lcs, dirOpenVariantPlan) {
		t.Errorf("validateDirectedPlanLive rejected dir-targeted open variant on glusterfs")
	}

	freshBDirOpenRoot := &directedPlan{
		Cell: directedCell{
			Combo:    comboKey{Root: "open", Variant: "creat", Rel: PathChild},
			Temporal: TemporalConcurrent,
			RetB:     RetSuccess,
			OffB:     offsetBucketNA,
			DepthB:   DepthBucketOf("d1/newf"),
			TypeB:    false,
		},
		BaseA:  "d1",
		BaseB:  "d1/newf",
		BaseB2: "d1",
		FreshB: true,
	}
	if validateDirectedPlanLive(ofsCfg, lcs, freshBDirOpenRoot) {
		t.Errorf("validateFreshPlanLive accepted dir-targeted open root on orangefs")
	}
	if !validateDirectedPlanLive(gfsCfg, lcs, freshBDirOpenRoot) {
		t.Errorf("validateFreshPlanLive rejected dir-targeted open root on glusterfs")
	}

	target := smokeTarget(t)
	standaloneOpen := mkOpen(target, "d1/f1")
	standaloneOpen.Args[1].(*ConstArg).Val = 0 // O_RDONLY
	psStandalone := []*Prog{{Target: target, Calls: []*Call{standaloneOpen}}}
	if kind, ok := memberPathConstraintFor(orangefsProfile, psStandalone, GroupPosition{0, 0}); !ok || kind != relTargetFile {
		t.Errorf("memberPathConstraintFor(orangefs, standalone open) = (%d, %v), want (%d, true)", kind, ok, relTargetFile)
	}
	if kind, ok := memberPathConstraintFor(glusterfsProfile, psStandalone, GroupPosition{0, 0}); !ok || kind != relTargetAny {
		t.Errorf("memberPathConstraintFor(glusterfs, standalone open) = (%d, %v), want (%d, true)", kind, ok, relTargetAny)
	}

	// open(dir) + getdents64(fd) + fsync(fd) must remain directory-movable on OrangeFS.
	dirOpen := mkOpen(target, "d1")
	dirOpen.Args[1].(*ConstArg).Val = 0
	gdMeta := target.SyscallMap["getdents64"]
	gd := MakeCall(gdMeta, nil)
	gd.Args = []Arg{MakeResultArg(gdMeta.Args[0].Type.(*ResourceType), DirIn, dirOpen.Ret, 0)}
	fsMeta := target.SyscallMap["fsync"]
	fs := MakeCall(fsMeta, nil)
	fs.Args = []Arg{MakeResultArg(fsMeta.Args[0].Type.(*ResourceType), DirIn, dirOpen.Ret, 0)}
	psDir := []*Prog{{Target: target, Calls: []*Call{dirOpen, gd, fs}}}
	if kind, ok := memberPathConstraintFor(orangefsProfile, psDir, GroupPosition{0, 0}); !ok || kind != relTargetDir {
		t.Errorf("memberPathConstraintFor(orangefs, open+getdents64+fsync) = (%d, %v), want (%d, true)", kind, ok, relTargetDir)
	}
	if kind, ok := memberPathConstraintFor(orangefsProfile, psDir, GroupPosition{0, 1}); !ok || kind != relTargetDir {
		t.Errorf("memberPathConstraintFor(orangefs, getdents64 with fsync sibling) = (%d, %v), want (%d, true)", kind, ok, relTargetDir)
	}
}
