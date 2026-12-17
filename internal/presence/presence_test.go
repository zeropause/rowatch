package presence_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/presence"
)

func TestClientPresenceAndAuthRefresh(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/auth":
			if r.Header.Get("Cookie") == ".ROBLOSECURITY=BAD" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"id": 1001, "name": "Tester"})
		case "/presence":
			if r.Header.Get("Cookie") == ".ROBLOSECURITY=RATE" {
				w.Header().Set("Retry-After", "2")
				w.WriteHeader(http.StatusTooManyRequests)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"userPresences": []map[string]any{
					{"userId": 1001, "userPresenceType": 2, "lastLocation": "Playing"},
				},
			})
		}
	}))
	defer srv.Close()

	c := presence.NewClient()
	c.SetEndpointsForTest(srv.URL+"/auth", srv.URL+"/presence")

	if _, _, ok := c.GetAuthenticatedUser("BAD"); ok || !c.CookieRefreshNeeded() {
		t.Fatal("expected 401 to set CookieRefreshNeeded")
	}

	uid, uname, ok := c.GetAuthenticatedUser("GOOD")
	if !ok || uid != 1001 || uname != "Tester" || c.CookieRefreshNeeded() {
		t.Fatalf("unexpected auth result: ok=%v uid=%d uname=%s refresh=%v", ok, uid, uname, c.CookieRefreshNeeded())
	}

	res := c.GetPresences([]int64{1001}, "GOOD")
	if res[1001].PresenceType != presence.PresenceInGame {
		t.Fatalf("expected PresenceInGame, got %v", res[1001].PresenceType)
	}

	_ = c.GetPresences([]int64{1001}, "RATE")
	if c.RateLimitRemainingSec() <= 0 {
		t.Fatal("expected active rate limit window after HTTP 429")
	}
}

func TestClientPresenceCSRFRetryOn403(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Header.Get("x-csrf-token") != "fresh-csrf-123" {
			w.Header().Set("x-csrf-token", "fresh-csrf-123")
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"userPresences": []map[string]any{
				{"userId": 1001, "userPresenceType": 2, "lastLocation": "InGame"},
			},
		})
	}))
	defer srv.Close()

	c := presence.NewClient()
	c.SetEndpointsForTest(srv.URL+"/auth", srv.URL+"/presence")

	res := c.GetPresences([]int64{1001}, "VALID_COOKIE")
	if res[1001].PresenceType != presence.PresenceInGame {
		t.Fatalf("expected PresenceInGame after CSRF retry, got %+v", res[1001])
	}
	if calls != 2 {
		t.Fatalf("expected 2 HTTP calls (403 CSRF + 200 retry), got %d", calls)
	}
	if c.CookieRefreshNeeded() {
		t.Fatal("expected CookieRefreshNeeded=false after successful CSRF retry")
	}
}

type fakeRootRunner struct {
	rc       int
	out      string
	deadline time.Time
	hasDL    bool
}

func (f *fakeRootRunner) RunRoot(ctx context.Context, _ string) (int, string, string) {
	f.deadline, f.hasDL = ctx.Deadline()
	return f.rc, f.out, ""
}

func (f *fakeRootRunner) RunRootBytes(ctx context.Context, cmd string) (int, []byte, string) {
	rc, out, err := f.RunRoot(ctx, cmd)
	return rc, []byte(out), err
}

func TestExtractUserIDFromAppData(t *testing.T) {
	cases := []struct {
		name   string
		rc     int
		out    string
		wantID int64
		wantOK bool
	}{
		{
			name:   "xml_value_attr",
			out:    `<long name="rbx_user_id" value="123456789" />`,
			wantID: 123456789,
			wantOK: true,
		},
		{
			name:   "xml_string_element",
			out:    `<string name="UserId">987654321</string>`,
			wantID: 987654321,
			wantOK: true,
		},
		{
			name:   "json_numeric_log",
			out:    `2026-01-01 INFO {"userId": 555666777, "status": "ok"}`,
			wantID: 555666777,
			wantOK: true,
		},
		{
			name:   "json_string_log",
			out:    `{"user_id": "444333222"}`,
			wantID: 444333222,
			wantOK: true,
		},
		{
			name:   "skips_tiny_id_for_valid_id",
			out:    `<long name="user_id" value="1000" />` + "\n" + `<long name="user_id" value="12345678" />`,
			wantID: 12345678,
			wantOK: true,
		},
		{
			name:   "rejects_zero",
			out:    `{"userId": 0}`,
			wantOK: false,
		},
		{
			name:   "rejects_tiny_id_42",
			out:    `<long name="user_id" value="42" />`,
			wantOK: false,
		},
		{
			name:   "rejects_boundary_1000",
			out:    `<long name="user_id" value="1000" />`,
			wantOK: false,
		},
		{
			name:   "rejects_non_numeric",
			out:    `{"userId": "notanumber"}`,
			wantOK: false,
		},
		{
			name:   "rejects_empty_and_nonzero_rc",
			rc:     1,
			out:    "",
			wantOK: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			runner := &fakeRootRunner{rc: tc.rc, out: tc.out}
			ext := presence.NewCookieExtractor(&android.Controller{Runner: runner})
			before := time.Now()
			gotID, gotOK := ext.ExtractUserIDFromAppData("com.roblox.client")
			if gotOK != tc.wantOK || gotID != tc.wantID {
				t.Fatalf("got (%d, %v), want (%d, %v)", gotID, gotOK, tc.wantID, tc.wantOK)
			}
			if !runner.hasDL || runner.deadline.Sub(before) > 4*time.Second+200*time.Millisecond {
				t.Fatalf("expected context timeout <= 4s, hasDL=%v delta=%v", runner.hasDL, runner.deadline.Sub(before))
			}
		})
	}
}
