package prog

import "strings"

// DFSProfile is the per-filesystem policy table. HMDFS keeps the existing
// behavior; GlusterFS v1 uses the explicit profile below. The struct is
// intentionally data-only so the fuzzer, generator and executor can select
// policy without scattering DFSName checks.
type DFSProfile struct {
	Name    string
	Calls   CallProfile
	Events  EventProfile
	Paths   PathPolicy
	Plan    PlanProfile
	Tree    TreeProfile
	Gen     GenProfile
	Check   CheckerProfile
	Trace   TraceProfile
	Feature FeatureProfile
}

type CallProfile struct {
	SubCalls        []string
	ChoiceCalls     []string
	DirOnlyCalls    []string
	FileOnlyCalls   []string
	FileOrDirCalls  []string
	FdRequiredCalls []string
	// Root path-intent tables used by BasePathIsFile. They are narrower than
	// FileOnlyCalls/DirOnlyCalls: fsync/fdatasync have no type intent in the
	// HMDFS table, while link requires a regular-file target and symlink may
	// target either type.
	TargetFileCalls []string
	TargetDirCalls  []string
	// Conflict-weight classes for the DCT initial weights. Exact-name
	// matches (read must not match pread64).
	NamespaceCalls    []string
	DataModCalls      []string
	DataObserverCalls []string
	RootCalls         []string
	VariantCalls      []string
	CausalRootCalls   []string
}

type EventProfile struct {
	SupportsSameInode bool
	// PathFromTracer: the wire event carries a resolved path (GlusterFS
	// 1228-byte events). HMDFS/NFS use call/fd/fsMd path resolution.
	PathFromTracer bool
	// ExtendedFuncs: FuncIDs 16..20 (link/symlink/readlink/xattr) exist.
	ExtendedFuncs bool
	// SizeFromTracer: offset-function Size comes from ev.Size (HMDFS).
	// GlusterFS/NFS must use the FileTree baseline instead.
	SizeFromTracer bool
}

type PathPolicy struct {
	RootPrefix       string
	SameParentRename bool
	MaxDepth         int
	MaxClientNum     int
}

type PlanProfile struct {
	DCTRootCalls    []string
	DCTVariantCalls []string
	CausalRootCalls []string
	// Directed-plan call lists and dual-path gate. HMDFS keeps the old global
	// lists and leaves the gate false; GlusterFS enables link/symlink/readlink
	// causal planning. The coverage board reads the same gate, so plannable and
	// the planner cannot diverge on whether dual-path cells are constructible.
	DirectedRootCalls     []string
	DirectedVariantCalls  []string
	DualPathCausalEnabled bool
	// PathStateTracking models successful in-program unlink/rmdir/rename and
	// only successful creators in fresh-path helpers. HMDFS keeps the legacy
	// approximation; GlusterFS and future link-capable profiles set true.
	PathStateTracking bool
}

type TreeProfile struct {
	Prefix string
}

type GenProfile struct {
	Stash      bool
	Dcache     bool
	Fsops      bool
	ClientOnly bool
}

type CheckerProfile struct {
	SymlinkPath     bool
	FullType        bool
	WeakNlink       bool
	DiagnosticMtime bool
	UserXattrsOnly  bool
}

type TraceProfile struct {
	Name string
}

type FeatureProfile struct {
	Stash          bool
	Dcache         bool
	Persistence    bool
	C2san          bool
	NetFailure     bool
	NodeCrash      bool
	ServerPrograms bool
	// V1Planner enables the GlusterFS-style DCT/coverage/directed planner
	// table (NFS shares it). HMDFS keeps its legacy planner.
	V1Planner bool
	// DagFeedback / CoverageBoard gate the shared feedback pipeline
	// (HMDFS/GlusterFS/NFS all true).
	DagFeedback   bool
	CoverageBoard bool
}

var GlusterfsSubCalls = []string{
	"open", "read", "write", "close", "stat", "pread64", "pwrite64",
	"fsync", "fdatasync", "truncate", "getdents64", "rename", "mkdir",
	"rmdir", "creat", "unlink", "chmod", "link", "symlink", "readlink",
	"getxattr", "setxattr",
}

var GlusterfsRootCalls = []string{
	"open", "read", "write", "pread64", "pwrite64", "fsync", "fdatasync",
	"truncate", "mkdir", "rmdir", "creat", "unlink", "rename", "chmod",
	"stat", "getdents64", "link", "symlink", "setxattr",
}

