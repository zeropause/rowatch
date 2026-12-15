package presence_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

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
