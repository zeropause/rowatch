package android_test

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/zeropause/rowatch/internal/android"
)

type fakeStep struct {
	rc     int
	out    string
	bytes  []byte
	errStr string
}

type fakeRunner struct {
	cmds      []string
	deadlines []time.Duration
	steps     []fakeStep
	idx       int
}

func (f *fakeRunner) next() fakeStep {
	if f.idx >= len(f.steps) {
		return fakeStep{rc: 0}
	}
	s := f.steps[f.idx]
	f.idx++
	return s
}

func (f *fakeRunner) recordDeadline(ctx context.Context) {
	if dl, ok := ctx.Deadline(); ok {
		f.deadlines = append(f.deadlines, time.Until(dl))
	} else {
		f.deadlines = append(f.deadlines, 0)
	}
}

func (f *fakeRunner) RunRoot(ctx context.Context, cmd string) (int, string, string) {
	f.cmds = append(f.cmds, cmd)
	f.recordDeadline(ctx)
	s := f.next()
	return s.rc, s.out, s.errStr
}

func (f *fakeRunner) RunRootBytes(ctx context.Context, cmd string) (int, []byte, string) {
	f.cmds = append(f.cmds, cmd)
	f.recordDeadline(ctx)
	s := f.next()
	return s.rc, s.bytes, s.errStr
}

func TestIsProcessRunningAndLaunchFallback(t *testing.T) {
	r := &fakeRunner{
		steps: []fakeStep{
			{rc: 0, out: "12345\n"},
			{rc: 1, errStr: "not found"},
			{rc: 0, out: "Starting: Intent"},
		},
	}
	ctrl := &android.Controller{Runner: r}
	if !ctrl.IsProcessRunning("com.roblox.client") {
		t.Fatal("expected IsProcessRunning=true")
	}
	ok, msg := ctrl.LaunchRoblox("com.roblox.client", "roblox://placeId=1", 0)
	if !ok || !strings.Contains(msg, "cmd activity") {
		t.Fatalf("unexpected launch result: ok=%v msg=%q", ok, msg)
	}
}

func TestCaptureScreenshotTier2StdoutFallback(t *testing.T) {
	validPNG := append([]byte{0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a}, make([]byte, 120)...)
	r := &fakeRunner{
		steps: []fakeStep{
			{rc: 0},                                   // find cleanup /data/local/tmp
			{rc: 0, out: "mWakefulness=Awake\n"},      // dumpsys power
			{rc: 1, errStr: "tier1 cp failed"},        // tier 1 fails
			{rc: 0, bytes: validPNG},                  // tier 2 stdout succeeds
		},
	}
	ctrl := &android.Controller{Runner: r}
	shot := ctrl.CaptureScreenshot("")
	if shot == "" {
		t.Fatal("expected valid screenshot from Tier 2")
	}
	defer os.Remove(shot)
	if !android.IsValidPNGFile(shot) {
		t.Fatalf("expected valid PNG file at %s", shot)
	}
}

func TestCleanupLocalTempShots(t *testing.T) {
	dir := t.TempDir()
	stale := filepath.Join(dir, "rowatch_shot_old.png")
	fresh := filepath.Join(dir, "rowatch_shot_new.png")
	other := filepath.Join(dir, "keep_me.png")
	for _, p := range []string{stale, fresh, other} {
		_ = os.WriteFile(p, []byte("x"), 0o644)
	}
	oldTime := time.Now().Add(-30 * time.Minute)
	_ = os.Chtimes(stale, oldTime, oldTime)
	_ = os.Chtimes(other, oldTime, oldTime)

	android.CleanupLocalTempShots(dir, 10*time.Minute)

	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatal("expected stale temp shot to be removed")
	}
	if _, err := os.Stat(fresh); err != nil {
		t.Fatal("expected fresh temp shot to remain")
	}
	if _, err := os.Stat(other); err != nil {
		t.Fatal("expected unrelated file to remain")
	}
}