var GlusterfsVariantCalls = append(append([]string{}, GlusterfsRootCalls...),
	"getxattr", "readlink")

// GlusterfsCausalRootCalls is the C1/normal directed root allowlist. rmdir is
// intentionally absent: it remains a DCT/model root, a C2 variant and a C1
// anchor, but its empty-dir Success and ENOTEMPTY Failure root forms are not
// both implemented in the fixed-root planner.
var GlusterfsCausalRootCalls = []string{
	"open", "read", "write", "pread64", "pwrite64", "truncate", "stat",
	"chmod", "fsync", "fdatasync", "getdents64", "unlink", "mkdir",
	"creat", "rename", "link", "symlink", "setxattr",
}

// GlusterfsChoiceCalls is the DCT root-choice allowlist: the 19 v1 roots plus
// close as a legal bias source. chooseRootCallName never returns close, so the
// selectable roots stay at 19.
var GlusterfsChoiceCalls = append(append([]string{}, GlusterfsRootCalls...), "close")

// GlusterfsDirectedVariantCalls is the v1 C2 variant list. link/symlink and
// readlink are gated by PlanProfile.DualPathCausalEnabled at planning time;
// readlink additionally requires root=symlink.
var GlusterfsDirectedVariantCalls = []string{
	"open", "stat", "chmod", "fsync", "fdatasync", "getdents64",
	"read", "write", "pread64", "pwrite64", "truncate", "rmdir", "rename",
	"unlink", "mkdir", "creat", "link", "symlink", "readlink",
	"getxattr", "setxattr",
}

// OrangeFS v1 (pvfs2fuse) supports 19 syscalls: GlusterFS's 22-call surface
// minus hardlink (link) and xattrs (getxattr/setxattr), which pvfs2fuse does
// not implement.
var OrangefsSubCalls = []string{
	"open", "read", "write", "close", "stat", "pread64", "pwrite64",
	"fsync", "fdatasync", "truncate", "getdents64", "rename", "mkdir",
	"rmdir", "creat", "unlink", "chmod", "symlink", "readlink",
}

var OrangefsRootCalls = []string{
	"open", "read", "write", "pread64", "pwrite64", "fsync", "fdatasync",
	"truncate", "mkdir", "rmdir", "creat", "unlink", "rename", "chmod",
	"stat", "getdents64", "symlink",
}

var OrangefsVariantCalls = append(append([]string{}, OrangefsRootCalls...),
	"readlink")

var OrangefsCausalRootCalls = []string{
	"open", "read", "write", "pread64", "pwrite64", "truncate", "stat",
	"chmod", "fsync", "fdatasync", "getdents64", "unlink", "mkdir",
	"creat", "rename", "symlink",
}

var OrangefsChoiceCalls = append(append([]string{}, OrangefsRootCalls...), "close")

var OrangefsDirectedVariantCalls = []string{
	"open", "stat", "chmod", "fsync", "fdatasync", "getdents64",
	"read", "write", "pread64", "pwrite64", "truncate", "rmdir", "rename",
	"unlink", "mkdir", "creat", "symlink", "readlink",
}

var hmdfsProfile = &DFSProfile{
	Name: "hmdfs",
	Calls: CallProfile{
		SubCalls:          FsopsSubCalls,
		ChoiceCalls:       FsopsChoiceCalls,
		DirOnlyCalls:      DirOnlyCalls,
		FileOnlyCalls:     FileOnlyCalls,
		FileOrDirCalls:    FileOrDirCalls,
		FdRequiredCalls:   FdRequiredCalls,
		TargetFileCalls:   []string{"creat", "truncate", "read", "write", "pread64", "pwrite64", "unlink"},
		TargetDirCalls:    []string{"mkdir", "rmdir", "getdents64"},
		NamespaceCalls:    []string{"mkdir", "rmdir", "creat", "unlink", "rename"},
		DataModCalls:      []string{"write", "pwrite64", "truncate", "fsync", "fdatasync"},
		DataObserverCalls: []string{"read", "pread64", "stat", "getdents64", "chmod"},
		CausalRootCalls:   causalRootCalls,
	},
	Events: EventProfile{SupportsSameInode: true, PathFromTracer: false,
		ExtendedFuncs: false, SizeFromTracer: true},
	Paths: PathPolicy{RootPrefix: MergeViewPrefix, SameParentRename: true},
	Plan: PlanProfile{
		DCTRootCalls: FsopsSubCalls, DCTVariantCalls: FsopsSubCalls,
		CausalRootCalls:   causalRootCalls,
		DirectedRootCalls: directedRootCalls, DirectedVariantCalls: directedVariantCalls,
		DualPathCausalEnabled: false,
		PathStateTracking:     false,
	},
	Tree:  TreeProfile{Prefix: MergeViewPrefix},
	Gen:   GenProfile{Stash: true, Dcache: true, Fsops: true, ClientOnly: false},
	Check: CheckerProfile{SymlinkPath: true, FullType: false, WeakNlink: true, DiagnosticMtime: true, UserXattrsOnly: true},
	Trace: TraceProfile{Name: "hmdfs"},
	Feature: FeatureProfile{
		Stash: true, Dcache: true, Persistence: true, C2san: false,
		NetFailure: true, NodeCrash: true, ServerPrograms: false,
		DagFeedback: true, CoverageBoard: true,
	},
}

