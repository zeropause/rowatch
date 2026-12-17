package presence

import "testing"

func TestParseCookieRowPreservesPipeCharacters(t *testing.T) {
	cookie := "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in.|_CAEaAhABFAKE"
	val, enc := parseCookieRow(cookie + "\x1f\n")
	if enc {
		t.Fatal("expected encrypted=false")
	}
	if val != cookie {
		t.Fatalf("cookie truncated! got %q, want %q", val, cookie)
	}

	val2, enc2 := parseCookieRow("\x1f763130ABCDEF\n")
	if !enc2 || val2 != "" {
		t.Fatalf("expected encrypted=true, empty val; got val=%q enc=%v", val2, enc2)
	}
}