func TestCaptureScreenshotTightTimeouts(t *testing.T) {
	validPNG := append([]byte{0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a}, make([]byte, 2048)...)
	r := &fakeRunner{
		steps: []fakeStep{
			{rc: 0},                              // find cleanup (3s)
			{rc: 0, out: "mWakefulness=Awake\n"}, // dumpsys power (3s)
			{rc: 1, errStr: "tier1 fail"},        // tier 1 (8s)
			{rc: 0, bytes: validPNG},             // tier 2 (8s)
		},
	}
	ctrl := &android.Controller{Runner: r}
	shot := ctrl.CaptureScreenshot("")
	if shot == "" {
		t.Fatal("expected valid screenshot from Tier 2")
	}
	defer os.Remove(shot)

	wantMax := []time.Duration{3500 * time.Millisecond, 3500 * time.Millisecond, 8500 * time.Millisecond, 8500 * time.Millisecond}
	if len(r.deadlines) != len(wantMax) {
		t.Fatalf("expected %d root calls, got %d", len(wantMax), len(r.deadlines))
	}
	for i, maxD := range wantMax {
		if r.deadlines[i] <= 0 || r.deadlines[i] > maxD {
			t.Errorf("call %d (%s) deadline=%v, want (0, %v]", i, r.cmds[i], r.deadlines[i], maxD)
		}
	}
}

func TestGetSystemMetricsBatched(t *testing.T) {
	if _, err := os.ReadFile("/proc/meminfo"); err == nil {
		t.Skip("host /proc/meminfo is directly readable; skipping root batch mock test")
	}

	batchOut := strings.Join([]string{
		"===ROWATCH_SECTION:meminfo===",
		"MemTotal:       4194304 kB",
		"MemAvailable:   1048576 kB",
		"===ROWATCH_SECTION:uptime===",
		"5400.00 1000.00",
		"===ROWATCH_SECTION:bat_temp===",
		"365",
		"===ROWATCH_SECTION:bms_temp===",
		"===ROWATCH_SECTION:thermal_temp===",
		"45000",
	}, "\n")

	r := &fakeRunner{
		steps: []fakeStep{
			{rc: 0, out: "cpu  100 0 100 800 0 0 0 0 0 0\n"}, // /proc/stat #1
			{rc: 0, out: "cpu  150 0 150 900 0 0 0 0 0 0\n"}, // /proc/stat #2 (dIdle=100, dTot=200 => 50%)
			{rc: 0, out: batchOut},                           // single batched call
		},
	}
	ctrl := &android.Controller{Runner: r}
	m := ctrl.GetSystemMetrics()

	if len(r.cmds) != 3 {
		t.Fatalf("expected 3 root calls (2 stat + 1 batched), got %d: %v", len(r.cmds), r.cmds)
	}
	if !strings.Contains(r.cmds[2], "/proc/meminfo") || !strings.Contains(r.cmds[2], "/proc/uptime") {
		t.Fatalf("expected 3rd call to batch meminfo & uptime, got: %s", r.cmds[2])
	}
	for i, dl := range r.deadlines {
		if dl <= 0 || dl > 2500*time.Millisecond {
			t.Errorf("call %d deadline=%v, want <= 2s", i, dl)
		}
	}
	if m.CPUPercent != 50.0 {
		t.Errorf("CPUPercent=%v, want 50.0", m.CPUPercent)
	}
	if m.MemTotalGB != 4.0 || m.MemUsedGB != 3.0 {
		t.Errorf("Mem=%v/%v GB, want 3/4 GB", m.MemUsedGB, m.MemTotalGB)
	}
	if m.UptimeHours != 1.5 {
		t.Errorf("UptimeHours=%v, want 1.5", m.UptimeHours)
	}
	if m.BatteryTempC == nil || *m.BatteryTempC != 36.5 {
		t.Errorf("BatteryTempC=%v, want 36.5", m.BatteryTempC)
	}

	// Verify thermal_zone0 fallback when battery/bms are empty
	r2 := &fakeRunner{
		steps: []fakeStep{
			{rc: 1}, // /proc/stat unavailable -> no sleep
			{rc: 0, out: "===ROWATCH_SECTION:thermal_temp===\n42500\n"},
		},
	}
	m2 := (&android.Controller{Runner: r2}).GetSystemMetrics()
	if m2.BatteryTempC == nil || *m2.BatteryTempC != 42.5 {
		t.Errorf("thermal fallback BatteryTempC=%v, want 42.5", m2.BatteryTempC)
	}
}