var glusterfsProfile = &DFSProfile{
	Name: "glusterfs",
	Calls: CallProfile{
		SubCalls:          GlusterfsSubCalls,
		ChoiceCalls:       GlusterfsChoiceCalls,
		DirOnlyCalls:      []string{"mkdir", "rmdir", "getdents64"},
		FileOnlyCalls:     []string{"creat", "truncate", "pread64", "pwrite64", "read", "write", "fsync", "fdatasync", "unlink", "link", "symlink", "readlink"},
		FileOrDirCalls:    []string{"open", "stat", "chmod", "rename", "getxattr", "setxattr"},
		FdRequiredCalls:   []string{"read", "write", "pread64", "pwrite64", "fsync", "fdatasync", "getdents64", "close"},
		TargetFileCalls:   []string{"creat", "truncate", "read", "write", "pread64", "pwrite64", "fsync", "fdatasync", "unlink", "link"},
		TargetDirCalls:    []string{"mkdir", "rmdir", "getdents64"},
		NamespaceCalls:    []string{"mkdir", "rmdir", "creat", "unlink", "rename", "link", "symlink"},
		DataModCalls:      []string{"write", "pwrite64", "truncate", "fsync", "fdatasync", "setxattr"},
		DataObserverCalls: []string{"read", "pread64", "stat", "getdents64", "chmod", "readlink", "getxattr"},
		RootCalls:         GlusterfsRootCalls,
		VariantCalls:      GlusterfsVariantCalls,
		CausalRootCalls:   GlusterfsCausalRootCalls,
	},
	Events: EventProfile{SupportsSameInode: false, PathFromTracer: true,
		ExtendedFuncs: true, SizeFromTracer: false},
	Paths: PathPolicy{RootPrefix: "", SameParentRename: false, MaxClientNum: 3},
	Plan: PlanProfile{
		DCTRootCalls: GlusterfsRootCalls, DCTVariantCalls: GlusterfsVariantCalls,
		CausalRootCalls:       GlusterfsCausalRootCalls,
		DirectedRootCalls:     GlusterfsCausalRootCalls,
		DirectedVariantCalls:  GlusterfsDirectedVariantCalls,
		DualPathCausalEnabled: true,
		PathStateTracking:     true,
	},
	Tree:  TreeProfile{Prefix: ""},
	Gen:   GenProfile{Stash: false, Dcache: false, Fsops: true, ClientOnly: true},
	Check: CheckerProfile{SymlinkPath: true, FullType: true, WeakNlink: true, DiagnosticMtime: true, UserXattrsOnly: true},
	Trace: TraceProfile{Name: "glusterfs"},
	Feature: FeatureProfile{
		Stash: false, Dcache: false, Persistence: false, C2san: false,
		NetFailure: false, NodeCrash: false, ServerPrograms: true,
		V1Planner: true, DagFeedback: true, CoverageBoard: true,
	},
}

var dfsProfiles = map[string]*DFSProfile{
	"hmdfs":     hmdfsProfile,
	"glusterfs": glusterfsProfile,
	"nfs":       nfsProfile,
	"orangefs":  orangefsProfile,
}

