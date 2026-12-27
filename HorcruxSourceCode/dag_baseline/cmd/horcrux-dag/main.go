package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path"
	"sort"
	"strconv"
	"strings"
	"syscall"

	"horcrux/dagbaseline"
)

type fsEntry struct {
	Ino  uint64 `json:"ino"`
	Mode uint32 `json:"mode"`
	Size uint64 `json:"size"`
}

type callRecord struct {
	Seq       int    `json:"seq"`
	OpID      int    `json:"op_id"`
	RoundID   int    `json:"round_id"`
	Client    int    `json:"client"`
	PID       int    `json:"pid"`
	APIName   string `json:"api_name"`
	CallName  string `json:"call_name"`
	Path      string `json:"path"`
	Path2     string `json:"path2"`
	FD        int    `json:"fd"`
	Flags     int    `json:"flags"`
	FdDerived bool   `json:"fd_derived"`
	StartNS   int64  `json:"start_ns"`
	EndNS     int64  `json:"end_ns"`
	Ret       int    `json:"ret"`
}

type traceEvent struct {
	PID      int    `json:"pid"`
	ProgIdx  int    `json:"prog_idx"`
	FuncID   uint32 `json:"func_id"`
	TSNS     uint64 `json:"ts_ns"`
	EntryTS  uint64 `json:"entry_ts_ns"`
	Ret      int32  `json:"ret"`
	Ino      uint64 `json:"ino"`
	EntryIno uint64 `json:"entry_ino"`
	Off      uint64 `json:"off"`
	Size     uint64 `json:"size"`
	Mode     uint32 `json:"mode"`
	Path     string `json:"path"`
	Path2    string `json:"path2"`
	Xattr    string `json:"xattr"`
	Trunc    uint32 `json:"truncated"`
	NodeID   uint64 `json:"nodeid"`
}

type input struct {
	SchemaVersion int                           `json:"schema_version"`
	DFS           string                        `json:"dfs"`
	MountRoots    map[string]string             `json:"mount_roots"`
	FsMd          map[string]map[string]fsEntry `json:"fs_md"`
	TestdirIno    uint64                        `json:"testdir_ino"`
	Calls         []callRecord                  `json:"calls"`
	Events        []traceEvent                  `json:"events"`
}

type diagOut struct {
	Events        int `json:"events"`
	MatchFailed   int `json:"match_failed"`
	PathEmpty     int `json:"path_empty"`
	PathTruncated int `json:"path_truncated"`
	PathEscape    int `json:"path_escape"`
	Vertices      int `json:"vertices"`
	HBPairs       int `json:"hb_pairs"`
	CCPairs       int `json:"cc_pairs"`
}

type output struct {
	DagSemantics string   `json:"dag_semantics"`
	Events       int      `json:"events"`
	Vertices     int      `json:"vertices"`
	HBPairs      int      `json:"hb_pairs"`
	CCPairs      int      `json:"cc_pairs"`
	PairHashes   []uint32 `json:"pair_hashes"`
	SchedBit     uint32   `json:"sched_bit"`
	Diag         diagOut  `json:"diag"`
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: horcrux-dag input.json output.json")
		os.Exit(2)
	}
	raw, err := os.ReadFile(os.Args[1])
	if err != nil {
		fatal(err)
	}
	var in input
	if err := json.Unmarshal(raw, &in); err != nil {
		fatal(err)
	}
	out, err := run(in)
	if err != nil {
		fatal(err)
	}
	blob, err := json.MarshalIndent(out, "", "  ")
	if err != nil {
		fatal(err)
	}
	blob = append(blob, '\n')
	if err := os.WriteFile(os.Args[2], blob, 0644); err != nil {
		fatal(err)
	}
}

