package prog

import (
	"math/rand"
	"strings"
	"sync"
)

// Directed coverage (Phase 1): the feedback DAG pair bit is already a hash of
// (Temporal, PathRel, featuresOf(A), featuresOf(B)) — see hashPair — so this
// board re-materializes that structure from each novel pair and keeps a
// structured record of which cells have been discovered. The selection side
// (chooseVariant) can then bias toward combos whose plannable cells are still
// uncovered ("directed" picks), instead of learning weights from a signal that
// is too sparse to be learnable at the observed volume.
//
// The board is process-global (not per-Proc LCS): the throwaway LCS used by
// from-scratch generation shares the same discovery state. It starts empty on
// every fresh run and is filled by novel pairs only.

// cellRole is the A-side role of a link/symlink cell. The zero value covers
// ordinary cells and the link/symlink target role; only the program-local
// linkpath role needs an explicit value because it is HB-only and would
// otherwise share the role-free CC cell with the target role.
type cellRole uint8

const (
	cellRoleNone cellRole = iota
	cellRoleLinkPath
	cellRoleSymlinkLinkPath
	cellRoleCount
)

// roleCellCounts keeps per-role temporal counts. The fixed array avoids a map
// allocation on the per-pair cellInModel/cellInPlannable path.
type roleCellCounts [cellRoleCount][2]int

func (rc roleCellCounts) total() [2]int {
	var out [2]int
	for role := cellRole(0); role < cellRoleCount; role++ {
		out[0] += rc[role][0]
		out[1] += rc[role][1]
	}
	return out
}

func linkPathCellRole(call string) cellRole {
	switch call {
	case "link":
		return cellRoleLinkPath
	case "symlink":
		return cellRoleSymlinkLinkPath
	}
	return cellRoleNone
}

func linkPathCellRoleForVertex(v *DAGVertex) cellRole {
	if v == nil {
		return cellRoleNone
	}
	switch v.FuncID {
	case FuncLink:
		return cellRoleLinkPath
	case FuncSymlink:
		return cellRoleSymlinkLinkPath
	}
	return linkPathCellRole(v.CallName)
}

func isLinkPathCellRole(role cellRole) bool {
	return role == cellRoleLinkPath || role == cellRoleSymlinkLinkPath
}

// cellRoleSet is a fixed-size role list: at most target/linkpath, so hot-path
// callers never allocate.
type cellRoleSet struct {
	roles [2]cellRole
	n     int
}

// cellRolesForCombo returns the A-side roles a combo can produce. Readlink is
// a single linkpath-follower role; link/symlink roots can be observed at the
// target (default) and at the program-local linkpath (HB only).
func cellRolesForCombo(ck comboKey) cellRoleSet {
	switch ck.Root {
	case "link":
		if ck.Variant == "readlink" {
			// readlink only follows a symlink root.
			return cellRoleSet{}
		}
		return cellRoleSet{
			roles: [2]cellRole{cellRoleNone, cellRoleLinkPath},
			n:     2,
		}
	case "symlink":
		if ck.Variant == "readlink" {
			if ck.Rel != PathSame {
				return cellRoleSet{}
			}
			return cellRoleSet{
				roles: [2]cellRole{cellRoleSymlinkLinkPath},
				n:     1,
			}
		}
		return cellRoleSet{
			roles: [2]cellRole{cellRoleNone, cellRoleSymlinkLinkPath},
			n:     2,
		}
	}
	return cellRoleSet{
		roles: [2]cellRole{cellRoleNone},
		n:     1,
	}
}

func cellRoleAllowedForCombo(ck comboKey, role cellRole) bool {
	roles := cellRolesForCombo(ck)
	for i := 0; i < roles.n; i++ {
		if roles.roles[i] == role {
			return true
		}
	}
	return false
}

// pairCellRole derives the A-side role from the role paths already selected by
// ExtractPairs. A link/symlink HB A pair at the target is the default role; the
// linkpath role is the explicit one. C1 anchor and C2 root pairs share this
// identity, so the same cell can be covered by either planner layer.
func pairCellRole(p *DAGPair) cellRole {
	if p == nil || p.A == nil || !isLinkSymlinkVertex(p.A) ||
		p.Temporal != TemporalHB {
		return cellRoleNone
	}
	target := prePath(p.A)
	if target == "" {
		target = p.A.Path
	}
	if target != "" && pairAPath(p) != target {
		return linkPathCellRoleForVertex(p.A)
	}
	return cellRoleNone
}

// cellKey is the structured identity of one feedback cell of a DAG pair.
type cellKey struct {
	Root     string
	Variant  string
	Rel      PathRelation
	Temporal TemporalRel
	RetA     RetBucket
	RetB     RetBucket
	OffB     uint64
	PersistB bool
	DepthB   uint64
	TypeB    bool // true: B is a directory
	Role     cellRole
}

// comboKey identifies a DCT (root, variant, relation) combination.
type comboKey struct {
	Root    string
	Variant string
	Rel     PathRelation
}

// shapeDrainKey identifies one (combo, A-side event context) pair for the
// Direction 3 shape-drain memo. The A context is the root's func class plus
// the base path's depth/type/persist margins; the exact path string is
// deliberately not part of the key (fresh names vary, margins do not).
type shapeDrainKey struct {
	Combo    comboKey
	AFunc    uint32
	ADepth   uint64
	AIsDir   bool
	APersist bool
}

// shapeDrainEntry memoizes one shapeDrained outcome at the board's shape
// epoch: shapes only grow, so an outcome stays valid until a new shape
// arrives (epoch change) or the board resets.
type shapeDrainEntry struct {
	Epoch   uint64
	Drained bool
}

// coverageBoard has three layers:
//
//	observed  - discovered + knownShapes. Every first sighting is recorded,
//	            including cells outside the static model. This ledger is never
//	            gated by the model or by planner reachability.
//	model     - producible + found. A finite static estimate of naturally
//	            reachable cells, used only for bounded diagnostics (model=,
//	            outModel=). It is not a completeness claim.
//	plannable - plannable + plannableFound. Generic directed-pair forms that
//	            FailurePolicy and the directed planner actively construct.
//	            comboKey.Root is the A-side call and may be a root or anchor;
//	            root-directed views apply DirectedRootCalls separately.
//
// The per-temporal arrays are indexed by TemporalRel (HB=0, CC=1). All fields
// are guarded by mu.
type coverageBoard struct {
	mu             sync.RWMutex
	discovered     map[cellKey]int
	producible     map[comboKey]roleCellCounts // model: producible cells per role/temporal
	found          map[comboKey]roleCellCounts // model: discovered cells per role/temporal
	plannable      map[comboKey]roleCellCounts // directed pair: constructible cells per role/temporal
	plannableFound map[comboKey]roleCellCounts // directed pair: discovered cells per role/temporal
	knownShapes    map[uint64]bool             // observed event shapes (call-name agnostic)
	// shapeEpoch increments on every newly observed shape; shapeDrainCache
	// entries are valid only at the epoch they were written, since shapes
	// never disappear within a board generation. The cache is replaced
	// wholesale when the epoch advances (and on reset), so it only ever holds
	// live entries.
	shapeEpoch      uint64
	shapeDrainCache map[shapeDrainKey]shapeDrainEntry
	profile         *DFSProfile // per-run call-name/func classifier
	persistDir      string
	persistBucket   uint64  // depth bucket of the persist dir (persist = path prefix)
	depths          [4]bool // depth buckets present in the initial tree
	dualPath        bool    // snapshot of profile.DualPathCausalEnabled at init
	ready           bool

	directedPicks    uint64
	directedScoreSum uint64

	// Combo-level unreachable accounting (pick-time, no execution plumbing):
	// directedAttempts/resolveMark/foundSnapshot track a combo's directed
	// picks, the attempt mark of its last resolution window, and its found
	// count at that mark; unreachable drops the combo from directed selection.
	directedAttempts map[comboKey]int
	resolveMark      map[comboKey]int
	foundSnapshot    map[comboKey]int
	unreachable      map[comboKey]bool

	// Cell-level directed accounting (Phase 2b): cellAttempts counts the
	// consecutive planned executions of a concrete cell that did not match;
	// cellUnreachable drops the cell from the 2b enumeration pool once the
	// threshold is reached. A hit, or a fresh discovery of the cell, clears
	// both. cellSuppressed counts the currently cell-suppressed cells per
	// combo, so rootDirectedPotentials can answer the 2b-available potential in O(1)
	// and skip fully suppressed combos immediately (the combo-level unreachable
	// ledger only retires them after blind Direction-3 picks). cellPlans/hits/
	// misses/noPlans/insertFails are the directCell diagnostics (cellPlans
	// counts cells, cellBatches counts insertion units); cellCfgErrs counts
	// precondition/config anomalies.
	cellAttempts    map[cellKey]int
	cellUnreachable map[cellKey]bool
	cellSuppressed  map[comboKey]int
	cellPlans       uint64
	cellBatches     uint64
	cellHits        uint64
	cellMisses      uint64
	cellNoPlans     uint64
	cellInsertFails uint64
	cellCfgErrs     uint64
	// Diagnostic splits of cellMisses and cellNoPlans. They never feed
	// planner decisions; they only make the aggregate counters attributable
	// during D3/D4. cellMissFreshSame counts executed fresh-fresh race plans
	// whose paired form was not observed; cellMissOther is every other miss.
	cellMissFreshSame   uint64
	cellMissOther       uint64
	cellNoPlanNoCombo   uint64
	cellNoPlanNoCell    uint64
	cellNoPlanEnumEmpty uint64
	cellNoPlanTree      uint64
}

