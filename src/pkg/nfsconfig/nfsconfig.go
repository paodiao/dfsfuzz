// Package nfsconfig validates the fixed NFS v1 deployment shape.
package nfsconfig

import (
	"fmt"
	"strings"
)

const (
	// V1Servers is the only supported server count for NFS v1.
	V1Servers = 1
	// V1Clients is the only supported client count for NFS v1.
	V1Clients = 3
	// V1FuzzingVMs is the only supported fuzzing_vms value for NFS v1.
	V1FuzzingVMs = 4

	v1SetupParams    = "3 ''"
	v1NoacSetupParam = "3 'noac'"
)

// ValidateV1 checks the fixed NFS v1 setup shape: one server, three clients,
// four fuzzing VMs, and the frozen mount-opts placeholder.  `3 ”` means three
// clients and an empty mount_opts argument; `3 'noac'` exists only as the D2
// stale-attribute fallback and is accepted for operator convenience.
func ValidateV1(params string, servNum, fuzzingVMs int) (servers, clients int, err error) {
	norm := strings.Join(strings.Fields(strings.ReplaceAll(params, "\"", "'")), " ")
	if norm != v1SetupParams && norm != v1NoacSetupParam {
		return 0, 0, fmt.Errorf("bad nfs params format: %q (want %q or %q)",
			params, v1SetupParams, v1NoacSetupParam)
	}
	if servNum != V1Servers {
		return 0, 0, fmt.Errorf("nfs v1 requires server_num %d (got %d)",
			V1Servers, servNum)
	}
	if fuzzingVMs != V1FuzzingVMs {
		return 0, 0, fmt.Errorf("nfs v1 requires fuzzing_vms %d (got %d)",
			V1FuzzingVMs, fuzzingVMs)
	}
	return V1Servers, V1Clients, nil
}
