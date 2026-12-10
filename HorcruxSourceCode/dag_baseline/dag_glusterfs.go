package dagbaseline

import (
	"path"
	"strings"
)

// normalizeDagPath aligns a trace/call/fsMd path with the active DFS
// namespace. HMDFS keeps the merge_view root; GlusterFS is mounted at the
// namespace root and additionally strips the per-execution cwd layer.
func normalizeDagPath(p string, glusterfs, nfs bool) string {
	if nfs {
		return normalizeNfsPath(p)
	}
	if glusterfs {
		return normalizeGlusterfsPath(p)
	}
	return NormalizeMergeViewPath(p)
}

// normalizeGlusterfsPath removes the relative/absolute prefixes and the
// per-execution cwd layer used by the baseline executor. fsMd keys are
// "./<path relative to cwd>", while FUSE trace paths are
// "dfs-<pid>-<iter>/<path relative to mount root>"; both become "<path>".
func normalizeGlusterfsPath(p string) string {
	p = strings.TrimPrefix(p, "./")
	p = strings.TrimPrefix(p, "/")
	p = strings.TrimPrefix(p, "eifuzz_root/")
	if i := strings.IndexByte(p, '/'); i > 0 {
		if isGlusterfsExecDir(p[:i]) {
			p = p[i+1:]
		}
	} else if p != "" && isGlusterfsExecDir(p) {
		p = ""
	}
	return p
}