var covBoard = &coverageBoard{
	discovered:       make(map[cellKey]int),
	producible:       make(map[comboKey]roleCellCounts),
	found:            make(map[comboKey]roleCellCounts),
	plannable:        make(map[comboKey]roleCellCounts),
	plannableFound:   make(map[comboKey]roleCellCounts),
	knownShapes:      make(map[uint64]bool),
	shapeDrainCache:  make(map[shapeDrainKey]shapeDrainEntry),
	directedAttempts: make(map[comboKey]int),
	resolveMark:      make(map[comboKey]int),
	foundSnapshot:    make(map[comboKey]int),
	unreachable:      make(map[comboKey]bool),
	cellAttempts:     make(map[cellKey]int),
	cellUnreachable:  make(map[cellKey]bool),
	cellSuppressed:   make(map[comboKey]int),
}

// directedBiasProb is the probability that a variant selection is driven by
// the coverage board instead of the static-weight sampler; the remaining 25%
// is the stochastic tail (Phase 3). It gates three things: the Direction 3
// potential roulette inside chooseVariant (generation side), the Phase 2b
// exact-plan dispatch in MutateFsopsWithDCT (mutation side, whose inner
// Direction 3 is disabled to avoid a double bias), and the statistical
// directed arms of the path/data group mutations.
const directedBiasProb = 0.75

// unreachableThreshold is the number of consecutive directed picks a combo may
// receive without its found count moving before it is marked unreachable (a
// directed attempt that produced nothing) and drops out of directed selection.
// Pick-time accounting: a discovery re-baselines the window immediately
// (recordPairs), so the effective rule is "threshold consecutive picks since
// the last produced cell"; a combo producing more often than that is never
// suppressed.
//
// Calibrated to 6 (from 8, 2026-10): one unit is one directed variant pick and
// one insertion event carries len(ps)-1 picks, so 6 is about three insertion
// events of exclusive attention; aimed at retiring dead combos during the
// late-run pool shrink instead of only at run end.
const unreachableThreshold = 6

// cellMissThreshold is the number of consecutive directed plans for one
// concrete cell that executed without matching before the cell is marked
// unreachable and drops out of the Phase 2b plan enumeration. A hit (or a
// fresh discovery of the cell) resets the counter.
//
// Calibrated to 4 (from 8, 2026-10): cell misses are diluted by the global
// pickable pool (a batch samples one seed uniformly among all uncovered
// cells), so the expected batches needed to retire one cell scale with the
// pool size; 4 makes retirement reachable within a run once the pool shrinks
// while keeping the wrong-retirement probability low. Recovery stays
// observation-only (or reset()) -- no tree/shape relaxation (V4-8).
const cellMissThreshold = 4

// freshSameCombo reports whether the fresh-fresh construction table has a
// form for (root, variant): both sides operate on the same freshly created
// path (freshSameForms in directed_plan.go). That table is a construction
// channel independent of the root/variant class rules, so those combos stay
// in the grid even when the class predicate below would exclude them.
func freshSameCombo(profile *DFSProfile, root, variant string) bool {
	for _, fp := range freshSameFormsFor(profile) {
		if fp.root == root && fp.variant == variant {
			return true
		}
	}
	return false
}

// comboStaticallyUnreachable reports whether no construction channel can
// produce any predicted cell of the (root, variant, rel) combo: the 2a/seed
// picker (eligible in distributed_choice.go) and the planner's existing-B and
// fresh-pass templates. The check is tree-independent and conservative:
// combos that are merely blocked by today's picker gates (e.g. mkdir
// Parent/Sibling under a file-typed root) or by the freshSame table stay in
// the grid. Only class-impossible cases are excluded:
//   - Same: the base type must match the variant's type (mkdir is dir-only);
//     a file base cannot host a dir-only target and vice versa,
//   - Parent: the target is always a directory, so file-only variants can
//     never produce their predicted cell,
//   - Child: a file base has no children.
//
// Sibling stays in the grid: it only needs a parent directory and is planned
// today (existing-dir B and the synthesized fresh B under a parent).
func comboStaticallyUnreachable(root, variant string, rel PathRelation) bool {
	return comboStaticallyUnreachableFor(hmdfsProfile, root, variant, rel)
}

func comboStaticallyUnreachableFor(profile *DFSProfile, root, variant string, rel PathRelation) bool {
	if profile == nil {
		profile = hmdfsProfile
	}
	switch rel {
	case PathSame:
		rRoot, rVar := profile.TargetConstraint(root), profile.TargetConstraint(variant)
		if rRoot == relTargetFile {
			return rVar == relTargetDir && !freshSameCombo(profile, root, variant)
		}
		if rRoot == relTargetDir {
			return rVar == relTargetFile && !freshSameCombo(profile, root, variant)
		}
		return false
	case PathParent:
		return profile.TargetConstraint(variant) == relTargetFile
	case PathChild:
		return profile.TargetConstraint(root) == relTargetFile
	}
	return false
}

// coverageBoardCallLists returns the root/variant call lists the coverage grid
// is built from. HMDFS has no explicit RootCalls/VariantCalls split, so it
// keeps using its full SubCalls set; GlusterFS uses the 19/21 v1 lists.
func coverageBoardCallLists(profile *DFSProfile) (roots, variants []string) {
	if profile != nil {
		roots = profile.Calls.RootCalls
		if len(roots) == 0 {
			roots = profile.Calls.SubCalls
		}
		variants = profile.Calls.VariantCalls
		if len(variants) == 0 {
			variants = profile.Calls.SubCalls
		}
	}
	if len(roots) == 0 {
		roots = FsopsSubCalls
	}
	if len(variants) == 0 {
		variants = FsopsSubCalls
	}
	return roots, variants
}

// InitCoverageBoard initializes the global coverage board from the run config
// (persistence dir + depth buckets present in the initial tree) and eagerly
// precomputes every combo's model- and plannable-cell counts. Idempotent: the
// first call wins so extra Procs cannot reset a shared board mid-run.
func InitCoverageBoard(hmcfg *Hmdfs_config) {
	if hmcfg == nil {
		return
	}
	b := covBoard
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.ready {
		return
	}
	b.persistDir = hmcfg.Persistence_dir
	b.profile = hmcfg.ProfileOrDefault()
	b.dualPath = b.profile != nil && b.profile.DualPathCausalEnabled()
	if b.persistDir != "" {
		b.persistBucket = DepthBucketOf(b.persistDir)
	}
	if hmcfg.FileTree != nil {
		hmcfg.FileTree.mu.RLock()
		for _, files := range hmcfg.FileTree.FilesByCid {
			for _, n := range files {
				b.depths[DepthBucketOf(n.FullPath)] = true
			}
		}
		for _, dirs := range hmcfg.FileTree.DirsByCid {
			for _, n := range dirs {
				b.depths[DepthBucketOf(n.FullPath)] = true
			}
		}
		hmcfg.FileTree.mu.RUnlock()
	}
	if b.depths == [4]bool{} {
		b.depths = [4]bool{false, true, true, true}
	}
	// PathNoRel is intentionally absent: unrelated pairs are dropped by
	// ExtractPairs (PathNone), so NoRel cells can never be observed; keeping
	// them in the grid inflates cover= and lets Direction-3 directed sampling
	// aim at unobservable combos. NoRel generation itself stays on the DCT
	// weighted path (lowest initial weight tier via relBaseOf).
	rels := []PathRelation{PathSame, PathParent, PathChild, PathSibling}
	roots, variants := coverageBoardCallLists(hmcfg.ProfileOrDefault())
	for _, root := range roots {
		for _, variant := range variants {
			for _, rel := range rels {
				ck := comboKey{Root: root, Variant: variant, Rel: rel}
				// Class-impossible combos (no construction channel can produce
				// any of their predicted cells) stay out of the grid entirely:
				// they must not inflate cover=/target or stay live for the
				// Directed pickers. This is a new scoring epoch (the target
				// denominator shrinks; cover= is not comparable across it).
				if comboStaticallyUnreachableFor(b.profile, root, variant, rel) {
					continue
				}
				b.producible[ck] = b.computeProducibleLocked(ck)
				b.plannable[ck] = b.computePlannableLocked(ck)
			}
		}
	}
	b.ready = true
}

// RecordCoveragePairs records the observed DAG pairs into the coverage board:
// every observation is offered and the board's own first-sighting ledgers
// (knownShapes / discovered / found) count each shape and cell once. Gating
// this on the globally deduped DAG novelty bits is wrong on both counts: the
// manager pre-seeds those bits on restart (a restarted process would never
// learn the persisted corpus shapes), and a novelty bit is a lossy 32-bit
// hash of call-name-agnostic features, so twin combos (write/pwrite64,
// open/creat) and plain hash collisions map to different cells but the same
// bit and would silently starve.
func RecordCoveragePairs(observedPairs []DAGPair) {
	covBoard.recordPairs(observedPairs)
}

