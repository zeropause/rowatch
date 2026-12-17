package watchdog_test

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/config"
	"github.com/zeropause/rowatch/internal/presence"
	"github.com/zeropause/rowatch/internal/watchdog"
)

type wdRunner struct {
	alive       atomic.Bool
	launched    atomic.Int32
	onForceStop func()
}

func (r *wdRunner) RunRoot(_ context.Context, cmd string) (int, string, string) {
	if len(cmd) >= 5 && cmd[:5] == "pidof" {
		if r.alive.Load() {
			return 0, "999\n", ""
		}
		return 1, "", ""
	}
	if strings.HasPrefix(cmd, "am force-stop") {
		if r.onForceStop != nil {
			r.onForceStop()
		}
		return 0, "", ""
	}
	if len(cmd) >= 8 && cmd[:8] == "am start" {
		r.launched.Add(1)
		return 0, "Starting", ""
	}
	return 0, "", ""
}

func (r *wdRunner) RunRootBytes(ctx context.Context, cmd string) (int, []byte, string) {
	rc, out, err := r.RunRoot(ctx, cmd)
	return rc, []byte(out), err
}

func TestWatchdogCheckOnceHealthyAndReconnect(t *testing.T) {
	var presType atomic.Int32
	presType.Store(2) // InGame

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewEncoder(w).Encode(map[string]any{
			"userPresences": []map[string]any{
				{"userId": 1001, "userPresenceType": presType.Load(), "lastLocation": "Game"},
			},
		})
	}))
	defer srv.Close()

	runner := &wdRunner{}
	runner.alive.Store(true)
	ctrl := &android.Controller{Runner: runner}
	pres := presence.NewClient()
	pres.SetEndpointsForTest(srv.URL+"/auth", srv.URL)

	uid := int64(1001)
	cfg := config.DefaultAppConfig()
	cfg.PrivateURL = "roblox://placeId=1"
	cfg.Watchdog.FailThreshold = 2
	cfg.Watchdog.PostLaunchWaitSec = 0
	cfg.Watchdog.LaunchGracePeriodSec = 0
	cfg.Watchdog.ExtractCookiesFromRoot = false
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "R1", UserID: &uid}}

	mgr := watchdog.NewManager(cfg, ctrl, pres, nil, nil, nil)

	// Healthy checks should not trigger launch
	mgr.CheckOnce()
	mgr.CheckOnce()
	if runner.launched.Load() != 0 {
		t.Fatalf("expected 0 launches when healthy, got %d", runner.launched.Load())
	}

	// Presence drops from IN_GAME to ONLINE (kicked/disconnected) -> reconnects immediately!
	presType.Store(1)
	mgr.CheckOnce()
	if runner.launched.Load() != 1 {
		t.Fatalf("expected immediate reconnect when dropping from IN_GAME to ONLINE, got %d", runner.launched.Load())
	}
}

func TestWatchdogNetworkOutageThenImmediateReconnectOnRecovery(t *testing.T) {
	var mode atomic.Int32 // 0=online(InGame), 1=503(outage), 2=online(Offline)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch mode.Load() {
		case 1:
			w.WriteHeader(http.StatusServiceUnavailable)
		case 2:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"userPresences": []map[string]any{
					{"userId": 1001, "userPresenceType": 0, "lastLocation": "Offline"},
				},
			})
		default:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"userPresences": []map[string]any{
					{"userId": 1001, "userPresenceType": 2, "lastLocation": "Game"},
				},
			})
		}
	}))
	defer srv.Close()

	runner := &wdRunner{}
	runner.alive.Store(true)
	ctrl := &android.Controller{Runner: runner}
	pres := presence.NewClient()
	pres.SetEndpointsForTest(srv.URL+"/auth", srv.URL)

	uid := int64(1001)
	cfg := config.DefaultAppConfig()
	cfg.PrivateURL = "roblox://placeId=1"
	cfg.Watchdog.FailThreshold = 3
	cfg.Watchdog.PostLaunchWaitSec = 0
	cfg.Watchdog.LaunchGracePeriodSec = 0
	cfg.Watchdog.ExtractCookiesFromRoot = false
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "R1", UserID: &uid}}

	mgr := watchdog.NewManager(cfg, ctrl, pres, nil, nil, nil)

	// 1. Healthy initially
	mgr.CheckOnce()
	st, _ := mgr.GetState("com.roblox.client")
	if st.Status != watchdog.StatusHealthy || runner.launched.Load() != 0 {
		t.Fatalf("expected healthy initially, got %s launches=%d", st.Status, runner.launched.Load())
	}

	// 2. Internet/API goes down -> degraded, does NOT launch while offline
	mode.Store(1)
	mgr.CheckOnce()
	st, _ = mgr.GetState("com.roblox.client")
	if st.Status != watchdog.StatusDegraded || runner.launched.Load() != 0 {
		t.Fatalf("expected degraded during outage with 0 launches, got %s launches=%d", st.Status, runner.launched.Load())
	}

	// 3. Internet recovers, Roblox is OFFLINE (Error 277) -> IMMEDIATELY reconnects on 1st check (even though FailThreshold=3)
	mode.Store(2)
	mgr.CheckOnce()
	if runner.launched.Load() != 1 {
		t.Fatalf("expected immediate reconnect on recovery when OFFLINE, got %d launches", runner.launched.Load())
	}
}