func run(in input) (output, error) {
	if in.DFS != "hmdfs" && in.DFS != "nfs" && in.DFS != "glusterfs" && in.DFS != "orangefs" {
		return output{}, fmt.Errorf("unsupported dfs %q", in.DFS)
	}
	clientCount := len(in.MountRoots)
	for client := range in.FsMd {
		if n, err := strconv.Atoi(client); err == nil && n+1 > clientCount {
			clientCount = n + 1
		}
	}
	for _, call := range in.Calls {
		if call.Client+1 > clientCount {
			clientCount = call.Client + 1
		}
	}
	if clientCount == 0 {
		clientCount = 1
	}
	ps := make([]*dagbaseline.Prog, clientCount)
	for i := range ps {
		ps[i] = &dagbaseline.Prog{}
	}
	pathEscapes := 0
	for _, call := range in.Calls {
		if call.Client < 0 || call.Client >= len(ps) {
			continue
		}
		root := in.MountRoots[strconv.Itoa(call.Client)]
		p, pEscaped := normalizeInputPath(call.Path, root)
		p2, p2Escaped := normalizeInputPath(call.Path2, root)
		if pEscaped {
			pathEscapes++
			continue
		}
		if p2Escaped && call.CallName != "symlink" {
			pathEscapes++
			continue
		}
		c := &dagbaseline.Call{
			Meta:      &dagbaseline.Syscall{Name: call.CallName},
			CheckInfo: &dagbaseline.FileMetadata{},
			Path:      p,
			Path2:     p2,
			FdDerived: call.FdDerived,
		}
		c.CheckInfo.Stime = uint64(call.StartNS)
		c.CheckInfo.Etime = uint64(call.EndNS)
		if in.DFS == "glusterfs" || in.DFS == "nfs" || in.DFS == "orangefs" {
			if call.CallName == "symlink" {
				c.Target = normalizeSymlinkTarget(call.Path2, p, root)
			}
		}
		ps[call.Client].Calls = append(ps[call.Client].Calls, c)
	}
	fsMds := make([]map[string]dagbaseline.FileMetadata, clientCount)
	for client, entries := range in.FsMd {
		idx, err := strconv.Atoi(client)
		if err != nil || idx < 0 || idx >= len(fsMds) {
			continue
		}
		m := make(map[string]dagbaseline.FileMetadata, len(entries))
		for p, e := range entries {
			m[p] = dagbaseline.FileMetadata{StatMd: statOf(e)}
		}
		fsMds[idx] = m
	}
	events := make([]dagbaseline.HmdfsTraceEvent, 0, len(in.Events))
	for _, ev := range in.Events {
		events = append(events, dagbaseline.HmdfsTraceEvent{
			Timestamp: ev.TSNS,
			FuncID:    ev.FuncID,
			Ret:       ev.Ret,
			Ino:       ev.Ino,
			ProgIdx:   ev.ProgIdx,
			Off:       ev.Off,
			Size:      ev.Size,
			EntryIno:  ev.EntryIno,
			Mode:      ev.Mode,
			EntryTs:   ev.EntryTS,
			NodeID:    ev.NodeID,
			Path:      ev.Path,
			Path2:     ev.Path2,
			XattrName: ev.Xattr,
			Truncated: ev.Trunc,
		})
	}
	vertices, diag := dagbaseline.BuildVerticesFor(
		in.DFS, 0, in.TestdirIno, events, ps, fsMds, make([]int64, clientCount))
	hb, cc := dagbaseline.ExtractPairsFor(in.DFS, vertices, diag)
	bits, sched := dagbaseline.ComputeFeedback(hb, cc, diag)
	hashes := make([]uint32, len(bits))
	copy(hashes, bits)
	sort.Slice(hashes, func(i, j int) bool { return hashes[i] < hashes[j] })
	return output{
		DagSemantics: "monarch-back",
		Events:       diag.Events,
		Vertices:     len(vertices),
		HBPairs:      len(hb),
		CCPairs:      len(cc),
		PairHashes:   hashes,
		SchedBit:     sched,
		Diag: diagOut{
			Events:        diag.Events,
			MatchFailed:   diag.MatchFailed,
			PathEmpty:     diag.PathEmpty,
			PathTruncated: diag.PathTruncated,
			PathEscape:    pathEscapes,
			Vertices:      len(vertices),
			HBPairs:       len(hb),
			CCPairs:       len(cc),
		},
	}, nil
}

func statOf(e fsEntry) (st syscall.Stat_t) {
	st.Ino = e.Ino
	st.Mode = e.Mode
	st.Size = int64(e.Size)
	return st
}

func normalizeInputPath(p, root string) (string, bool) {
	if p == "" {
		return "", false
	}
	p = strings.ReplaceAll(p, "\\", "/")
	root = strings.ReplaceAll(root, "\\", "/")
	if root != "" {
		root = strings.TrimSuffix(root, "/")
	}
	if strings.HasPrefix(p, "/") {
		if root == "" {
			return "", true
		}
		p = strings.TrimRight(p, "/")
		if p == root {
			// TOP itself is not a valid test path parameter.
			return "", true
		}
		prefix := root + "/"
		if !strings.HasPrefix(p, prefix) {
			return "", true
		}
		p = strings.TrimPrefix(p, prefix)
		p = strings.TrimLeft(p, "/")
	} else {
		p = strings.TrimPrefix(p, "./")
	}
	p = path.Clean(p)
	if p == "." {
		// root/ or root/. also resolves to TOP itself.
		return "", true
	}
	if p == ".." || strings.HasPrefix(p, "../") {
		return "", true
	}
	return p, false
}

func normalizeSymlinkTarget(payload, linkPath, root string) string {
	if payload == "" {
		return ""
	}
	raw := strings.ReplaceAll(payload, "\\", "/")
	root = strings.ReplaceAll(root, "\\", "/")
	if strings.HasPrefix(raw, "/") {
		if root == "" {
			return ""
		}
		root = strings.TrimSuffix(root, "/")
		if raw != root && !strings.HasPrefix(raw, root+"/") {
			return ""
		}
		target, _ := normalizeInputPath(raw, root)
		return target
	}
	parent := path.Dir(linkPath)
	if parent == "." {
		parent = ""
	}
	target := path.Clean(path.Join(parent, raw))
	if target == "." || target == ".." || strings.HasPrefix(target, "../") {
		return ""
	}
	target, _ = normalizeInputPath(target, root)
	return target
}

func fatal(err error) {
	fmt.Fprintln(os.Stderr, "horcrux-dag:", err)
	os.Exit(1)
}