// CoverageStats returns the model layer's (found cells, target cells). It is
// kept for compatibility; the observed ledger is
// CoverageLayerStats().ObservedCells and the actionable planner view is
// PlannableFound/PlannableTarget.
func CoverageStats() (found, target int) {
	return covBoard.coverStats()
}

// CoverageSnapshot is the three-layer coverage ledger:
//
//	Observed    - all distinct first-sighting cells (including out-of-model)
//	OutOfModel  - observed cells outside the model layer
//	Model*      - the finite natural-reachability estimate
//	Plannable*  - the generic directed-pair constructible set (A may be a
//	              root or an anchor)
//	RootPlannableTarget - the root-directed subset of PlannableTarget
//
// ModelOnly = ModelFound - PlannableFound is the number of observed cells that
// are naturally reachable but not actively planned (e.g. GlusterFS mkdir
// EEXIST); it is derived by the caller to keep the snapshot redundancy-free.
type CoverageSnapshot struct {
	ObservedCells       int
	ObservedShapes      int
	OutOfModel          int
	ModelFound          int
	ModelTarget         int
	PlannableFound      int
	PlannableTarget     int
	RootPlannableTarget int
}

// CoverageLayerStats returns one consistent snapshot of the three layers.
func CoverageLayerStats() CoverageSnapshot {
	return covBoard.layerStats()
}

// DirectedPickStats returns (directed pick count, summed potential score).
func DirectedPickStats() (picks, scoreSum uint64) {
	return covBoard.directedPickStats()
}

// UnreachableComboCount returns how many combos are currently unreachable.
func UnreachableComboCount() int {
	return covBoard.unreachableComboCount()
}

// CoverageBoardReady reports whether the board has been initialized.
func CoverageBoardReady() bool {
	return covBoard.isReady()
}

// DirectedPairPotential returns the uncovered directed-pair cell count of one
// combo. Root here is the A-side call name (a root or an anchor); this is the
// generic directed-pair view, not the root-directed subset.
func DirectedPairPotential(root, variant string, rel PathRelation) int {
	return covBoard.directedPairPotential(root, variant, rel)
}

// CoveragePotential is kept as a compatibility wrapper.
//
// Deprecated: use DirectedPairPotential for the directed-pair view, or the
// root-directed coverage APIs for root-role accounting.
func CoveragePotential(root, variant string, rel PathRelation) int {
	return DirectedPairPotential(root, variant, rel)
}

// DirectedCellStats returns the Phase 2b counters: directed cells inserted
// (one per batch variant), pending hits, pending misses, directed attempts
// that produced no plan, and batches that were built but failed to insert
// (they never executed, so never a miss).
func DirectedCellStats() (plans, hits, misses, noPlans, insertFails uint64) {
	return covBoard.cellStats()
}

// DirectedCellBreakdown is the diagnostic split of the aggregate directCell
// counters. It is observational only and never feeds planner or pending
// decisions.
type DirectedCellBreakdown struct {
	MissFreshSame   uint64
	MissOther       uint64
	NoPlanNoCombo   uint64
	NoPlanNoCell    uint64
	NoPlanEnumEmpty uint64
	NoPlanTree      uint64
}

// DirectedCellBreakdownStats returns the reason splits behind
// DirectedCellStats: fresh-fresh race misses vs other misses, and the noPlan
// causes (no live combo, no pickable cell, empty enumeration, empty tree).
func DirectedCellBreakdownStats() DirectedCellBreakdown {
	return covBoard.cellBreakdown()
}

// DirectedBatchStats returns the number of directed batches that entered
// execution; with DirectedCellStats().plans it gives the average batch fill.
func DirectedBatchStats() uint64 {
	return covBoard.batchStats()
}

// DirectedCfgErrCount returns the directed-pick precondition/config anomalies
// (planner inputs that should never occur, e.g. an empty or mismatched
// hmcfg.Cids). Kept out of the cell ledger.
func DirectedCfgErrCount() uint64 {
	return covBoard.cfgErrCount()
}

// CellUnreachableCount returns how many concrete cells are currently
// suppressed by the 2b miss accounting.
func CellUnreachableCount() int {
	return covBoard.cellUnreachableCount()
}

// NoteDirectedInsertFail records a directed plan that was built but failed to
// insert (generator/timing/recheck): it never executed and must not count as
// a cell miss.
func NoteDirectedInsertFail() {
	covBoard.noteDirectedInsertFail()
}

// NoteDirectedNoPlan records a directed attempt that found nothing to target
// (enumeration space saturated, tree too small, or every combo filtered).
func NoteDirectedNoPlan() {
	covBoard.noteDirectedNoPlan()
}

// NoteDirectedNoPlanReason records a directed attempt with no targetable plan
// and attributes it to the specific status returned by PickDirectedBatch.
func NoteDirectedNoPlanReason(status directedPlanStatus) {
	covBoard.noteDirectedNoPlanReason(status)
}

// NoteDirectedCfgErr records a directed attempt aborted by a precondition or
// config anomaly (see DirectedCfgErrCount).
func NoteDirectedCfgErr() {
	covBoard.noteDirectedCfgErr()
}

// ResetCoverageBoard clears the global board (test helper).
func ResetCoverageBoard() {
	covBoard.reset()
}

// cellInDomain reports whether the cell's depth bucket was present in the
// initial tree's domain. This is a layer-consistency constraint, not a target
// margin: model/plannable found counts must stay within the depth domain their
// grids were built from (computeCellCountLocked uses the same b.depths), so
// target-found can never go negative and the 2b enumerator cannot aim at cells
// the layer cannot count.
func (b *coverageBoard) cellInDomain(ck cellKey) bool {
	return b.depths[ck.DepthB]
}

// cellForm is one (offset, return, optional type) form of a variant call.
// The model layer expands a call into rets x offset buckets; the plannable
// layer uses the directed planner's own form table so the two cannot drift.
// hasType pins the B-side type for fresh-fresh race forms (which carry an
// explicit isDir); standalone forms leave the type dimension open.
type cellForm struct {
	off     uint64
	ret     RetBucket
	hasType bool
	isDir   bool
}

// modelFormsFor expands the model's static ret/offset tables for a call.
func modelFormsFor(profile *DFSProfile, call string) []cellForm {
	var forms []cellForm
	for _, ret := range producibleRetsFor(profile, call) {
		for _, off := range producibleOffBucketsForRet(call, ret) {
			forms = append(forms, cellForm{off: off, ret: ret})
		}
	}
	return forms
}

// plannableFormsFor returns the standalone/existing-object forms
// FailurePolicy/the directed planner actively construct:
//
//   - GlusterFS: the directedVariantKinds table itself (Success-only unless a
//     failure form is an explicit policy target: rmdir/rename ENOTEMPTY,
//     getxattr ENODATA, setxattr EEXIST). Fresh-fresh race forms are added by
//     plannableFreshSameFormsFor for the combos whose sole channel is
//     FreshSame;
//   - HMDFS: the model table, preserving the pre-plannable D3 behavior.
func plannableFormsFor(profile *DFSProfile, call string) []cellForm {
	if profile != nil && profile.Feature.V1Planner {
		kinds, ok := directedVariantKinds(call, profile)
		if !ok {
			return nil
		}
		forms := make([]cellForm, len(kinds))
		for i, kind := range kinds {
			forms[i] = cellForm{off: kind.bucket, ret: kind.retB}
		}
		return forms
	}
	return modelFormsFor(profile, call)
}

// freshSameCellFormsFor converts the fresh-fresh race forms of a combo into
// fixed-type cell forms.
func freshSameCellFormsFor(profile *DFSProfile, ck comboKey) []cellForm {
	var forms []cellForm
	for _, fp := range freshSameFormsFor(profile) {
		if fp.root == ck.Root && fp.variant == ck.Variant {
			forms = append(forms, cellForm{
				off: fp.off, ret: fp.ret, hasType: true, isDir: fp.isDir,
			})
		}
	}
	return forms
}

// plannableFreshSameFormsFor returns the fresh-fresh race forms when the combo
// is constructed only by the FreshSame pass. For GlusterFS creation roots
// (mkdir/creat) with PathSame, the ordinary existing-node and fresh-root
// passes cannot produce a Same cell: the root creates the path, and the
// variant observes a race outcome. The FreshSame matrix is therefore the
// combo's sole constructible-form source.
//
// HMDFS keeps its legacy per-variant form model (ok=false): its plannable is
// intentionally broad and must not change here.
func plannableFreshSameFormsFor(profile *DFSProfile, ck comboKey) ([]cellForm, bool) {
	if profile == nil || !profile.Feature.V1Planner {
		return nil, false
	}
	if ck.Rel != PathSame || (ck.Root != "mkdir" && ck.Root != "creat") {
		return nil, false
	}
	return freshSameCellFormsFor(profile, ck), true
}