var orangefsProfile = &DFSProfile{
	Name: "orangefs",
	Calls: CallProfile{
		SubCalls:          OrangefsSubCalls,
		ChoiceCalls:       OrangefsChoiceCalls,
		DirOnlyCalls:      []string{"mkdir", "rmdir", "getdents64"},
		FileOnlyCalls:     []string{"open", "creat", "truncate", "pread64", "pwrite64", "read", "write", "fsync", "fdatasync", "unlink", "symlink", "readlink"},
		FileOrDirCalls:    []string{"stat", "chmod", "rename"},
		FdRequiredCalls:   []string{"read", "write", "pread64", "pwrite64", "fsync", "fdatasync", "getdents64", "close"},
		TargetFileCalls:   []string{"open", "creat", "truncate", "read", "write", "pread64", "pwrite64", "fsync", "fdatasync", "unlink"},
		TargetDirCalls:    []string{"mkdir", "rmdir", "getdents64"},
		NamespaceCalls:    []string{"mkdir", "rmdir", "creat", "unlink", "rename", "symlink"},
		DataModCalls:      []string{"write", "pwrite64", "truncate", "fsync", "fdatasync"},
		DataObserverCalls: []string{"read", "pread64", "stat", "getdents64", "chmod", "readlink"},
		RootCalls:         OrangefsRootCalls,
		VariantCalls:      OrangefsVariantCalls,
		CausalRootCalls:   OrangefsCausalRootCalls,
	},
	Events: EventProfile{SupportsSameInode: false, PathFromTracer: true,
		ExtendedFuncs: true, SizeFromTracer: false},
	Paths: PathPolicy{RootPrefix: "", SameParentRename: false, MaxClientNum: 3},
	Plan: PlanProfile{
		DCTRootCalls: OrangefsRootCalls, DCTVariantCalls: OrangefsVariantCalls,
		CausalRootCalls:       OrangefsCausalRootCalls,
		DirectedRootCalls:     OrangefsCausalRootCalls,
		DirectedVariantCalls:  OrangefsDirectedVariantCalls,
		DualPathCausalEnabled: true,
		PathStateTracking:     true,
	},
	Tree:  TreeProfile{Prefix: ""},
	Gen:   GenProfile{Stash: false, Dcache: false, Fsops: true, ClientOnly: true},
	Check: CheckerProfile{SymlinkPath: true, FullType: true, WeakNlink: true, DiagnosticMtime: true, UserXattrsOnly: false},
	Trace: TraceProfile{Name: "orangefs"},
	Feature: FeatureProfile{
		Stash: false, Dcache: false, Persistence: false, C2san: false,
		NetFailure: false, NodeCrash: false, ServerPrograms: true,
		V1Planner: true, DagFeedback: true, CoverageBoard: true,
	},
}

var nfsProfile = &DFSProfile{
	Name:  "nfs",
	Calls: glusterfsProfile.Calls,
	Events: EventProfile{SupportsSameInode: false, PathFromTracer: false,
		ExtendedFuncs: true, SizeFromTracer: false},
	Paths: glusterfsProfile.Paths,
	Plan:  glusterfsProfile.Plan,
	Tree:  TreeProfile{Prefix: ""},
	Gen:   GenProfile{Stash: false, Dcache: false, Fsops: true, ClientOnly: true},
	Check: CheckerProfile{SymlinkPath: true, FullType: true, WeakNlink: false,
		DiagnosticMtime: false, UserXattrsOnly: true},
	Trace: TraceProfile{Name: "nfs"},
	Feature: FeatureProfile{
		Stash: false, Dcache: false, Persistence: false, C2san: false,
		NetFailure: false, NodeCrash: false, ServerPrograms: true,
		V1Planner: true, DagFeedback: true, CoverageBoard: true,
	},
}

func ProfileForName(name string) *DFSProfile {
	if p := dfsProfiles[name]; p != nil {
		return p
	}
	return nil
}

func (c *Hmdfs_config) ProfileOrDefault() *DFSProfile {
	if c != nil && c.Profile != nil {
		return c.Profile
	}
	if c != nil {
		if p := ProfileForName(c.DfsName); p != nil {
			return p
		}
	}
	return hmdfsProfile
}

func NewFileTreeForConfig(c *Hmdfs_config) *FileTree {
	prefix := MergeViewPrefix
	if c != nil {
		if c.Profile != nil {
			prefix = c.Profile.Tree.Prefix
		} else if c.RootPrefix != "" || c.DfsName == "glusterfs" ||
			c.DfsName == "nfs" || c.DfsName == "orangefs" {
			prefix = c.RootPrefix
		}
	}
	return NewFileTreeWithPrefix(prefix)
}

