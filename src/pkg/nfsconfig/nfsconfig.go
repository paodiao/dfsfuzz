// Package nfsconfig validates the fixed NFS v1 deployment shape.
package nfsconfig

import (
	"fmt"
	"strconv"
	"strings"
)

const (
	// V1Servers is the only supported server count for NFS v1.
	V1Servers = 1
	// V1Clients is the only supported client count for NFS v1.
	V1Clients = 3
	// V1FuzzingVMs is the only supported fuzzing_vms value for NFS v1.
	V1FuzzingVMs = 4
)

// ValidateV1 checks the fixed NFS v1 setup shape: one server, three clients,
// four fuzzing VMs, and no mount options or noac. The setup params are parsed
// as "<client-count> <mount-opts>"; quotes and repeated whitespace are
// normalized before parsing.
func ValidateV1(params string, servNum, fuzzingVMs int) (servers, clients int, err error) {
	parts := strings.Fields(strings.ReplaceAll(params, "\"", "'"))
	if len(parts) != 2 {
		return 0, 0, fmt.Errorf("bad nfs params format: %q (want \"3 ''\" or \"3 'noac'\")", params)
	}
	clientCnt, err := strconv.Atoi(parts[0])
	if err != nil {
		return 0, 0, fmt.Errorf("bad nfs client count in params %q: %v", params, err)
	}
	mountOpts := strings.Trim(parts[1], "'")
	if mountOpts != "" && mountOpts != "noac" {
		return 0, 0, fmt.Errorf("bad nfs mount options %q (want empty or noac)", mountOpts)
	}
	if servNum != V1Servers {
		return 0, 0, fmt.Errorf("nfs v1 requires server_num %d (got %d)", V1Servers, servNum)
	}
	if clientCnt != V1Clients {
		return 0, 0, fmt.Errorf("nfs v1 requires client count %d (got %d)", V1Clients, clientCnt)
	}
	if fuzzingVMs != servNum+clientCnt {
		return 0, 0, fmt.Errorf("nfs v1 requires fuzzing_vms %d (got %d)",
			servNum+clientCnt, fuzzingVMs)
	}
	return V1Servers, V1Clients, nil
}