// modelFormsForCombo expands the model layer's forms for a combo. GlusterFS
// creation-root Same combos add the fresh-fresh race forms that the per-variant
// model rets omit (rmdir/unlink ENOENT are naturally reachable only through the
// create/delete race, not as standalone existing-object failures). Forms
// already covered by the per-variant model are not duplicated.
func modelFormsForCombo(profile *DFSProfile, ck comboKey) ([]cellForm, []bool) {
	base := modelFormsFor(profile, ck.Variant)
	types := producibleTypesFor(profile, ck.Variant)
	if profile == nil || !profile.Feature.V1Planner ||
		ck.Rel != PathSame || (ck.Root != "mkdir" && ck.Root != "creat") {
		return base, types
	}
	type formKey struct {
		ret   RetBucket
		off   uint64
		isDir bool
	}
	seen := make(map[formKey]bool)
	for _, f := range base {
		for _, t := range types {
			seen[formKey{ret: f.ret, off: f.off, isDir: t}] = true
		}
	}
	for _, f := range freshSameCellFormsFor(profile, ck) {
		key := formKey{ret: f.ret, off: f.off, isDir: f.isDir}
		if seen[key] {
			continue
		}
		seen[key] = true
		base = append(base, f)
	}
	return base, types
}

// cellInForms reports whether a cell matches one of the forms. Open forms
// (hasType=false) match any type in typeList; fresh-fresh forms pin isDir.
func cellInForms(forms []cellForm, ck cellKey, typeList []bool) bool {
	for _, f := range forms {
		if f.ret != ck.RetB || f.off != ck.OffB {
			continue
		}
		if f.hasType {
			if f.isDir == ck.TypeB {
				return true
			}
			continue
		}
		for _, t := range typeList {
			if t == ck.TypeB {
				return true
			}
		}
	}
	return false
}

// directedPairComboEnabled is the role-agnostic combo-level construction gate.
// comboKey.Root is the A-side call name: it is a root call in root-directed
// planning and an anchor call in group/PathSet planning. This gate therefore
// only applies pair-wide restrictions (dual-path/readlink); root eligibility
// belongs to rootDirectedComboEnabled.
func (b *coverageBoard) directedPairComboEnabled(ck comboKey) bool {
	if b.profile == nil || !b.profile.Feature.V1Planner {
		return true
	}
	if !b.dualPath &&
		(ck.Root == "link" || ck.Root == "symlink" ||
			ck.Variant == "link" || ck.Variant == "symlink" ||
			ck.Variant == "readlink") {
		return false
	}
	return true
}

// rootDirectedComboEnabled additionally requires ck.Root to be a directed root
// call. It is used only by the root-directed planner/ledger; the generic
// directed-pair potential keeps accepting anchor calls such as rmdir.
func (b *coverageBoard) rootDirectedComboEnabled(ck comboKey) bool {
	if !b.directedPairComboEnabled(ck) {
		return false
	}
	if b.profile == nil {
		return true
	}
	return profileExactListContains(b.profile.DirectedRootCalls(), ck.Root)
}

// computeProducibleLocked computes the model layer's per-role temporal counts.
// The model keeps the natural-reachability upper bound; plannable applies the
// additional role/relation construction filter below.
func (b *coverageBoard) computeProducibleLocked(ck comboKey) roleCellCounts {
	forms, types := modelFormsForCombo(b.profile, ck)
	return b.roleCellCountsLocked(ck, forms, types, false)
}

// computePlannableLocked computes the planner layer's per-role temporal counts.
func (b *coverageBoard) computePlannableLocked(ck comboKey) roleCellCounts {
	if !b.directedPairComboEnabled(ck) {
		return roleCellCounts{}
	}
	if ck.Variant == "readlink" {
		// Directed readlink follows the symlink root's linkpath, so it is
		// constructible only under a symlink root and only as Same.
		if ck.Root != "symlink" || ck.Rel != PathSame {
			return roleCellCounts{}
		}
	}
	if forms, ok := plannableFreshSameFormsFor(b.profile, ck); ok {
		return b.roleCellCountsLocked(ck, forms, nil, true)
	}
	return b.roleCellCountsLocked(ck,
		plannableFormsFor(b.profile, ck.Variant),
		producibleTypesFor(b.profile, ck.Variant), true)
}

// cellRolePlannableRelAllowed filters linkpath-role relations the directed
// planner can actually construct. The model keeps the full natural-reachability
// upper bound; this filter is plannable-only.
//
// A fresh linkpath is a file/symlink entry:
//   - Parent: B can be the linkpath's parent directory;
//   - Sibling: B can share the linkpath's parent;
//   - Child: a fresh linkpath cannot act as a parent directory, and the planner
//     has no child B node for it;
//   - Same: a non-readlink B is an existing path, which cannot equal a fresh
//     linkpath. readlink is the one exception: its B is the root LinkPath.
func cellRolePlannableRelAllowed(ck comboKey, role cellRole) bool {
	if !isLinkPathCellRole(role) {
		return true
	}
	if ck.Variant == "readlink" {
		return ck.Rel == PathSame
	}
	return ck.Rel == PathParent || ck.Rel == PathSibling
}

// roleCellCountsLocked fills a combo's per-role temporal counts. The comboKey is
// deliberately role-free; role is a cell dimension, so target/linkpath roles
// still share one DCT combo and one root execution.
func (b *coverageBoard) roleCellCountsLocked(ck comboKey, forms []cellForm, typeList []bool, plannable bool) roleCellCounts {
	total := b.computeCellTotalLocked(forms, typeList)
	var out roleCellCounts
	roles := cellRolesForCombo(ck)
	for i := 0; i < roles.n; i++ {
		role := roles.roles[i]
		if plannable && !cellRolePlannableRelAllowed(ck, role) {
			continue
		}
		out[role] = temporalCellCountsForRole(ck, total, role)
	}
	return out
}

// depthMultiplierLocked returns the number of depth/persist combinations in
// the run's domain. The caller must hold mu.
func (b *coverageBoard) depthMultiplierLocked() int {
	var depthList []uint64
	for d := 0; d < 4; d++ {
		if b.depths[d] {
			depthList = append(depthList, uint64(d))
		}
	}
	// Non-persist cells exist at every domain bucket; persist cells only at
	// buckets >= the persist dir's own bucket.
	depthMult := len(depthList)
	if b.persistDir != "" {
		for _, d := range depthList {
			if d >= b.persistBucket {
				depthMult++
			}
		}
	}
	return depthMult
}

// temporalCellCounts applies the ExtractPairs modifier gates to a total number
// of B-side cells. The root's return bucket is pinned to Success (retA=1):
// directed cells target B-side margins with a working root, and this removes
// the root's ret multiplicity from the potential.
func temporalCellCounts(ck comboKey, total int) [2]int {
	rootMod := isModifierCall(ck.Root)
	variantMod := isModifierCall(ck.Variant)
	var hb, cc int
	switch {
	case rootMod:
		hb, cc = total, total
	case variantMod:
		hb, cc = 0, total
	default:
		// Neither side is a modifier: no pair can form.
	}
	if ck.Variant == "readlink" {
		// Directed readlink is HB-only; CC/ENOENT is a natural observation,
		// not a planned cell.
		if rootMod {
			hb = total
		} else {
			hb = 0
		}
		cc = 0
	}
	return [2]int{hb, cc}
}

// temporalCellCountsForRole applies the linkpath role's HB-only rule on top of
// the shared temporal gate. The target/default role keeps the existing CC+HB
// form; the linkpath role can only be observed when link/symlink is the HB A
// side, so its CC cell must never enter the model or plannable potential.
func temporalCellCountsForRole(ck comboKey, total int, role cellRole) [2]int {
	if isLinkPathCellRole(role) {
		return [2]int{total, 0}
	}
	return temporalCellCounts(ck, total)
}

// computeCellTotalLocked computes the number of B-side cells before the
// temporal modifier gate. Open forms (hasType=false) expand over typeList;
// pinned fresh-fresh forms contribute exactly one type each. The caller must
// hold mu.
func (b *coverageBoard) computeCellTotalLocked(forms []cellForm, typeList []bool) int {
	typeCount := 0
	for _, f := range forms {
		if f.hasType {
			typeCount++
		} else {
			typeCount += len(typeList)
		}
	}
	return typeCount * b.depthMultiplierLocked()
}

// computeCellCountLocked computes per-temporal cell counts arithmetically (no
// cell enumeration) for role-free callers.
func (b *coverageBoard) computeCellCountLocked(ck comboKey, forms []cellForm, typeList []bool) [2]int {
	return temporalCellCounts(ck, b.computeCellTotalLocked(forms, typeList))
}

// cellKeyOf maps a pair onto its coverage cell. persistDir is the run's
// persistence directory (hmcfg.Persistence_dir); the pure form is shared by
// the board's recordPairs and the Phase 2b post-execution pending matching.
func cellKeyOf(p *DAGPair, persistDir string) (cellKey, bool) {
	root, variant, temporal, ok := DagPairToVariant(p)
	if !ok {
		return cellKey{}, false
	}
	offB := offsetBucketOf(p.B)
	if p.B.RetBucket == RetENOENT && isOffsetCall(p.B.CallName) {
		// The model folds an offset call's ENOENT cells onto OffB=NA
		// (producibleOffBucketsForRet): the common failure is a lookup miss,
		// and a late setattr/open ENOENT must land in the same cell.
		offB = offsetBucketNA
	}
	bPath := pairBPath(p)
	ck := cellKey{
		Root:     root,
		Variant:  variant.CallName,
		Rel:      variant.PathRelation,
		Temporal: temporal,
		RetA:     p.A.RetBucket,
		RetB:     p.B.RetBucket,
		OffB:     offB,
		DepthB:   DepthBucketOf(bPath),
		TypeB:    pairPathIsDir(p.B, p.BPathType),
		PersistB: pathInDir(bPath, persistDir),
		Role:     pairCellRole(p),
	}
	return ck, true
}

