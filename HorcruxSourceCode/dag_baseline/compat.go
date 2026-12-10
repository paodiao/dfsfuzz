package dagbaseline

import (
	"fmt"
	"strings"
	"syscall"
)

const MergeViewPrefix = "merge_view/"

type PathRelation int

const (
	PathSelf PathRelation = iota
	PathSelfTwo
	PathSame
	PathParent
	PathChild
	PathSibling
	PathNoRel
)

func (pr PathRelation) String() string {
	switch pr {
	case PathSelf:
		return "self"
	case PathSelfTwo:
		return "selftwo"
	case PathSame:
		return "same"
	case PathParent:
		return "parent"
	case PathChild:
		return "child"
	case PathSibling:
		return "sibling"
	case PathNoRel:
		return "norel"
	default:
		return "unknown"
	}
}

type CallVariant struct {
	CallName     string
	PathRelation PathRelation
}

func (cv CallVariant) String() string {
	return fmt.Sprintf("%s(%s)", cv.CallName, cv.PathRelation)
}

// NormalizeMergeViewPath aligns an HMDFS path with the merge_view namespace.
// The exact merge_view root stays as the root alias; ordinary relative paths
// receive exactly one merge_view/ prefix.
func NormalizeMergeViewPath(p string) string {
	p = strings.TrimPrefix(p, "./")
	p = strings.TrimPrefix(p, "/")
	root := strings.TrimSuffix(MergeViewPrefix, "/")
	if p == root || strings.HasPrefix(p, MergeViewPrefix) {
		return p
	}
	return MergeViewPrefix + p
}

func GetParentDir(p string) string {
	if p == "" {
		return ""
	}
	p = strings.TrimSuffix(p, "/")
	if i := strings.LastIndexByte(p, '/'); i >= 0 {
		if i == 0 {
			return "/"
		}
		return p[:i]
	}
	return "."
}

// FileMetadata is the baseline fsMd entry shape used by BuildVerticesFor.
type FileMetadata struct {
	Stime  uint64
	Etime  uint64
	StatMd syscall.Stat_t
}

// Syscall is the minimal call metadata the matcher needs.
type Syscall struct {
	Name string
}

// Call is the HorcruxCallMatcher analogue of a syzkaller Call.  The collector
// has already resolved fd paths, rename old/new, and symlink target roles.
type Call struct {
	Meta      *Syscall
	CheckInfo *FileMetadata
	Path      string
	Path2     string
	Target    string // canonical symlink target for symlink calls
	FdDerived bool   // path came from an open fd, not an explicit argument
}

type Prog struct {
	Calls []*Call
}

// callName returns a call's syscall name, tolerating malformed library input.
func callName(call *Call) string {
	if call == nil || call.Meta == nil {
		return ""
	}
	return call.Meta.Name
}

type HmdfsTraceEvent struct {
	Timestamp uint64
	FuncID    uint32
	Ret       int32
	Ino       uint64
	Args      [6]uint64
	ProgIdx   int
	Off       uint64
	Size      uint64
	EntryIno  uint64
	Mode      uint32
	EntryTs   uint64

	NodeID    uint64
	Path      string
	Path2     string
	XattrName string
	Truncated uint32
}

func extractPathFromCall(call *Call) string {
	if call == nil {
		return ""
	}
	return call.Path
}

func extractPathFromCallByArgIdx(call *Call, argIdx int) string {
	if call == nil {
		return ""
	}
	// The recorder stores link/symlink as Path=new linkpath, Path2=source/
	// target, while rename stores Path=old, Path2=new.  Match the baseline
	// call-argument order expected by lookupPathNFS and the role builders.
	if call.Meta != nil {
		switch call.Meta.Name {
		case "link":
			if argIdx == 0 {
				return call.Path2 // existing source
			}
			return call.Path // new linkpath
		case "symlink":
			if argIdx == 0 {
				return call.Path2 // target
			}
			return call.Path // linkpath
		}
	}
	if argIdx == 0 {
		return call.Path
	}
	return call.Path2
}

func extractRenamePaths(call *Call) (string, string) {
	if call == nil {
		return "", ""
	}
	return call.Path, call.Path2
}