func TestWatchdogExpiredCookieFallsBackToUnauthenticatedPresence(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Cookie") != "" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"userPresences": []map[string]any{
				{"userId": 1001, "userPresenceType": 0, "lastLocation": "Offline"},
			},
		})
	}))
	defer srv.Close()

	runner := &wdRunner{}
	runner.alive.Store(true)
	ctrl := &android.Controller{Runner: runner}
	pres := presence.NewClient()
	pres.SetEndpointsForTest(srv.URL+"/auth", srv.URL)

	uid := int64(1001)
	cfg := config.DefaultAppConfig()
	cfg.PrivateURL = "roblox://placeId=1"
	cfg.Watchdog.FailThreshold = 1
	cfg.Watchdog.PostLaunchWaitSec = 0
	cfg.Watchdog.LaunchGracePeriodSec = 0
	cfg.Watchdog.ExtractCookiesFromRoot = false
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "R1", UserID: &uid, Cookie: "EXPIRED"}}

	mgr := watchdog.NewManager(cfg, ctrl, pres, nil, nil, nil)
	mgr.CheckOnce()
	if runner.launched.Load() != 1 {
		t.Fatalf("expected fallback to unauthenticated presence to detect OFFLINE and reconnect, got %d launches", runner.launched.Load())
	}
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestWatchdogCheckOnceLogsHeartbeat(t *testing.T) {
	var logBuf syncBuffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelInfo})))
	defer slog.SetDefault(prev)

	runner := &wdRunner{}
	runner.alive.Store(true)
	ctrl := &android.Controller{Runner: runner}

	cfg := config.DefaultAppConfig()
	cfg.PrivateURL = "roblox://placeId=1"
	cfg.Watchdog.UsePresenceAPI = false
	cfg.Watchdog.ExtractCookiesFromRoot = false
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "Main"}}

	mgr := watchdog.NewManager(cfg, ctrl, nil, nil, nil, nil)
	mgr.CheckOnce()

	out := logBuf.String()
	for _, want := range []string{`msg="Watchdog check"`, "label=Main", "pid_alive=true", "presence=UNKNOWN", "status=healthy", "failures=0", "restarts=0"} {
		if !strings.Contains(out, want) {
			t.Fatalf("expected heartbeat log to contain %q, got:\n%s", want, out)
		}
	}
}

func TestWatchdogStopInterruptsReconnectSleep(t *testing.T) {
	forceStopped := make(chan struct{}, 1)
	runner := &wdRunner{
		onForceStop: func() {
			select {
			case forceStopped <- struct{}{}:
			default:
			}
		},
	}
	runner.alive.Store(false)
	ctrl := &android.Controller{Runner: runner}

	cfg := config.DefaultAppConfig()
	cfg.PrivateURL = "roblox://placeId=1"
	cfg.Watchdog.UsePresenceAPI = false
	cfg.Watchdog.ExtractCookiesFromRoot = false
	cfg.Watchdog.CheckIntervalSec = 60
	cfg.Watchdog.PostLaunchWaitSec = 10
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "R1"}}

	mgr := watchdog.NewManager(cfg, ctrl, nil, nil, nil, nil)
	mgr.Start()

	select {
	case <-forceStopped:
	case <-time.After(2 * time.Second):
		mgr.Stop()
		t.Fatal("timed out waiting for ForceStop during initial check")
	}

	start := time.Now()
	mgr.Stop()
	elapsed := time.Since(start)
	if elapsed > 500*time.Millisecond {
		t.Fatalf("expected Stop() to interrupt reconnect sleep promptly, took %v", elapsed)
	}
	if runner.launched.Load() != 0 {
		t.Fatalf("expected launch to be aborted when stopped mid-reconnect, got %d launches", runner.launched.Load())
	}
}