// NamespacePrefix returns the namespace root used by this config. An empty
// result is valid for GlusterFS; HMDFS and legacy zero-value configs use
// merge_view/.
func (c *Hmdfs_config) NamespacePrefix() string {
	if c == nil {
		return MergeViewPrefix
	}
	if c.Profile != nil {
		return c.Profile.Tree.Prefix
	}
	if c.DfsName == "glusterfs" || c.DfsName == "nfs" || c.DfsName == "orangefs" {
		return ""
	}
	return MergeViewPrefix
}

// ClientView returns the client programs without mutating server slots.
func (c *Hmdfs_config) ClientView(ps []*Prog) []*Prog {
	if c == nil || c.Serv_num <= 0 || c.Serv_num >= len(ps) {
		return ps
	}
	return ps[c.Serv_num:]
}

// RootProg returns the first client program, or nil when malformed.
func (c *Hmdfs_config) RootProg(ps []*Prog) *Prog {
	view := c.ClientView(ps)
	if len(view) == 0 {
		return nil
	}
	return view[0]
}

func (c *Hmdfs_config) ClientProgIdx(clientIdx int) int {
	if c == nil {
		return clientIdx
	}
	return c.Serv_num + clientIdx
}

func (c *Hmdfs_config) ClientIdx(progIdx int) int {
	if c == nil {
		return progIdx
	}
	return progIdx - c.Serv_num
}

func (c *Hmdfs_config) IsDirOnlyCall(name string) bool {
	return profileCallListContains(c.ProfileOrDefault().Calls.DirOnlyCalls, name)
}

func (c *Hmdfs_config) IsFileOnlyCall(name string) bool {
	return profileCallListContains(c.ProfileOrDefault().Calls.FileOnlyCalls, name)
}

func (c *Hmdfs_config) IsFileOrDirCall(name string) bool {
	return profileCallListContains(c.ProfileOrDefault().Calls.FileOrDirCalls, name)
}

// TargetConstraint returns the node type a call's path argument must have for
// dual-path generation. It intentionally differs from the coarse FileOnlyCalls
// classification: symlink targets and readlink linkpaths may be any type,
// while link still requires a regular-file target.
func (p *DFSProfile) TargetConstraint(callName string) int {
	switch callName {
	case "link":
		return relTargetFile
	case "symlink", "readlink":
		return relTargetAny
	}
	if p == nil {
		p = hmdfsProfile
	}
	if profileCallListContains(p.Calls.FileOnlyCalls, callName) {
		return relTargetFile
	}
	if profileCallListContains(p.Calls.DirOnlyCalls, callName) {
		return relTargetDir
	}
	return relTargetAny
}

// BasePathIsFile mirrors basePathIsFile with profile root-intent tables
// instead of the historical HMDFS switch.
func (p *DFSProfile) BasePathIsFile(ft *FileTree, rootCallName, basePath string) bool {
	if p == nil {
		p = hmdfsProfile
	}
	if profileExactListContains(p.Calls.TargetDirCalls, rootCallName) {
		return false
	}
	if profileExactListContains(p.Calls.TargetFileCalls, rootCallName) {
		return true
	}
	return !isDirPath(ft, basePath)
}

func profileCallListContains(list []string, name string) bool {
	for _, n := range list {
		if strings.Contains(name, n) {
			return true
		}
	}
	return false
}

// DirectedRootCalls returns the profile's directed/C1 root allowlist.
func (p *DFSProfile) DirectedRootCalls() []string {
	if p != nil && len(p.Plan.DirectedRootCalls) > 0 {
		return p.Plan.DirectedRootCalls
	}
	return directedRootCalls
}

// DirectedVariantCalls returns the profile's directed/C2 variant allowlist.
func (p *DFSProfile) DirectedVariantCalls() []string {
	if p != nil && len(p.Plan.DirectedVariantCalls) > 0 {
		return p.Plan.DirectedVariantCalls
	}
	return directedVariantCalls
}

// DualPathCausalEnabled gates causal link/symlink/readlink insertion. v1
// leaves it false until the FUSE trace is stable.
func (p *DFSProfile) DualPathCausalEnabled() bool {
	return p != nil && p.Plan.DualPathCausalEnabled
}

// TracksPathState reports whether fresh-path helpers model successful
// in-program deletions/renames and skip failed creators.
func (p *DFSProfile) TracksPathState() bool {
	return p != nil && p.Plan.PathStateTracking
}