// cellKeyOfLocked maps a novel pair onto its coverage cell. The caller must
// hold mu.
func (b *coverageBoard) cellKeyOfLocked(p *DAGPair) (cellKey, bool) {
	return cellKeyOf(p, b.persistDir)
}

func (b *coverageBoard) recordPairs(newPairs []DAGPair) {
	if len(newPairs) == 0 {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.ready {
		return
	}
	for i := range newPairs {
		p := &newPairs[i]
		// Event-shape ledger (call-name agnostic): the first sighting of a
		// shape is exactly the first novel feedback bit, so recording here
		// keeps the shape set complete while the fuzzer-side novelty unit
		// stays untouched.
		if p.A != nil && p.B != nil {
			shape := hashShape(p.Temporal, p.PathRel,
				featuresOfPairPath(p.A, pairAPath(p), b.persistDir, p.APathType),
				featuresOfPairPath(p.B, pairBPath(p), b.persistDir, p.BPathType))
			if !b.knownShapes[shape] {
				b.knownShapes[shape] = true
				b.shapeEpoch++
				// Old-epoch entries are already dead (the lookup requires an
				// epoch match), so drop them wholesale instead of letting them
				// linger until their key is touched again.
				b.shapeDrainCache = make(map[shapeDrainKey]shapeDrainEntry)
			}
		}
		ck, ok := b.cellKeyOfLocked(p)
		if !ok {
			continue
		}
		b.markDiscoveredLocked(ck)
	}
}

// markDiscoveredLocked records a sighting of cell ck: a first sighting clears
// the cell's directed-failure suppression and counts towards the combo's found
// ledger, while out-of-model observations still mark the exact cell discovered
// (without deflating the combo's potential below its undiscovered model
// cells). The caller must hold mu.
func (b *coverageBoard) markDiscoveredLocked(ck cellKey) {
	if b.discovered[ck] == 0 {
		// The cell demonstrably exists (Phase 2b accounting).
		delete(b.cellAttempts, ck)
		if b.cellUnreachable[ck] {
			delete(b.cellUnreachable, ck)
			fk := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
			if b.cellSuppressed[fk] > 0 {
				b.cellSuppressed[fk]--
				if b.cellSuppressed[fk] == 0 {
					delete(b.cellSuppressed, fk)
				}
			}
		}
		// Count a cell towards the combo only on first sight, only when the
		// root succeeded (the scored set pins retA=Success) and only inside
		// the layer's dimension tables. The observed ledger above is already
		// updated unconditionally; these two counters are bounded views.
		if ck.RetA == RetSuccess && b.cellInDomain(ck) {
			fk := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
			if b.cellInModel(ck) {
				f := b.found[fk]
				f[ck.Role][int(ck.Temporal)]++
				b.found[fk] = f
			}
			if b.cellInPlannable(ck) {
				f := b.plannableFound[fk]
				f[ck.Role][int(ck.Temporal)]++
				b.plannableFound[fk] = f
				// F1: a productive combo lifts its directed-failure
				// suppression and re-baselines its window, so it can re-enter
				// directed selection once new evidence arrives (tree growth,
				// the 2b planner, refreshed plannable tables). Model-only
				// observations must not lift a planner-dead combo.
				delete(b.unreachable, fk)
				b.directedAttempts[fk] = 0
				b.resolveMark[fk] = 0
				tot := f.total()
				b.foundSnapshot[fk] = tot[0] + tot[1]
			}
		}
	}
	b.discovered[ck]++
}

// cellInModel reports whether the cell lies inside the producible model: the
// combo is in the grid, its temporal form is producible (prod>0, e.g. an
// open(O_CREAT) event carries FuncCreate at the extractor level but the call
// name "open" is not a modifier, so its HB/CC pairs have no model cells), and
// RetB/OffB/TypeB are listed. OffB is checked against the ret-conditional
// table (producibleOffBucketsForRet): an offset-carrying call's ENOENT cells
// exist only at NA, where the failed-lookup event lands. The caller must hold
// b.mu.
func (b *coverageBoard) cellInModel(ck cellKey) bool {
	ckm := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
	if !cellRoleAllowedForCombo(ckm, ck.Role) {
		return false
	}
	if isLinkPathCellRole(ck.Role) && ck.Temporal != TemporalHB {
		return false
	}
	prod, ok := b.producible[ckm]
	if !ok {
		return false
	}
	if prod[ck.Role][int(ck.Temporal)] == 0 {
		return false
	}
	forms, types := modelFormsForCombo(b.profile, ckm)
	return cellInForms(forms, ck, types)
}

// cellInPlannable reports whether the cell lies inside the generic directed
// pair plannable layer: the combo is in the plannable grid, its temporal form
// is producible, and RetB/OffB/TypeB are among the planner's constructible
// forms. The A-side call may be a root or an anchor. HMDFS falls back to
// cellInModel so its legacy plannable == model behavior is exact; GlusterFS
// uses directedVariantKinds for standalone forms and the complete fresh-fresh
// race matrix for creation-root Same combos. The caller must hold b.mu.
func (b *coverageBoard) cellInPlannable(ck cellKey) bool {
	if b.profile == nil || !b.profile.Feature.V1Planner {
		return b.cellInModel(ck)
	}
	ckm := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
	if !b.directedPairComboEnabled(ckm) {
		return false
	}
	if !cellRoleAllowedForCombo(ckm, ck.Role) {
		return false
	}
	if !cellRolePlannableRelAllowed(ckm, ck.Role) {
		return false
	}
	if isLinkPathCellRole(ck.Role) && ck.Temporal != TemporalHB {
		return false
	}
	prod, ok := b.plannable[ckm]
	if !ok || prod[ck.Role][int(ck.Temporal)] == 0 {
		return false
	}
	if freshForms, ok := plannableFreshSameFormsFor(b.profile, ckm); ok {
		return cellInForms(freshForms, ck, nil)
	}
	return cellInForms(plannableFormsFor(b.profile, ck.Variant), ck,
		producibleTypesFor(b.profile, ck.Variant))
}

// cellInRootDirectedPlannable reports whether the cell belongs to the
// root-directed plannable subset. Unlike cellInPlannable, it requires the
// A-side call to be in the profile's DirectedRootCalls list. The caller must
// hold b.mu.
func (b *coverageBoard) cellInRootDirectedPlannable(ck cellKey) bool {
	ckm := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
	if !b.rootDirectedComboEnabled(ckm) {
		return false
	}
	return b.cellInPlannable(ck)
}

// shapesAllKnown reports whether every candidate shape of a planned cell is
// already known. The directed selection guard uses it to skip cells that can
// only reproduce event shapes the feedback already has; unknown board state
// keeps the plan (false).
func (b *coverageBoard) shapesAllKnown(shapes []uint64) bool {
	if len(shapes) == 0 {
		return false
	}
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return false
	}
	for _, s := range shapes {
		if !b.knownShapes[s] {
			return false
		}
	}
	return true
}

// cellShapeKnown reports whether every candidate event shape of one uncovered
// cell is already in the shape ledger, given the root call's A-side context
// (func class, base-path depth/type/persist margins) and the event-level path
// relation. Candidate shapes keep the cell's temporal form and enumerate the
// root's possible offset buckets; the root's ret is pinned to Success (the
// cell model counts successful roots only; failure shapes are injected by the
// generator independently). An unpredictable variant func class keeps the
// cell "unknown" (false). The caller must hold b.mu (shapeDrained holds the
// write lock).
func (b *coverageBoard) cellShapeKnown(cell cellKey, aFunc uint32, aDepth uint64, aIsDir, aPersist bool, rel PathRel) bool {
	bFuncs, ok := predictedEventFuncs(b.profile, cell.Variant, cell.TypeB, cell.RetB, cell.Temporal)
	if !ok {
		return false
	}
	for _, bFunc := range bFuncs {
		bf := packFeatures(bFunc, cell.RetB, cell.DepthB, cell.TypeB, cell.PersistB, cell.OffB)
		for _, off := range rootOffsetBuckets(cell.Root, false) {
			af := packFeatures(aFunc, RetSuccess, aDepth, aIsDir, aPersist, off)
			if !b.knownShapes[hashShape(cell.Temporal, rel, af, bf)] {
				return false
			}
		}
	}
	return true
}

// shapeDrained reports whether every uncovered cell of the combo can only
// reproduce event shapes the feedback already has, for the given root A-side
// context. It is the Direction 3 counterpart of the 2b shapeCovered guard:
// generation-side variant selection has the base path at hand, so the A
// context is derived directly instead of from a witness view. Conservative:
// an empty/unknown combo, an unknown relation, or the flags-ambiguous "open"
// variant all return false (the directed pick is kept). Outcomes are memoized
// per (combo, A context) at the current shapeEpoch; shapes only grow, so the
// memo is invalidated by epoch changes (reset() clears it). The mutation is
// done under the write lock: several proc goroutines run Direction 3
// concurrently on the shared board.
func (b *coverageBoard) shapeDrained(ck comboKey, aFunc uint32, aDepth uint64, aIsDir, aPersist bool, rel PathRel) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.shapeDrainedLocked(ck, aFunc, aDepth, aIsDir, aPersist, rel)
}

