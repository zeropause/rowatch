package presence

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/zeropause/rowatch/internal/android"
)

// PresenceType matches Roblox userPresenceType enum.
type PresenceType int

const (
	PresenceUnknown  PresenceType = -1
	PresenceOffline  PresenceType = 0
	PresenceOnline   PresenceType = 1
	PresenceInGame   PresenceType = 2
	PresenceInStudio PresenceType = 3
)

func (p PresenceType) String() string {
	switch p {
	case PresenceOffline:
		return "OFFLINE"
	case PresenceOnline:
		return "ONLINE"
	case PresenceInGame:
		return "IN_GAME"
	case PresenceInStudio:
		return "IN_STUDIO"
	default:
		return "UNKNOWN"
	}
}

// Result holds Roblox Presence API output for one user.
type Result struct {
	UserID       int64
	Username     string
	PresenceType PresenceType
	LastLocation string
	PlaceID      *int64
	RootPlaceID  *int64
	GameID       string
	AuthFailed   bool
	Error        string
}

// CookieExtractor extracts .ROBLOSECURITY from rooted Android WebView SQLite DBs.
type CookieExtractor struct {
	android *android.Controller
}

func NewCookieExtractor(ctrl *android.Controller) *CookieExtractor {
	return &CookieExtractor{android: ctrl}
}

var cookiePaths = []string{
	"/data/data/%s/app_webview/Default/Cookies",
	"/data/data/%s/app_webview/Cookies",
}

// ExtractCookie copies the package's Chromium Cookies DB via root and reads .ROBLOSECURITY via sqlite3 CLI.
func (e *CookieExtractor) ExtractCookie(pkg string) string {
	if e.android == nil || strings.TrimSpace(pkg) == "" {
		return ""
	}
	for _, tmpl := range cookiePaths {
		src := fmt.Sprintf(tmpl, pkg)
		qSrc := android.ShellQuote(src)
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		rc, _, _ := e.android.Runner.RunRoot(ctx, "test -f "+qSrc)
		cancel()
		if rc != 0 {
			continue
		}

		tmpDir, err := os.MkdirTemp("", "rowatch_ck_*")
		if err != nil {
			continue
		}
		dst := filepath.Join(tmpDir, "Cookies")
		qDst := android.ShellQuote(dst)
		ctxCp, cancelCp := context.WithTimeout(context.Background(), 10*time.Second)
		rcCp, _, _ := e.android.Runner.RunRoot(ctxCp, fmt.Sprintf(
			"cp %s %s && ([ ! -f %s ] || cp %s %s) && ([ ! -f %s ] || cp %s %s) && chmod 644 %s*",
			qSrc, qDst,
			android.ShellQuote(src+"-wal"), android.ShellQuote(src+"-wal"), android.ShellQuote(dst+"-wal"),
			android.ShellQuote(src+"-shm"), android.ShellQuote(src+"-shm"), android.ShellQuote(dst+"-shm"),
			qDst,
		))
		cancelCp()
		if rcCp == 0 {
			val := ParseCookieFromSQLite(dst)
			_ = os.RemoveAll(tmpDir)
			if val != "" {
				return val
			}
		} else {
			_ = os.RemoveAll(tmpDir)
		}
	}
	return ""
}

// parseCookieRow splits a "value<US>hex_encrypted" SQLite output row safely.
// Note: .ROBLOSECURITY contains '|' characters (_|WARNING:...|_...), so we must NEVER split on '|'.
func parseCookieRow(raw string) (val string, encrypted bool) {
	line := strings.TrimSpace(raw)
	if line == "" {
		return "", false
	}
	parts := strings.SplitN(line, "\x1f", 2)
	val = strings.TrimSpace(parts[0])
	if val != "" {
		return val, false
	}
	if len(parts) == 2 && strings.TrimSpace(parts[1]) != "" {
		return "", true
	}
	return "", false
}

// ParseCookieFromSQLite reads .ROBLOSECURITY from a SQLite Cookies file using sqlite3 CLI.
func ParseCookieFromSQLite(dbPath string) string {
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "sqlite3", "-readonly", dbPath,
		"SELECT COALESCE(value, '') || char(31) || hex(COALESCE(encrypted_value, '')) FROM cookies WHERE name = '.ROBLOSECURITY' AND host_key LIKE '%roblox.com%' ORDER BY last_access_utc DESC LIMIT 1;",
	)
	out, err := cmd.Output()
	if err != nil {
		return ""
	}
	val, encrypted := parseCookieRow(string(out))
	if val != "" {
		slog.Info("Extracted .ROBLOSECURITY cookie from WebView DB", "len", len(val))
		return val
	}
	if encrypted {
		slog.Warn("Found encrypted .ROBLOSECURITY in WebView DB; set manual 'cookie' in config.json")
	}
	return ""
}

