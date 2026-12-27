// Package orangefsconfig validates the fixed OrangeFS v1 deployment shape.
package orangefsconfig

import (
	"fmt"
	"strconv"
	"strings"
)

const (
	// V1Servers is the only supported server count for OrangeFS v1.
	V1Servers = 3
	// V1Clients is the only supported client count for OrangeFS v1.
	V1Clients = 3
	// V1FuzzingVMs is the only supported fuzzing_vms value for OrangeFS v1.
	V1FuzzingVMs = 6
)

// ValidateV1 checks the fixed OrangeFS v1 setup shape: three servers, three
// clients, and six fuzzing VMs. The setup params are parsed as
// "<server-count> <client-count>" (e.g. "3 3") matching orangefs-config.sh.
func ValidateV1(params string, servNum, fuzzingVMs int) (servers, clients int, err error) {
	parts := strings.Fields(params)
	if len(parts) != 2 {
		return 0, 0, fmt.Errorf("bad orangefs params format: %q (want \"3 3\")", params)
	}
	srvCnt, err := strconv.Atoi(parts[0])
	if err != nil {
		return 0, 0, fmt.Errorf("bad orangefs server count in params %q: %v", params, err)
	}
	clientCnt, err := strconv.Atoi(parts[1])
	if err != nil {
		return 0, 0, fmt.Errorf("bad orangefs client count in params %q: %v", params, err)
	}
	if srvCnt != V1Servers {
		return 0, 0, fmt.Errorf("orangefs v1 requires server count %d in params (got %d)", V1Servers, srvCnt)
	}
	if clientCnt != V1Clients {
		return 0, 0, fmt.Errorf("orangefs v1 requires client count %d in params (got %d)", V1Clients, clientCnt)
	}
	if servNum != V1Servers {
		return 0, 0, fmt.Errorf("orangefs v1 requires server_num %d (got %d)", V1Servers, servNum)
	}
	if fuzzingVMs != V1FuzzingVMs {
		return 0, 0, fmt.Errorf("orangefs v1 requires fuzzing_vms %d (got %d)", V1FuzzingVMs, fuzzingVMs)
	}
	return V1Servers, V1Clients, nil
}