// shapeDrainedLocked is shapeDrained's body with the A context already
// materialized; the caller must hold b.mu (write lock). Keeping the A-context
// derivation (e.g. the base path's persist prefix) and the lookup in one
// critical section removes the window where a board reset could pair a stale
// margin flag with a new board state.
func (b *coverageBoard) shapeDrainedLocked(ck comboKey, aFunc uint32, aDepth uint64, aIsDir, aPersist bool, rel PathRel) bool {
	if rel == PathNone || ck.Variant == "open" {
		return false
	}
	if !b.ready {
		return false
	}
	prod, ok := b.plannable[ck]
	if !ok {
		return false
	}
	tot := prod.total()
	if tot[0] == 0 && tot[1] == 0 {
		return false
	}
	key := shapeDrainKey{Combo: ck, AFunc: aFunc, ADepth: aDepth, AIsDir: aIsDir, APersist: aPersist}
	if e, ok := b.shapeDrainCache[key]; ok && e.Epoch == b.shapeEpoch {
		return e.Drained
	}
	drained := true
	n := 0
	b.forEachUncoveredCellKey(ck, func(cell cellKey) {
		n++
		if drained && !b.cellShapeKnown(cell, aFunc, aDepth, aIsDir, aPersist, rel) {
			drained = false
		}
	})
	if n == 0 {
		// Nothing enumerable (combo suppressed or every cell cell-suppressed):
		// "drained" would be vacuous and could go stale without an epoch
		// change, so stay conservative and keep the directed pick.
		return false
	}
	b.shapeDrainCache[key] = shapeDrainEntry{Epoch: b.shapeEpoch, Drained: drained}
	return drained
}

// direction3ShapeDrain derives the Direction 3 A-side context from the
// generation-side base path and reports whether the picked combo is
// shape-drained there, so the caller can fall back to the static sampler.
// Unknown inputs (no path, unpredictable root func class, non-derivable
// relation) keep the directed pick (false).
func (b *coverageBoard) direction3ShapeDrain(rootCall, variant string, rel PathRelation, basePath string, isDir bool) bool {
	if basePath == "" {
		return false
	}
	aFuncs, ok := callFuncClasses(b.profile, rootCall, isDir)
	if !ok || len(aFuncs) != 1 {
		// An ambiguous A class (creat fires both create and open) has no
		// single-function A context for the memo key; keep the directed pick.
		return false
	}
	aFunc := aFuncs[0]
	dagRel := dagRelOfPathRelation(rel)
	if dagRel == PathNone {
		return false
	}
	// One critical section: derive the persist margin from the same board
	// state the lookup runs against.
	b.mu.Lock()
	defer b.mu.Unlock()
	persist := pathInDir(basePath, b.persistDir)
	return b.shapeDrainedLocked(comboKey{Root: rootCall, Variant: variant, Rel: rel},
		aFunc, DepthBucketOf(basePath), isDir, persist, dagRel)
}

// directedPairPotentials returns the uncovered directed-pair cell counts of
// the given candidates under one read lock (per-combo lookup of the precomputed
// tables). The A-side call may be a root or an anchor.
func (b *coverageBoard) directedPairPotentials(root string, cands []CallVariant) []int {
	res := make([]int, len(cands))
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return res
	}
	for i := range cands {
		ck := comboKey{Root: root, Variant: cands[i].CallName, Rel: cands[i].PathRelation}
		if b.unreachable[ck] {
			continue
		}
		prod, ok := b.plannable[ck]
		if !ok {
			continue
		}
		found := b.plannableFound[ck]
		for role := cellRole(0); role < cellRoleCount; role++ {
			for t := 0; t < 2; t++ {
				if d := prod[role][t] - found[role][t]; d > 0 {
					res[i] += d
				}
			}
		}
	}
	return res
}

// pickByDirectedPairPotential samples a candidate with probability
// proportional to its uncovered directed-pair cell count (potential roulette).
// Roulette, not argmax, is deliberate: argmax would direct the whole budget
// onto a single combo until its potential drains below the runner-up, whereas
// roulette spreads across combos in proportion to what they still have to
// offer.
// Returns (nil, 0) when every candidate has zero potential (so the caller
// falls back to the weighted sampler).
func pickByDirectedPairPotential(cand []CallVariant, rootCall string, r *rand.Rand) (*CallVariant, int) {
	pots := covBoard.directedPairPotentials(rootCall, cand)
	idx := pickWeightedIndex(pots, r)
	if idx < 0 {
		return nil, 0
	}
	return &cand[idx], pots[idx]
}

// pickWeightedIndex picks an index with probability proportional to pots[i];
// zero/negative entries are never picked. Returns -1 when total <= 0.
func pickWeightedIndex(pots []int, r *rand.Rand) int {
	total := 0
	for _, p := range pots {
		if p > 0 {
			total += p
		}
	}
	if total <= 0 {
		return -1
	}
	x := r.Intn(total)
	acc := 0
	for i, p := range pots {
		if p <= 0 {
			continue
		}
		acc += p
		if x < acc {
			return i
		}
	}
	return -1
}

// directedPairPotential is the single-combo variant of
// directedPairPotentials.
func (b *coverageBoard) directedPairPotential(root, variant string, rel PathRelation) int {
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return 0
	}
	ck := comboKey{Root: root, Variant: variant, Rel: rel}
	if b.unreachable[ck] {
		return 0
	}
	prod, ok := b.plannable[ck]
	if !ok {
		return 0
	}
	found := b.plannableFound[ck]
	pot := 0
	for role := cellRole(0); role < cellRoleCount; role++ {
		for t := 0; t < 2; t++ {
			if d := prod[role][t] - found[role][t]; d > 0 {
				pot += d
			}
		}
	}
	return pot
}

// forEachUncoveredCellKey enumerates the uncovered cells of one combo in the
// plannable space: RetA pinned to Success, every plannable RetB/OffB/TypeB,
// every depth bucket in the run's domain, both persistence margins and both
// temporal forms (a form is skipped when its precomputed plannable count is
// zero, i.e. the ExtractPairs modifier gate). Creation-root Same combos use
// the fresh-fresh race matrix with its pinned types; other combos use the
// standalone variant forms. fn receives the full cell. The caller must hold
// b.mu for reading.
func (b *coverageBoard) forEachUncoveredCellKey(ck comboKey, fn func(cell cellKey)) {
	if !b.ready || b.unreachable[ck] || !b.directedPairComboEnabled(ck) {
		return
	}
	prod, ok := b.plannable[ck]
	if !ok {
		return
	}
	var depthList [4]uint64
	nd := 0
	for d := 0; d < 4; d++ {
		if b.depths[d] {
			depthList[nd] = uint64(d)
			nd++
		}
	}
	if nd == 0 {
		return
	}
	emit := func(role cellRole, counts [2]int, ret RetBucket, off uint64, isDir bool) {
		for i := 0; i < nd; i++ {
			depth := depthList[i]
			persists := [2]bool{false}
			np := 1
			if b.persistDir != "" && depth >= b.persistBucket {
				persists[1] = true
				np = 2
			}
			for pi := 0; pi < np; pi++ {
				for t := 0; t < 2; t++ {
					if counts[t] == 0 {
						continue
					}
					if isLinkPathCellRole(role) && TemporalRel(t) != TemporalHB {
						continue
					}
					cell := cellKey{
						Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel,
						Temporal: TemporalRel(t), RetA: RetSuccess, RetB: ret,
						OffB: off, PersistB: persists[pi], DepthB: depth, TypeB: isDir,
						Role: role,
					}
					if b.discovered[cell] != 0 || b.cellUnreachable[cell] {
						continue
					}
					fn(cell)
				}
			}
		}
	}
	roles := cellRolesForCombo(ck)
	if freshForms, ok := plannableFreshSameFormsFor(b.profile, ck); ok {
		for ri := 0; ri < roles.n; ri++ {
			role := roles.roles[ri]
			if !cellRolePlannableRelAllowed(ck, role) {
				continue
			}
			counts := prod[role]
			for _, fp := range freshForms {
				emit(role, counts, fp.ret, fp.off, fp.isDir)
			}
		}
		return
	}
	for ri := 0; ri < roles.n; ri++ {
		role := roles.roles[ri]
		if !cellRolePlannableRelAllowed(ck, role) {
			continue
		}
		counts := prod[role]
		for _, form := range plannableFormsFor(b.profile, ck.Variant) {
			for _, isDir := range producibleTypesFor(b.profile, ck.Variant) {
				emit(role, counts, form.ret, form.off, isDir)
			}
		}
	}
}

// forEachUncoveredCell is the margin-only view of forEachUncoveredCellKey.
// The caller must hold b.mu for reading.
func (b *coverageBoard) forEachUncoveredCell(ck comboKey, fn func(off, depth uint64, ret RetBucket)) {
	b.forEachUncoveredCellKey(ck, func(cell cellKey) {
		fn(cell.OffB, cell.DepthB, cell.RetB)
	})
}