var (
	reXMLUserID  = regexp.MustCompile(`(?i)name="[^"]*user_?id[^"]*"[^>]*value="(\d{4,15})"`)
	reXMLStrUID  = regexp.MustCompile(`(?i)name="[^"]*user_?id[^"]*"[^>]*>(\d{4,15})<`)
	reJSONUserID = regexp.MustCompile(`(?i)"user_?id"\s*:\s*"?(\d{4,15})"?`)
)

// ExtractUserIDFromAppData attempts to read the logged-in Roblox numeric userId from
// plaintext shared_prefs or app logs when .ROBLOSECURITY is encrypted (e.g. Android 12+).
func (e *CookieExtractor) ExtractUserIDFromAppData(pkg string) (int64, bool) {
	if e.android == nil || strings.TrimSpace(pkg) == "" {
		return 0, false
	}
	qPkg := android.ShellQuote(pkg)
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	cmd := fmt.Sprintf(
		"grep -rhiE 'user_?id' /data/data/%s/shared_prefs/ 2>/dev/null | head -n 30; "+
			"ls -t /data/data/%s/files/appData/logs/*.log /sdcard/Android/data/%s/files/appData/logs/*.log 2>/dev/null | head -n 1 | xargs -r grep -hiE 'user_?id' 2>/dev/null | tail -n 20",
		qPkg, qPkg, qPkg,
	)
	rc, out, _ := e.android.Runner.RunRoot(ctx, cmd)
	if rc != 0 && strings.TrimSpace(out) == "" {
		return 0, false
	}
	for _, re := range []*regexp.Regexp{reXMLUserID, reXMLStrUID, reJSONUserID} {
		for _, m := range re.FindAllStringSubmatch(out, -1) {
			if len(m) == 2 {
				if uid, err := strconv.ParseInt(m[1], 10, 64); err == nil && uid > 1000 {
					slog.Info("Auto-discovered Roblox userId from app data", "pkg", pkg, "user_id", uid)
					return uid, true
				}
			}
		}
	}
	return 0, false
}

// Client queries Roblox Users and Presence HTTP APIs with rate-limit & auth tracking.
type Client struct {
	httpClient          *http.Client
	authURL             string
	presenceURL         string
	mu                  sync.Mutex
	rateLimitUntil      time.Time
	cookieRefreshNeeded bool
	csrfToken           string
}

func NewClient() *Client {
	transport := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:        10,
		IdleConnTimeout:     60 * time.Second,
		TLSHandshakeTimeout: 5 * time.Second,
	}
	return &Client{
		httpClient: &http.Client{
			Timeout:   10 * time.Second,
			Transport: transport,
		},
		authURL:     "https://users.roblox.com/v1/users/authenticated",
		presenceURL: "https://presence.roblox.com/v1/presence/users",
	}
}

func (c *Client) SetEndpointsForTest(authURL, presenceURL string) {
	c.authURL = authURL
	c.presenceURL = presenceURL
}

func (c *Client) CookieRefreshNeeded() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.cookieRefreshNeeded
}

func (c *Client) ClearCookieRefreshFlag() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.cookieRefreshNeeded = false
}

func (c *Client) RateLimitRemainingSec() float64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	rem := time.Until(c.rateLimitUntil).Seconds()
	if rem < 0 {
		return 0
	}
	return rem
}

func parseRetryAfter(hdr string) time.Duration {
	hdr = strings.TrimSpace(hdr)
	if hdr == "" {
		return 15 * time.Second
	}
	if sec, err := strconv.Atoi(hdr); err == nil {
		if sec < 1 {
			sec = 1
		} else if sec > 300 {
			sec = 300
		}
		return time.Duration(sec) * time.Second
	}
	if t, err := http.ParseTime(hdr); err == nil {
		d := time.Until(t)
		if d < time.Second {
			return time.Second
		}
		if d > 300*time.Second {
			return 300 * time.Second
		}
		return d
	}
	return 15 * time.Second
}

