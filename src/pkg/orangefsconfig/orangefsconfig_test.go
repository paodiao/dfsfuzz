package orangefsconfig

import "testing"

func TestValidateV1(t *testing.T) {
	srv, clt, err := ValidateV1("3 3", 3, 6)
	if err != nil {
		t.Fatalf("valid orangefs config rejected: %v", err)
	}
	if srv != V1Servers || clt != V1Clients {
		t.Fatalf("got (%d, %d), want (%d, %d)", srv, clt, V1Servers, V1Clients)
	}

	// Repeated whitespace is tolerated.
	if _, _, err := ValidateV1("  3   3  ", 3, 6); err != nil {
		t.Fatalf("whitespace-padded valid config rejected: %v", err)
	}

	bad := []struct {
		params     string
		servNum    int
		fuzzingVMs int
	}{
		{"", 3, 6},
		{"3", 3, 6},
		{"3 1", 3, 6},
		{"3 3 replica", 3, 6},
		{"2 3", 3, 6},
		{"x 3", 3, 6},
		{"3 y", 3, 6},
		{"3 3", 1, 6},
		{"3 3", 3, 4},
	}
	for _, tc := range bad {
		if _, _, err := ValidateV1(tc.params, tc.servNum, tc.fuzzingVMs); err == nil {
			t.Errorf("ValidateV1(%q, %d, %d) succeeded, want error",
				tc.params, tc.servNum, tc.fuzzingVMs)
		}
	}
}