// directedPairOffPots aggregates, for every combo whose variant is in variants
// (any A-side call and relation), the uncovered cells per offset bucket. The
// result is indexed by the offset bucket value (offsetBucketNA..offsetBucketBeyond).
// RetENOENT cells are skipped: a failed path lookup never enters the offset
// bucket space (offsetBucketOf requires an offset FuncID), so the model's
// ENOENT x bucket cells are unobservable for this margin.
func (b *coverageBoard) directedPairOffPots(variants []string) [5]int {
	var pots [5]int
	if len(variants) == 0 {
		return pots
	}
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return pots
	}
	set := make(map[string]bool, len(variants))
	for _, v := range variants {
		set[v] = true
	}
	for ck := range b.plannable {
		if !set[ck.Variant] {
			continue
		}
		b.forEachUncoveredCell(ck, func(off, _ uint64, ret RetBucket) {
			if ret == RetENOENT {
				return
			}
			if off < uint64(len(pots)) {
				pots[off]++
			}
		})
	}
	return pots
}

// directedPairDepthPots aggregates the uncovered cells of one combo per depth
// bucket (the DepthB margin). ENOENT cells count here: a failed lookup has a
// real path and depth even though its offset bucket is NA.
func (b *coverageBoard) directedPairDepthPots(root, variant string, rel PathRelation) [4]int {
	var pots [4]int
	b.mu.RLock()
	defer b.mu.RUnlock()
	b.forEachUncoveredCell(comboKey{Root: root, Variant: variant, Rel: rel}, func(_, depth uint64, _ RetBucket) {
		if depth < 4 {
			pots[depth]++
		}
	})
	return pots
}

func (b *coverageBoard) isReady() bool {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.ready
}

// noteDirectedPick records a directed pick of combo ck (score pot) and runs
// the combo-level unreachable accounting: once a combo has been picked
// unreachableThreshold times without its found count moving, it is marked
// unreachable and drops out of directed selection. The found snapshot is
// re-baselined whenever the combo produced a cell inside its window, so
// productive combos are never suppressed.
func (b *coverageBoard) noteDirectedPick(ck comboKey, pot int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.directedPicks++
	b.directedScoreSum += uint64(pot)
	a := b.directedAttempts[ck] + 1
	b.directedAttempts[ck] = a
	if a-b.resolveMark[ck] >= unreachableThreshold {
		f := 0
		if fc, ok := b.plannableFound[ck]; ok {
			tot := fc.total()
			f = tot[0] + tot[1]
		}
		if f == b.foundSnapshot[ck] {
			b.unreachable[ck] = true
		} else {
			b.resolveMark[ck] = a
			b.foundSnapshot[ck] = f
		}
	}
}

// noteDirectedMiss records one planned execution of cell ck that produced no
// matching pair, charging the generic (non-FreshSame) miss bucket. Kept as the
// compatibility wrapper for tests and any non-pending caller.
func (b *coverageBoard) noteDirectedMiss(ck cellKey) {
	b.noteDirectedMissKind(ck, false)
}

// noteDirectedMissKind is the single miss-accounting point. Consecutive misses
// suppress the cell from 2b enumeration. A cell already discovered before this
// pending resolved (a cross-proc race) is not charged: the miss would only add
// noise, and the cell is out of the 2b pool anyway. freshSame only splits the
// diagnostic bucket; suppression behavior is identical.
func (b *coverageBoard) noteDirectedMissKind(ck cellKey, freshSame bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.discovered[ck] != 0 {
		delete(b.cellAttempts, ck)
		return
	}
	b.cellMisses++
	if freshSame {
		b.cellMissFreshSame++
	} else {
		b.cellMissOther++
	}
	n := b.cellAttempts[ck] + 1
	b.cellAttempts[ck] = n
	if n >= cellMissThreshold && !b.cellUnreachable[ck] {
		b.cellUnreachable[ck] = true
		b.cellSuppressed[comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}]++
	}
}

// noteDirectedHit records a match (or a fresh discovery) of cell ck and
// clears its miss baseline. The hit's exact pair was observed in this
// execution, so the discovery ledger is updated here too: the pair may never
// have reached recordPairs when its bit was already known globally.
func (b *coverageBoard) noteDirectedHit(ck cellKey) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.cellHits++
	delete(b.cellAttempts, ck)
	if b.cellUnreachable[ck] {
		// Defensive: a suppressed cell is excluded from plan enumeration, so
		// this only fires if a pending/hit path ever observes one.
		delete(b.cellUnreachable, ck)
		fk := comboKey{Root: ck.Root, Variant: ck.Variant, Rel: ck.Rel}
		if b.cellSuppressed[fk] > 0 {
			b.cellSuppressed[fk]--
			if b.cellSuppressed[fk] == 0 {
				delete(b.cellSuppressed, fk)
			}
		}
	}
	b.markDiscoveredLocked(ck)
}

// noteDirectedPlans records that n directed cells (one batch) entered
// execution. Cells and batches are counted separately so the diagnostics can
// show the average batch fill (how much of the node budget was used).
func (b *coverageBoard) noteDirectedPlans(n int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.cellPlans += uint64(n)
	b.cellBatches++
}

// noteDirectedInsertFail records a plan that was built but failed to insert
// (it never executed, so it is not a cell miss).
func (b *coverageBoard) noteDirectedInsertFail() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.cellInsertFails++
}

// noteDirectedNoPlan records a directed attempt with no targetable plan,
// without a specific reason (compatibility wrapper).
func (b *coverageBoard) noteDirectedNoPlan() {
	b.noteDirectedNoPlanReason(directedPlanNone)
}

// noteDirectedNoPlanReason is the single noPlan-accounting point. The reason
// split is diagnostic only: it never changes planner behavior. cfgErr/found
// statuses are not noPlan events and are ignored here.
func (b *coverageBoard) noteDirectedNoPlanReason(status directedPlanStatus) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if status == directedPlanFound || status == directedPlanCfgErr {
		return
	}
	b.cellNoPlans++
	switch status {
	case directedPlanNoneNoCombo:
		b.cellNoPlanNoCombo++
	case directedPlanNoneNoCell:
		b.cellNoPlanNoCell++
	case directedPlanNoneEnumEmpty:
		b.cellNoPlanEnumEmpty++
	case directedPlanNoneTree:
		b.cellNoPlanTree++
	}
}

// noteDirectedCfgErr records a directed attempt aborted by a config anomaly.
func (b *coverageBoard) noteDirectedCfgErr() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.cellCfgErrs++
}

// cellUncovered reports whether ck is still a valid directed-plan target:
// undiscovered, inside the plannable layer, success root, and not
// cell-suppressed. Mirrors uncoveredCellFlags (the batch form) exactly.
func (b *coverageBoard) cellUncovered(ck cellKey) bool {
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready || ck.RetA != RetSuccess || !b.cellInDomain(ck) || !b.cellInPlannable(ck) {
		return false
	}
	return b.discovered[ck] == 0 && !b.cellUnreachable[ck]
}

// cellAdmission splits a failed cellUncovered into a legitimate saturation
// (covered, cell-suppressed, or outside the depth domain) and an
// enumeration/plannable mismatch (outside the plannable layer). The split is
// diagnostic only: admission behavior is exactly cellUncovered.
func (b *coverageBoard) cellAdmission(ck cellKey) (uncovered, saturated bool) {
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready || ck.RetA != RetSuccess {
		return false, false
	}
	if !b.cellInDomain(ck) {
		return false, true
	}
	if !b.cellInPlannable(ck) {
		return false, false
	}
	if b.discovered[ck] != 0 || b.cellUnreachable[ck] {
		return false, true
	}
	return true, false
}

// uncoveredCellFlags evaluates the given cell candidates under one read lock
// (batch form used by the plan enumerator).
func (b *coverageBoard) uncoveredCellFlags(cells []cellKey) []bool {
	res := make([]bool, len(cells))
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return res
	}
	for i := range cells {
		ck := cells[i]
		res[i] = ck.RetA == RetSuccess && b.cellInDomain(ck) && b.cellInPlannable(ck) &&
			b.discovered[ck] == 0 && !b.cellUnreachable[ck]
	}
	return res
}

func (b *coverageBoard) cellStats() (plans, hits, misses, noPlans, insertFails uint64) {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.cellPlans, b.cellHits, b.cellMisses, b.cellNoPlans, b.cellInsertFails
}

func (b *coverageBoard) cellBreakdown() DirectedCellBreakdown {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return DirectedCellBreakdown{
		MissFreshSame:   b.cellMissFreshSame,
		MissOther:       b.cellMissOther,
		NoPlanNoCombo:   b.cellNoPlanNoCombo,
		NoPlanNoCell:    b.cellNoPlanNoCell,
		NoPlanEnumEmpty: b.cellNoPlanEnumEmpty,
		NoPlanTree:      b.cellNoPlanTree,
	}
}

func (b *coverageBoard) batchStats() uint64 {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.cellBatches
}

func (b *coverageBoard) cfgErrCount() uint64 {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.cellCfgErrs
}

func (b *coverageBoard) cellUnreachableCount() int {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return len(b.cellUnreachable)
}

