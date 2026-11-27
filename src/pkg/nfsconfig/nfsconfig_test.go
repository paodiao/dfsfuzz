package nfsconfig

import "testing"

func TestValidateV1(t *testing.T) {
	tests := []struct {
		params     string
		servNum    int
		fuzzingVMs int
		wantErr    bool
	}{
		{"3 ''", 1, 4, false},
		{`3 ""`, 1, 4, false},
		{" 3   '' ", 1, 4, false},
		{"3 'noac'", 1, 4, false},
		{`3 "noac"`, 1, 4, false},
		{"3 'noac,nocto'", 1, 4, true},
		{"2 ''", 1, 4, true},
		{"3 ''", 2, 4, true},
		{"3 ''", 1, 3, true},
		{"3 ''", 1, 5, true},
		{"3 '' extra", 1, 4, true},
	}
	for _, tc := range tests {
		servers, clients, err := ValidateV1(tc.params, tc.servNum, tc.fuzzingVMs)
		if tc.wantErr {
			if err == nil {
				t.Errorf("ValidateV1(%q,%d,%d) = %d,%d,nil; want error",
					tc.params, tc.servNum, tc.fuzzingVMs, servers, clients)
			}
			continue
		}
		if err != nil {
			t.Errorf("ValidateV1(%q,%d,%d) error: %v", tc.params, tc.servNum,
				tc.fuzzingVMs, err)
			continue
		}
		if servers != 1 || clients != 3 {
			t.Errorf("ValidateV1(%q) = %d,%d; want 1,3", tc.params, servers, clients)
		}
	}
}
