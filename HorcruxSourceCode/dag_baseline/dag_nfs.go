package dagbaseline

import "strings"

// normalizeNfsPath aligns the NFS namespace: the executor cwd is the test
// root, so call/fsMd paths are relative with an optional "./" prefix.
func normalizeNfsPath(p string) string {
	p = strings.TrimPrefix(p, "./")
	p = strings.TrimPrefix(p, "/")
	return p
}

// lookupPathNFS resolves the component of an NFS LOOKUP event. NFS reuses the
// inode-only 108-byte HMDFS event, so the component must be recovered from the
// parent/child inodes and the call's path arguments. The root inode is the
// shared test root (testdirIno); the baseline runs all clients in one
// per-execution cwd. The root is not present in the fsMd snapshot. The NFS v1
// 22-call config uses rename/link/symlink, not the *at variants; the argument
// positions below intentionally match those names.
func lookupPathNFS(ev *HmdfsTraceEvent, call *Call,
	inoToPathByNode map[int]map[uint64]string, inoToPath map[uint64]string,
	testdirIno uint64, nodeType map[string]bool) (string, string) {
	full := normalizeNfsPath(extractPathFromCall(call))
	if full == "" {
		return "", ""
	}
	ino := inoKey(ev.Ino)
	parentPath, ok := inoToPathByNode[ev.ProgIdx][ino]
	if !ok {
		parentPath, ok = inoToPath[ino]
	}
	if testdirIno != 0 && ino == inoKey(testdirIno) {
		parentPath, ok = ".", true
	}
	// Resolve the positive lookup's child inode before the link/rename
	// branches: it is the only per-event discriminator when the parent is
	// shared by both paths (namespace root or a common ancestor).
	var child string
	var okChild bool
	if ev.EntryIno != 0 {
		eino := inoKey(ev.EntryIno)
		child, okChild = inoToPathByNode[ev.ProgIdx][eino]
		if !okChild {
			child, okChild = inoToPath[eino]
		}
	}
	if call != nil && call.Meta != nil {
		switch call.Meta.Name {
		case "symlink":
			full = normalizeNfsPath(extractPathFromCallByArgIdx(call, 1))
		case "link":
			oldP := normalizeNfsPath(extractPathFromCallByArgIdx(call, 0))
			newP := normalizeNfsPath(extractPathFromCallByArgIdx(call, 1))
			if oldP != "" && newP != "" {
				if comp, found := nfsMultiPathComponent(ev, parentPath,
					oldP, newP, child, okChild, nodeType); found {
					return comp, ""
				}
				return "", ""
			}
		case "rename":
			oldP, newP := extractRenamePaths(call)
			oldP = normalizeNfsPath(oldP)
			newP = normalizeNfsPath(newP)
			if oldP != "" && newP != "" {
				if comp, found := nfsMultiPathComponent(ev, parentPath,
					oldP, newP, child, okChild, nodeType); found {
					return comp, ""
				}
				return "", ""
			}
		}
		if full == "" {
			return "", ""
		}
	}
	childOnCall := okChild && (child == full || strings.HasPrefix(full, child+"/")) &&
		(ok && parentPath == GetParentDir(child))
	if childOnCall {
		return child, ""
	}
	if !ok {
		return normalizeNfsPath(full), ""
	}
	for comp := full; comp != ""; {
		if GetParentDir(comp) == parentPath {
			return normalizeNfsPath(comp), ""
		}
		parent := GetParentDir(comp)
		if parent == comp {
			break
		}
		comp = parent
	}
	return normalizeNfsPath(full), ""
}

// nfsMultiPathComponent attributes a LOOKUP event of an NFS link/rename call
// to one of the call's two path trees. NFS emits the source final lookup and
// the parent-directory walks of both paths; the destination final lookup is an
// EXCL/RENAME_TARGET early return and emits no event. A positive child inode
// pins the intermediate component; for negative lookups the post-execution
// fsMd decides which side still exists.
func nfsMultiPathComponent(ev *HmdfsTraceEvent, parentPath, oldP, newP,
	child string, okChild bool, nodeType map[string]bool) (string, bool) {
	if ev.EntryIno != 0 {
		oldStrict := okChild && child != "" && strings.HasPrefix(oldP, child+"/")
		newStrict := okChild && child != "" && strings.HasPrefix(newP, child+"/")
		switch {
		case newStrict && !oldStrict:
			return componentUnder(parentPath, newP)
		case oldStrict && !newStrict:
			return componentUnder(parentPath, oldP)
		case oldStrict && newStrict:
			return componentUnder(parentPath, oldP)
		}
		oldAnc := parentPath == "." || pathIsAncestorOf(parentPath, oldP)
		newAnc := parentPath == "." || pathIsAncestorOf(parentPath, newP)
		switch {
		case newAnc && !oldAnc:
			return componentUnder(parentPath, newP)
		case oldAnc:
			return componentUnder(parentPath, oldP)
		}
		return "", false
	}
	// A same-parent final component has the same parent on both sides. NFS
	// emits no destination final lookup, so a negative event is the source.
	if parentPath == GetParentDir(oldP) && parentPath == GetParentDir(newP) {
		return oldP, true
	}
	oldComp, oldOK := componentUnder(parentPath, oldP)
	newComp, newOK := componentUnder(parentPath, newP)
	switch {
	case !oldOK && !newOK:
		return "", false
	case oldOK && !newOK:
		return oldComp, true
	case newOK && !oldOK:
		return newComp, true
	}
	oldExists := nsPathExists(nodeType, oldComp)
	newExists := nsPathExists(nodeType, newComp)
	switch {
	case oldExists && !newExists:
		return newComp, true
	case newExists && !oldExists:
		return oldComp, true
	case !oldExists && !newExists:
		return oldComp, true
	}
	return "", false
}

// componentUnder returns the path component directly under parentPath on path.
// parentPath "." is the NFS test root (relative paths).
func componentUnder(parentPath, path string) (string, bool) {
	if path == "" {
		return "", false
	}
	if parentPath == "." {
		path = strings.TrimPrefix(path, "./")
		if i := strings.IndexByte(path, '/'); i >= 0 {
			path = path[:i]
		}
		return path, path != ""
	}
	prefix := parentPath + "/"
	if !strings.HasPrefix(path, prefix) {
		return "", false
	}
	rest := path[len(prefix):]
	if i := strings.IndexByte(rest, '/'); i >= 0 {
		rest = rest[:i]
	}
	if rest == "" {
		return "", false
	}
	return prefix + rest, true
}

// nsPathExists reports whether path is present in the post-execution fsMd.
// nodeType maps every fsMd entry (directories and files) to its dir-ness, so
// the comma-ok form is the existence test.
func nsPathExists(nodeType map[string]bool, path string) bool {
	if nodeType == nil || path == "" {
		return false
	}
	_, ok := nodeType[path]
	return ok
}