// rootDirectedSelectableFlags reports which of the given root-directed combos
// are in the plannable grid and not suppressed at the combo scope. Batch form
// used by the Phase 2b plan enumerator. Zero-potential combos stay selectable
// here; rootDirectedPotentials decides whether they are worth targeting.
func (b *coverageBoard) rootDirectedSelectableFlags(cks []comboKey) map[comboKey]bool {
	res := make(map[comboKey]bool, len(cks))
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return res
	}
	for _, ck := range cks {
		if b.unreachable[ck] || !b.rootDirectedComboEnabled(ck) {
			continue
		}
		if _, ok := b.plannable[ck]; ok {
			res[ck] = true
		}
	}
	return res
}

// rootDirectedPotentials returns the 2b-available uncovered potential of each
// root-directed combo in one batch (0 when the board is not ready, the combo is
// outside the root-directed grid, has no plannable cells, or is suppressed at
// the combo scope). plannableFound[t] counts distinct discovered plannable
// cells and cellSuppressed subtracts the cells the 2b miss ledger currently
// suppresses, so a combo whose remaining uncovered cells are all
// cell-suppressed reads 0 and the planner skips it immediately. The generic
// directed-pair APIs (directedPairPotentials / DirectedPairPotential) keep
// accepting anchor calls such as rmdir.
func (b *coverageBoard) rootDirectedPotentials(cks []comboKey) []int {
	res := make([]int, len(cks))
	b.mu.RLock()
	defer b.mu.RUnlock()
	if !b.ready {
		return res
	}
	for i, ck := range cks {
		if b.unreachable[ck] || !b.rootDirectedComboEnabled(ck) {
			continue
		}
		prod, ok := b.plannable[ck]
		if !ok {
			continue
		}
		found := b.plannableFound[ck]
		pot := 0
		for role := cellRole(0); role < cellRoleCount; role++ {
			for t := 0; t < 2; t++ {
				if d := prod[role][t] - found[role][t]; d > 0 {
					pot += d
				}
			}
		}
		pot -= b.cellSuppressed[ck]
		if pot > 0 {
			res[i] = pot
		}
	}
	return res
}

func (b *coverageBoard) coverStats() (found, target int) {
	b.mu.RLock()
	defer b.mu.RUnlock()
	for _, f := range b.found {
		tot := f.total()
		found += tot[0] + tot[1]
	}
	for _, p := range b.producible {
		tot := p.total()
		target += tot[0] + tot[1]
	}
	return found, target
}

func (b *coverageBoard) layerStats() CoverageSnapshot {
	b.mu.RLock()
	defer b.mu.RUnlock()
	s := CoverageSnapshot{
		ObservedCells:  len(b.discovered),
		ObservedShapes: len(b.knownShapes),
	}
	for _, f := range b.found {
		tot := f.total()
		s.ModelFound += tot[0] + tot[1]
	}
	for _, p := range b.producible {
		tot := p.total()
		s.ModelTarget += tot[0] + tot[1]
	}
	for _, f := range b.plannableFound {
		tot := f.total()
		s.PlannableFound += tot[0] + tot[1]
	}
	for ck, p := range b.plannable {
		tot := p.total()
		s.PlannableTarget += tot[0] + tot[1]
		if b.rootDirectedComboEnabled(ck) {
			s.RootPlannableTarget += tot[0] + tot[1]
		}
	}
	s.OutOfModel = s.ObservedCells - s.ModelFound
	return s
}

func (b *coverageBoard) directedPickStats() (uint64, uint64) {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return b.directedPicks, b.directedScoreSum
}

// unreachableComboCount returns how many combos are currently unreachable.
func (b *coverageBoard) unreachableComboCount() int {
	b.mu.RLock()
	defer b.mu.RUnlock()
	return len(b.unreachable)
}

func (b *coverageBoard) reset() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.discovered = make(map[cellKey]int)
	b.producible = make(map[comboKey]roleCellCounts)
	b.found = make(map[comboKey]roleCellCounts)
	b.plannable = make(map[comboKey]roleCellCounts)
	b.plannableFound = make(map[comboKey]roleCellCounts)
	b.knownShapes = make(map[uint64]bool)
	b.shapeEpoch = 0
	b.shapeDrainCache = make(map[shapeDrainKey]shapeDrainEntry)
	b.profile = nil
	b.persistDir = ""
	b.persistBucket = 0
	b.depths = [4]bool{}
	b.dualPath = false
	b.ready = false
	b.directedPicks = 0
	b.directedScoreSum = 0
	b.directedAttempts = make(map[comboKey]int)
	b.resolveMark = make(map[comboKey]int)
	b.foundSnapshot = make(map[comboKey]int)
	b.unreachable = make(map[comboKey]bool)
	b.cellAttempts = make(map[cellKey]int)
	b.cellUnreachable = make(map[cellKey]bool)
	b.cellSuppressed = make(map[comboKey]int)
	b.cellPlans = 0
	b.cellBatches = 0
	b.cellHits = 0
	b.cellMisses = 0
	b.cellNoPlans = 0
	b.cellInsertFails = 0
	b.cellCfgErrs = 0
	b.cellMissFreshSame = 0
	b.cellMissOther = 0
	b.cellNoPlanNoCombo = 0
	b.cellNoPlanNoCell = 0
	b.cellNoPlanEnumEmpty = 0
	b.cellNoPlanTree = 0
}

// producibleRets is the Phase-1 static reachability table (Doc A.4): which
// RetBuckets a call can realistically produce. Refresh from the next run's
// `dag marg` (RetByFunc/ErrHist) data. Note that within RetFailure the pair
// bit cannot distinguish ENOTEMPTY from EINVAL; errno detail stays offline.
func producibleRets(call string) []RetBucket {
	return producibleRetsFor(hmdfsProfile, call)
}

func producibleRetsFor(profile *DFSProfile, call string) []RetBucket {
	if profile != nil && profile.Feature.V1Planner {
		switch call {
		case "link", "symlink", "readlink":
			return []RetBucket{RetSuccess}
		case "getxattr":
			return []RetBucket{RetSuccess, RetFailure}
		case "setxattr":
			return []RetBucket{RetSuccess, RetEEXIST}
		case "rmdir", "rename":
			return []RetBucket{RetSuccess, RetFailure}
		case "unlink":
			return []RetBucket{RetSuccess}
		}
	}
	switch call {
	case "mkdir":
		return []RetBucket{RetSuccess, RetEEXIST}
	case "creat":
		return []RetBucket{RetSuccess, RetFailure}
	case "unlink", "chmod", "stat", "truncate", "open":
		return []RetBucket{RetSuccess, RetENOENT}
	case "rmdir", "rename":
		return []RetBucket{RetSuccess, RetENOENT, RetFailure}
	case "link", "symlink":
		return []RetBucket{RetSuccess, RetEEXIST, RetENOENT, RetFailure}
	case "readlink", "getxattr", "setxattr":
		return []RetBucket{RetSuccess, RetENOENT, RetFailure}
	case "write", "pwrite64":
		return []RetBucket{RetSuccess, RetFailure}
	case "getdents64":
		return []RetBucket{RetSuccess, RetENOENT}
	default: // read, pread64, fsync, fdatasync
		return []RetBucket{RetSuccess}
	}
}

// isOffsetCall reports whether the syscall carries offset semantics, at the
// call-name level: the FuncID groups the kernel function, the call name
// refines the semantics (the same layering as funcMatchesCall's write/
// pwrite64). Contains-style matching keeps suffixed variants classified;
// chmod/utime share FuncSetattr with truncate but carry no ia_size and must
// classify as NA.
func isOffsetCall(call string) bool {
	if strings.Contains(call, "readlink") {
		return false
	}
	return strings.Contains(call, "write") ||
		strings.Contains(call, "read") ||
		strings.Contains(call, "truncate")
}

func producibleOffBuckets(call string) []uint64 {
	if !isOffsetCall(call) {
		return []uint64{offsetBucketNA}
	}
	return []uint64{offsetBucketZero, offsetBucketMid, offsetBucketTail, offsetBucketBeyond}
}

// producibleOffBucketsForRet narrows the offset dimension by return bucket: a
// failed path lookup never enters the offset-bucket space (the event is a
// FuncLookup with OffB=NA), so an offset-carrying call's ENOENT cells exist
// only at NA. Every other (ret, off) combination keeps producibleOffBuckets.
// This is the single source for the model's per-cell grid (count, enumeration,
// and found gate), so truncate no longer counts four unobservable
// ENOENT x bucket cells nor rejects the observable ENOENT x NA one.
func producibleOffBucketsForRet(call string, ret RetBucket) []uint64 {
	if ret == RetENOENT && isOffsetCall(call) {
		return []uint64{offsetBucketNA}
	}
	return producibleOffBuckets(call)
}

func producibleTypes(call string) []bool {
	return producibleTypesFor(hmdfsProfile, call)
}

func producibleTypesFor(profile *DFSProfile, call string) []bool {
	if profile == nil {
		profile = hmdfsProfile
	}
	if profile.Feature.V1Planner {
		switch call {
		case "readlink":
			return []bool{false}
		case "symlink":
			return []bool{false, true}
		}
	}
	switch profile.TargetConstraint(call) {
	case relTargetFile:
		return []bool{false}
	case relTargetDir:
		return []bool{true}
	default:
		return []bool{false, true}
	}
}
