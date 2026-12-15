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
	cmds  []string
	steps []fakeStep
	idx   int
}

func (f *fakeRunner) next() fakeStep {
	if f.idx >= len(f.steps) {
		return fakeStep{rc: 0}
	}
	s := f.steps[f.idx]
	f.idx++
	return s
}

func (f *fakeRunner) RunRoot(_ context.Context, cmd string) (int, string, string) {
	f.cmds = append(f.cmds, cmd)
	s := f.next()
	return s.rc, s.out, s.errStr
}

func (f *fakeRunner) RunRootBytes(_ context.Context, cmd string) (int, []byte, string) {
	f.cmds = append(f.cmds, cmd)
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
