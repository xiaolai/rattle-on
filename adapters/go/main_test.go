package main

import (
	"bytes"
	"strings"
	"testing"
)

func TestReplay(t *testing.T) {
	for input, want := range map[string]string{
		"[]":             "[]",
		"[255,15,7,255]": "[[255,1,1],[15,1,0],[7,0,0],[255,1,1]]",
	} {
		var out bytes.Buffer
		if err := replay(strings.NewReader(input), &out); err != nil || strings.TrimSpace(out.String()) != want {
			t.Errorf("%s: %q %v", input, out.String(), err)
		}
	}
}
func TestInvalid(t *testing.T) {
	for _, s := range []string{"null", "[15,256]", "[null]", "[true]", "[1.5]", "[-1]", "{}", "[][]", "[]x"} {
		var out bytes.Buffer
		if replay(strings.NewReader(s), &out) == nil || out.Len() != 0 {
			t.Errorf("accepted %q", s)
		}
	}
}