// isGlusterfsExecDir reports whether s is the baseline executor's per-run
// directory name, dfs-<pid>-<iter>.
func isGlusterfsExecDir(s string) bool {
	if !strings.HasPrefix(s, "dfs-") {
		return false
	}
	rest := s[len("dfs-"):]
	i := strings.IndexByte(rest, '-')
	if i <= 0 || i == len(rest)-1 {
		return false
	}
	for _, c := range rest[:i] {
		if c < '0' || c > '9' {
			return false
		}
	}
	for _, c := range rest[i+1:] {
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

// DepthBucketOfGlusterFS maps an empty-root GlusterFS path to the same depth
// buckets the EIFuzz profile uses: 1 = root file, 2 = 1-3 slashes, 3 = 4+.
func DepthBucketOfGlusterFS(p string) uint64 {
	p = normalizeGlusterfsPath(p)
	if p == "" {
		return 0
	}
	switch n := strings.Count(p, "/"); {
	case n == 0:
		return 1
	case n <= 3:
		return 2
	default:
		return 3
	}
}

// glusterfsLinkVertexPaths reads link(old, new): Path is the new linkpath and
// OldPath is the existing source.
func glusterfsLinkVertexPaths(call *Call) (oldPath, newPath string) {
	if call == nil {
		return "", ""
	}
	// The recorder stores Path = new linkpath and Path2 = existing source.
	return call.Path2, call.Path
}

// glusterfsSymlinkVertexPaths reads symlink(target, linkpath): Path is the
// linkpath and OldPath is the canonical test-root target.
func glusterfsSymlinkVertexPaths(call *Call) (linkPath, canonicalTarget string) {
	if call == nil {
		return "", ""
	}
	return call.Path, call.Target
}

// symlinkCanonicalTarget resolves a symlink payload relative to the linkpath
// parent into a test-root-relative path. Only the eifuzz root may be addressed
// absolutely; escaping paths return "".
func symlinkCanonicalTarget(linkPath, payload string) string {
	p := strings.TrimSpace(payload)
	if p == "" {
		return ""
	}
	if strings.HasPrefix(p, "/") {
		if p != "/eifuzz_root" && !strings.HasPrefix(p, "/eifuzz_root/") {
			return ""
		}
		p = strings.TrimPrefix(p, "/")
		if p == "eifuzz_root" {
			return ""
		}
		p = strings.TrimPrefix(p, "eifuzz_root/")
		p = path.Clean(p)
	} else {
		parent := GetParentDir(linkPath)
		if parent == "." || parent == "/" || parent == "\\" {
			parent = ""
		}
		p = path.Clean(path.Join(parent, p))
	}
	if p == "." || p == ".." || strings.HasPrefix(p, "../") {
		return ""
	}
	return p
}

// pairSide identifies which side of a DAG pair is being resolved.
type pairSide uint8

const (
	pairSideA pairSide = iota
	pairSideB
)

// pairRolePath is one role-selected path and its type-bit override.
type pairRolePath struct {
	path string
	typ  pairPathType
}

// pairPathRel is one role-selected path pair and its relation.
type pairPathRel struct {
	aPath string
	bPath string
	aType pairPathType
	bType pairPathType
	rel   PathRel
}

func isLinkSymlinkVertex(v *DAGVertex) bool {
	if v == nil {
		return false
	}
	return v.FuncID == FuncLink || v.FuncID == FuncSymlink
}

func isRenameVertex(v *DAGVertex) bool {
	return v != nil && v.FuncID == FuncRename
}

// pairRolePathsForSide returns the role paths for one side of a pair. Rename
// HB A uses the post-state destination; HB B/CC use the entry-state source.
// Link/symlink HB A enumerates both target and linkpath; HB B/CC use the
// target only. Lookup keeps its resolved path.
func pairRolePathsForSide(v *DAGVertex, side pairSide, temporal TemporalRel) []pairRolePath {
	if v == nil {
		return nil
	}
	switch v.FuncID {
	case FuncLink, FuncSymlink:
		target := prePath(v)
		if target == "" {
			target = v.Path
		}
		if target == "" {
			return nil
		}
		targetType := pairPathTypeOf(v.IsDir)
		if temporal == TemporalHB && side == pairSideA && v.Path != "" && v.Path != target {
			return []pairRolePath{
				{path: target, typ: targetType},
				{path: v.Path, typ: pairPathTypeFile},
			}
		}
		return []pairRolePath{{path: target, typ: targetType}}
	case FuncRename:
		typ := pairPathTypeOf(v.IsDir)
		if temporal == TemporalHB && side == pairSideA {
			if v.Path == "" {
				return nil
			}
			return []pairRolePath{{path: v.Path, typ: typ}}
		}
		src := prePath(v)
		if src == "" {
			return nil
		}
		return []pairRolePath{{path: src, typ: typ}}
	case FuncLookup:
		if v.Path == "" {
			return nil
		}
		return []pairRolePath{{path: v.Path, typ: pairPathTypeOf(v.IsDir)}}
	default:
		if v.Path == "" {
			return nil
		}
		return []pairRolePath{{path: v.Path, typ: pairPathTypeOf(v.IsDir)}}
	}
}

// classifyPairPathsGlusterFS classifies one explicitly selected pair path.
// GlusterFS has no PathSameInode classification: pairs are classified by
// canonical path only.
func classifyPairPathsGlusterFS(aPath, bPath string) PathRel {
	if aPath == "" || bPath == "" {
		return PathNone
	}
	if aPath == bPath {
		return PathSamePath
	}
	if pathIsAncestorOf(aPath, bPath) || pathIsAncestorOf(bPath, aPath) {
		return PathParentChild
	}
	if GetParentDir(aPath) != "" && GetParentDir(aPath) == GetParentDir(bPath) {
		return PathSameParent
	}
	return PathNone
}

// relationPathsForGlusterFS returns the path relation(s) for one event pair.
// Rename and link/symlink role pairs are enumerated explicitly; everything
// else keeps the single-relation behavior.
func relationPathsForGlusterFS(A, B *DAGVertex, ordered bool, temporal TemporalRel) []pairPathRel {
	if isLinkSymlinkVertex(A) || isLinkSymlinkVertex(B) ||
		isRenameVertex(A) || isRenameVertex(B) {
		aPaths := pairRolePathsForSide(A, pairSideA, temporal)
		bPaths := pairRolePathsForSide(B, pairSideB, temporal)
		var out []pairPathRel
		for _, aPath := range aPaths {
			for _, bPath := range bPaths {
				rel := classifyPairPathsGlusterFS(aPath.path, bPath.path)
				if rel == PathNone {
					continue
				}
				out = append(out, pairPathRel{
					aPath: aPath.path, bPath: bPath.path,
					aType: aPath.typ, bType: bPath.typ, rel: rel,
				})
			}
		}
		return out
	}
	rel := determinePathRelNoInode(A, B, ordered)
	if rel == PathNone {
		return nil
	}
	return []pairPathRel{{rel: rel}}
}

// extractPairsGlusterFS is the GlusterFS pair extractor. It mirrors the
// HMDFS happened-before/concurrent filters but uses role-selected paths and
// no PathSameInode classification.
func extractPairsGlusterFS(vertices []DAGVertex, diag *DagDiag) (hbPairs, ccPairs []DAGPair) {
	if diag == nil {
		diag = &DagDiag{}
	}
	n := len(vertices)
	diag.TotalPairs = n * (n - 1) / 2
	for i := 0; i < n; i++ {
		for j := i + 1; j < n; j++ {
			A, B := &vertices[i], &vertices[j]
			overlap := A.Stime <= B.Etime && B.Stime <= A.Etime
			aMod, bMod := isSucceededModifier(A), isSucceededModifier(B)
			switch {
			case overlap:
				diag.OverlapPairs++
				rels := relationPathsForGlusterFS(A, B, false, TemporalConcurrent)
				if len(rels) == 0 {
					diag.FilteredPathRel++
					break
				}
				if !(isModifierFunc(A.FuncID) || isModifierFunc(B.FuncID)) {
					diag.FilteredNoMod++
					break
				}
				for _, r := range rels {
					diag.RelHist[r.rel]++
					ccPairs = append(ccPairs, makeGlusterfsPair(A, B, r, TemporalConcurrent))
				}
			case A.Etime < B.Stime:
				diag.HBForwardPairs++
				rels := relationPathsForGlusterFS(A, B, true, TemporalHB)
				if len(rels) == 0 {
					diag.FilteredPathRel++
					break
				}
				if !aMod {
					diag.FilteredNoMod++
					break
				}
				for _, r := range rels {
					diag.RelHist[r.rel]++
					hbPairs = append(hbPairs, makeGlusterfsPair(A, B, r, TemporalHB))
				}
			default:
				diag.HBReversePairs++
				rels := relationPathsForGlusterFS(B, A, true, TemporalHB)
				if len(rels) == 0 {
					diag.FilteredPathRel++
					break
				}
				if !bMod {
					diag.FilteredNoMod++
					break
				}
				for _, r := range rels {
					diag.RelHist[r.rel]++
					hbPairs = append(hbPairs, makeGlusterfsPair(B, A, r, TemporalHB))
				}
			}
		}
	}
	diag.HBPairs = len(hbPairs)
	diag.CCPairs = len(ccPairs)
	for i := range hbPairs {
		p := &hbPairs[i]
		if p.A != nil && p.B != nil {
			diag.PairRetCombos[int(p.A.RetBucket)][int(p.B.RetBucket)]++
		}
	}
	for i := range ccPairs {
		p := &ccPairs[i]
		if p.A != nil && p.B != nil {
			diag.PairRetCombos[int(p.A.RetBucket)][int(p.B.RetBucket)]++
		}
	}
	return
}

func makeGlusterfsPair(A, B *DAGVertex, r pairPathRel, temporal TemporalRel) DAGPair {
	aPath, bPath := r.aPath, r.bPath
	if aPath == "" {
		aPath = A.Path
	}
	if bPath == "" {
		bPath = B.Path
	}
	return DAGPair{
		A: A, B: B,
		APath: aPath, BPath: bPath,
		APathType: r.aType, BPathType: r.bType,
		Temporal: temporal, PathRel: r.rel,
	}
}