// GetAuthenticatedUser resolves (userID, username, ok) for a .ROBLOSECURITY cookie.
func (c *Client) GetAuthenticatedUser(cookie string) (int64, string, bool) {
	if strings.TrimSpace(cookie) == "" || c.RateLimitRemainingSec() > 0 {
		return 0, "", false
	}
	req, err := http.NewRequest(http.MethodGet, c.authURL, nil)
	if err != nil {
		return 0, "", false
	}
	req.Header.Set("Cookie", ".ROBLOSECURITY="+cookie)
	req.Header.Set("Accept", "application/json")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return 0, "", false
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))

	if resp.StatusCode == http.StatusTooManyRequests {
		d := parseRetryAfter(resp.Header.Get("Retry-After"))
		c.mu.Lock()
		c.rateLimitUntil = time.Now().Add(d)
		c.mu.Unlock()
		return 0, "", false
	}
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		c.mu.Lock()
		c.cookieRefreshNeeded = true
		c.mu.Unlock()
		return 0, "", false
	}
	if resp.StatusCode != http.StatusOK {
		return 0, "", false
	}

	var parsed struct {
		ID   int64  `json:"id"`
		Name string `json:"name"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil || parsed.ID <= 0 {
		return 0, "", false
	}
	c.ClearCookieRefreshFlag()
	return parsed.ID, parsed.Name, true
}

// GetPresences fetches Roblox presence for userIDs (batched up to 100).
func (c *Client) GetPresences(userIDs []int64, cookie string) map[int64]Result {
	out := make(map[int64]Result, len(userIDs))
	if len(userIDs) == 0 {
		return out
	}

	if rem := c.RateLimitRemainingSec(); rem > 0 {
		for _, uid := range userIDs {
			out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: fmt.Sprintf("rate limited (%.0fs)", rem)}
		}
		return out
	}

	payloadBytes, _ := json.Marshal(map[string]any{"userIds": userIDs})

	var resp *http.Response
	var body []byte
	for attempt := 0; attempt < 2; attempt++ {
		req, err := http.NewRequest(http.MethodPost, c.presenceURL, bytes.NewReader(payloadBytes))
		if err != nil {
			for _, uid := range userIDs {
				out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: err.Error()}
			}
			return out
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json")
		if cookie != "" {
			req.Header.Set("Cookie", ".ROBLOSECURITY="+cookie)
			c.mu.Lock()
			tok := c.csrfToken
			c.mu.Unlock()
			if tok != "" {
				req.Header.Set("x-csrf-token", tok)
			}
		}

		r, err := c.httpClient.Do(req)
		if err != nil {
			for _, uid := range userIDs {
				out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: err.Error()}
			}
			return out
		}
		b, _ := io.ReadAll(io.LimitReader(r.Body, 2<<20))
		_ = r.Body.Close()
		resp = r
		body = b

		// Roblox POST endpoints return 403 + x-csrf-token header on first call or token rotation.
		if resp.StatusCode == http.StatusForbidden && attempt == 0 {
			if newCSRF := strings.TrimSpace(resp.Header.Get("x-csrf-token")); newCSRF != "" {
				c.mu.Lock()
				c.csrfToken = newCSRF
				c.mu.Unlock()
				continue
			}
		}
		break
	}

	if resp.StatusCode == http.StatusTooManyRequests {
		d := parseRetryAfter(resp.Header.Get("Retry-After"))
		c.mu.Lock()
		c.rateLimitUntil = time.Now().Add(d)
		c.mu.Unlock()
		for _, uid := range userIDs {
			out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: "HTTP 429 rate limited"}
		}
		return out
	}
	if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden {
		slog.Warn("Roblox Presence API auth error", "status", resp.StatusCode, "has_cookie", cookie != "")
		if cookie != "" {
			c.mu.Lock()
			c.cookieRefreshNeeded = true
			c.mu.Unlock()
		}
		for _, uid := range userIDs {
			out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, AuthFailed: true, Error: fmt.Sprintf("HTTP %d", resp.StatusCode)}
		}
		return out
	}
	if resp.StatusCode != http.StatusOK {
		for _, uid := range userIDs {
			out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: fmt.Sprintf("HTTP %d", resp.StatusCode)}
		}
		return out
	}

	var parsed struct {
		UserPresences []struct {
			UserID           int64  `json:"userId"`
			UserPresenceType int    `json:"userPresenceType"`
			LastLocation     string `json:"lastLocation"`
			PlaceID          *int64 `json:"placeId"`
			RootPlaceID      *int64 `json:"rootPlaceId"`
			GameID           string `json:"gameId"`
		} `json:"userPresences"`
	}
	if err := json.Unmarshal(body, &parsed); err != nil {
		for _, uid := range userIDs {
			out[uid] = Result{UserID: uid, PresenceType: PresenceUnknown, Error: err.Error()}
		}
		return out
	}

	if cookie != "" {
		c.ClearCookieRefreshFlag()
	}
	for _, up := range parsed.UserPresences {
		out[up.UserID] = Result{
			UserID:       up.UserID,
			PresenceType: PresenceType(up.UserPresenceType),
			LastLocation: up.LastLocation,
			PlaceID:      up.PlaceID,
			RootPlaceID:  up.RootPlaceID,
			GameID:       up.GameID,
		}
	}
	return out
}
