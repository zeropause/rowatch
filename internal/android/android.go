package android

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

var pngMagic = []byte{0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a}

const minValidPNGBytes = 100

// SystemMetrics holds a snapshot of Android device health.
type SystemMetrics struct {
	CPUPercent   float64
	MemUsedGB    float64
	MemTotalGB   float64
	UptimeHours  float64
	BatteryTempC *float64
}

// RootRunner abstracts root command execution for unit testing.
type RootRunner interface {
	RunRoot(ctx context.Context, cmd string) (int, string, string)
	RunRootBytes(ctx context.Context, cmd string) (int, []byte, string)
}

// Controller interacts with Android via su/sh commands.
type Controller struct {
	Runner RootRunner
	mu     sync.Mutex
}

// NewController creates an AndroidController using real su/sh execution.
func NewController() *Controller {
	c := &Controller{}
	c.Runner = c
	return c
}

// ShellQuote wraps s in single quotes safely for POSIX sh.
func ShellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", "'\"'\"'") + "'"
}

func execRoot(ctx context.Context, cmd string) (int, []byte, string) {
	shell := "su"
	args := []string{"-c", cmd}
	if runtime.GOOS != "windows" && os.Geteuid() == 0 {
		shell = "sh"
	}
	c := exec.CommandContext(ctx, shell, args...)
	configureCommandIsolation(c)
	var stdout, stderr bytes.Buffer
	c.Stdout = &stdout
	c.Stderr = &stderr
	err := c.Run()
	rc := 0
	if err != nil {
		var exitErr *exec.ExitError
		if ok := errorAs(err, &exitErr); ok {
			rc = exitErr.ExitCode()
		} else if ctx.Err() != nil {
			rc = -1
		} else {
			rc = 1
		}
	}
	return rc, stdout.Bytes(), strings.TrimSpace(stderr.String())
}

func errorAs[T error](err error, target *T) bool {
	for err != nil {
		if x, ok := err.(T); ok {
			*target = x
			return true
		}
		type unwrapper interface{ Unwrap() error }
		u, ok := err.(unwrapper)
		if !ok {
			return false
		}
		err = u.Unwrap()
	}
	return false
}

// RunRoot executes a shell command as root and returns (exitCode, stdout, stderr).
func (c *Controller) RunRoot(ctx context.Context, cmd string) (int, string, string) {
	rc, out, errStr := execRoot(ctx, cmd)
	return rc, string(out), errStr
}

// RunRootBytes executes a shell command as root and returns raw stdout bytes.
func (c *Controller) RunRootBytes(ctx context.Context, cmd string) (int, []byte, string) {
	return execRoot(ctx, cmd)
}

func (c *Controller) runner() RootRunner {
	if c.Runner != nil {
		return c.Runner
	}
	return c
}

func runRootT(r RootRunner, timeout time.Duration, cmd string) (int, string, string) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	return r.RunRoot(ctx, cmd)
}

func runRootBytesT(r RootRunner, timeout time.Duration, cmd string) (int, []byte, string) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	return r.RunRootBytes(ctx, cmd)
}

// IsProcessRunning checks if pkg is actively running (not frozen/cached in Android's
// LRU cache with oom_score_adj >= 900) via pidof -> /proc/<pid>/oom_score_adj.
func (c *Controller) IsProcessRunning(pkg string) bool {
	r := c.runner()
	q := ShellQuote(pkg)

	rc, out, _ := runRootT(r, 4*time.Second, fmt.Sprintf(
		"pids=$(pidof %s 2>/dev/null); if [ -z \"$pids\" ]; then exit 1; fi; "+
			"for p in $pids; do adj=$(cat /proc/$p/oom_score_adj 2>/dev/null || echo 0); "+
			"if [ \"$adj\" -lt 900 ] 2>/dev/null; then echo \"$p:$adj\"; exit 0; fi; done; exit 2",
		q,
	))
	if rc == 0 && strings.TrimSpace(out) != "" {
		return true
	}
	if rc == 2 {
		slog.Info("Process found only in Android cached state (oom_score_adj >= 900); treating as not running", "pkg", pkg)
		return false
	}

	return false
}

// ForceStop terminates pkg with 3-tier fallback.
func (c *Controller) ForceStop(pkg string) bool {
	r := c.runner()
	q := ShellQuote(pkg)
	if rc, _, _ := runRootT(r, 15*time.Second, "am force-stop --user 0 "+q); rc == 0 {
		return true
	}
	if rc, _, _ := runRootT(r, 15*time.Second, "cmd activity force-stop "+q); rc == 0 {
		return true
	}
	rc, _, _ := runRootT(r, 10*time.Second, "pkill -f "+q)
	return rc == 0
}

// LaunchRoblox starts pkg with deep-link URL using 3-tier Android intent fallbacks.
func (c *Controller) LaunchRoblox(pkg, url string, postLaunchWaitSec int) (bool, string) {
	r := c.runner()
	qPkg := ShellQuote(pkg)
	qURL := ShellQuote(url)

	wait := func() {
		if postLaunchWaitSec > 0 {
			time.Sleep(time.Duration(postLaunchWaitSec) * time.Second)
		}
	}

	if rc, _, _ := runRootT(r, 20*time.Second, fmt.Sprintf("am start --user 0 -a android.intent.action.VIEW -d %s -p %s", qURL, qPkg)); rc == 0 {
		wait()
		return true, "Launched via am start (VIEW -p)"
	}
	if rc, _, _ := runRootT(r, 20*time.Second, fmt.Sprintf("cmd activity start-activity --user 0 -a android.intent.action.VIEW -d %s -p %s", qURL, qPkg)); rc == 0 {
		wait()
		return true, "Launched via cmd activity start-activity"
	}
	if rc, _, _ := runRootT(r, 20*time.Second, fmt.Sprintf("monkey -p %s -c android.intent.category.LAUNCHER 1", qPkg)); rc == 0 {
		_, _, _ = runRootT(r, 15*time.Second, fmt.Sprintf("am start --user 0 -a android.intent.action.VIEW -d %s -p %s", qURL, qPkg))
		wait()
		return true, "Launched via monkey + VIEW"
	}
	return false, "All launch attempts failed"
}

// IsValidPNGBytes checks PNG magic header and minimum size.
func IsValidPNGBytes(data []byte) bool {
	return len(data) >= minValidPNGBytes && bytes.HasPrefix(data, pngMagic)
}

// IsValidPNGFile checks whether path is a valid non-trivial PNG file.
func IsValidPNGFile(path string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.Size() < minValidPNGBytes {
		return false
	}
	hdr := make([]byte, len(pngMagic))
	n, err := f.Read(hdr)
	if err != nil || n < len(pngMagic) {
		return false
	}
	return bytes.Equal(hdr, pngMagic)
}

// CleanupLocalTempShots removes stale rowatch_shot_*.png / rowatch_cap_*.png files older than maxAge.
func CleanupLocalTempShots(dir string, maxAge time.Duration) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	cutoff := time.Now().Add(-maxAge)
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		name := e.Name()
		if !strings.HasSuffix(name, ".png") {
			continue
		}
		if !strings.HasPrefix(name, "rowatch_shot_") && !strings.HasPrefix(name, "rowatch_cap_") {
			continue
		}
		if info, err := e.Info(); err == nil && info.ModTime().Before(cutoff) {
			_ = os.Remove(filepath.Join(dir, name))
		}
	}
}

func (c *Controller) ensureDisplayAwake() {
	r := c.runner()
	rc, out, _ := runRootT(r, 3*time.Second, "dumpsys power 2>/dev/null | grep -E 'mWakefulness=|Display Power:' | head -n 4")
	if rc != 0 || strings.TrimSpace(out) == "" {
		_, out, _ = runRootT(r, 3*time.Second, "dumpsys display 2>/dev/null | grep -E 'mScreenState=|state=' | head -n 4")
	}
	lower := strings.ToLower(out)
	if strings.Contains(lower, "asleep") || strings.Contains(lower, "dozing") || strings.Contains(lower, "state=off") {
		slog.Info("Display appears asleep; waking screen before screenshot")
		_, _, _ = runRootT(r, 3*time.Second, "svc power stayon true; input keyevent 224")
		time.Sleep(400 * time.Millisecond)
	}
}

func logScreenshotCaptured(tier, path string, start time.Time) {
	var kb int64
	if info, err := os.Stat(path); err == nil {
		kb = info.Size() / 1024
	}
	slog.Info("Screenshot captured", "tier", tier, "kb", kb, "ms", time.Since(start).Milliseconds())
}

// CaptureScreenshot captures a PNG screenshot using a 3-tier pipeline avoiding /sdcard FUSE issues.
func (c *Controller) CaptureScreenshot(shotDir string) string {
	start := time.Now()
	r := c.runner()
	tmpDir := os.TempDir()
	CleanupLocalTempShots(tmpDir, 10*time.Minute)
	_, _, _ = runRootT(r, 3*time.Second, "find /data/local/tmp -maxdepth 1 -name 'rowatch_cap_*.png' -type f -mmin +10 -delete 2>/dev/null")

	c.ensureDisplayAwake()

	uid := strconv.FormatInt(time.Now().UnixNano(), 36)
	localOut := filepath.Join(tmpDir, "rowatch_shot_"+uid+".png")

	// Tier 1: /data/local/tmp staging -> cp -> chmod 644 -> rm -f staging
	stagePath := "/data/local/tmp/rowatch_cap_" + uid + ".png"
	qStage := ShellQuote(stagePath)
	qLocal := ShellQuote(localOut)
	rc1, _, err1 := runRootT(r, 8*time.Second, fmt.Sprintf("/system/bin/screencap -p %s && cp %s %s && chmod 644 %s; rc=$?; rm -f %s; exit $rc", qStage, qStage, qLocal, qLocal, qStage))
	if rc1 == 0 && IsValidPNGFile(localOut) {
		logScreenshotCaptured("tier1_staging", localOut, start)
		return localOut
	}
	_ = os.Remove(localOut)
	if rc1 == -1 {
		_, _, _ = runRootT(r, 5*time.Second, "pkill -9 screencap 2>/dev/null")
	}
	slog.Warn("Screenshot Tier 1 (/data/local/tmp) failed", "rc", rc1, "err", err1)

	// Tier 2: Direct binary stdout pipe
	rc2, rawBytes, err2 := runRootBytesT(r, 8*time.Second, "/system/bin/screencap -p")
	if rc2 == 0 && IsValidPNGBytes(rawBytes) {
		if err := os.WriteFile(localOut, rawBytes, 0o644); err == nil && IsValidPNGFile(localOut) {
			logScreenshotCaptured("tier2_stdout", localOut, start)
			return localOut
		}
		_ = os.Remove(localOut)
	}
	if rc2 == -1 {
		_, _, _ = runRootT(r, 5*time.Second, "pkill -9 screencap 2>/dev/null")
	}
	slog.Warn("Screenshot Tier 2 (stdout pipe) failed", "rc", rc2, "bytes", len(rawBytes), "err", err2)

	// Tier 3: Fallback shotDir
	if strings.TrimSpace(shotDir) == "" {
		shotDir = "/sdcard/.rowatch_shots"
	}
	shotDir = strings.TrimRight(shotDir, "/")
	sdPath := fmt.Sprintf("%s/shot_%s.png", shotDir, uid)
	qDir := ShellQuote(shotDir)
	qSD := ShellQuote(sdPath)
	rc3, _, err3 := runRootT(r, 8*time.Second, fmt.Sprintf("mkdir -p %s && find %s -maxdepth 1 -name 'shot_*.png' -type f -mmin +1440 -delete 2>/dev/null; /system/bin/screencap -p %s && chmod 644 %s", qDir, qDir, qSD, qSD))
	if rc3 == 0 {
		if IsValidPNGFile(sdPath) {
			logScreenshotCaptured("tier3_shot_dir", sdPath, start)
			return sdPath
		}
		rcCp, _, _ := runRootT(r, 8*time.Second, fmt.Sprintf("cp %s %s && chmod 644 %s; rm -f %s", qSD, qLocal, qLocal, qSD))
		if rcCp == 0 && IsValidPNGFile(localOut) {
			logScreenshotCaptured("tier3_shot_dir_cp", localOut, start)
			return localOut
		}
		_ = os.Remove(localOut)
		_, _, _ = runRootT(r, 5*time.Second, "rm -f "+qSD)
	}
	slog.Warn("Screenshot Tier 3 (shot_dir) failed", "rc", rc3, "err", err3)
	return ""
}

func (c *Controller) readProcOrRoot(path string) string {
	if raw, err := os.ReadFile(path); err == nil && len(raw) > 0 {
		return string(raw)
	}
	rc, out, _ := runRootT(c.runner(), 2*time.Second, "cat "+ShellQuote(path))
	if rc == 0 {
		return out
	}
	return ""
}

func parseProcStatCPU(text string) (idle, total uint64, ok bool) {
	for _, line := range strings.Split(text, "\n") {
		if strings.HasPrefix(line, "cpu ") {
			fields := strings.Fields(line)
			if len(fields) < 5 {
				return 0, 0, false
			}
			var sum uint64
			for _, f := range fields[1:] {
				v, err := strconv.ParseUint(f, 10, 64)
				if err != nil {
					return 0, 0, false
				}
				sum += v
			}
			idleVal, _ := strconv.ParseUint(fields[4], 10, 64)
			if len(fields) > 5 {
				iowait, _ := strconv.ParseUint(fields[5], 10, 64)
				idleVal += iowait
			}
			return idleVal, sum, true
		}
	}
	return 0, 0, false
}

const metricsSectionPrefix = "===ROWATCH_SECTION:"

type metricSource struct {
	key  string
	path string
}

var staticMetricSources = []metricSource{
	{key: "meminfo", path: "/proc/meminfo"},
	{key: "uptime", path: "/proc/uptime"},
	{key: "bat_temp", path: "/sys/class/power_supply/battery/temp"},
	{key: "bms_temp", path: "/sys/class/power_supply/bms/temp"},
	{key: "thermal_temp", path: "/sys/class/thermal/thermal_zone0/temp"},
}

func parseBatchedSections(raw string) map[string]string {
	sections := make(map[string]string)
	var curKey string
	var curBuf strings.Builder
	flush := func() {
		if curKey != "" {
			sections[curKey] = strings.TrimSpace(curBuf.String())
		}
	}
	for _, line := range strings.Split(raw, "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, metricsSectionPrefix) && strings.HasSuffix(trimmed, "===") {
			flush()
			curKey = strings.TrimSuffix(strings.TrimPrefix(trimmed, metricsSectionPrefix), "===")
			curBuf.Reset()
			continue
		}
		if curKey != "" {
			if curBuf.Len() > 0 {
				curBuf.WriteByte('\n')
			}
			curBuf.WriteString(line)
		}
	}
	flush()
	return sections
}

func (c *Controller) readStaticMetricFiles() map[string]string {
	values := make(map[string]string, len(staticMetricSources))
	var missing []metricSource
	for _, src := range staticMetricSources {
		if raw, err := os.ReadFile(src.path); err == nil && len(bytes.TrimSpace(raw)) > 0 {
			values[src.key] = string(raw)
		} else {
			missing = append(missing, src)
		}
	}
	if len(missing) == 0 {
		return values
	}

	var cmd strings.Builder
	for _, src := range missing {
		fmt.Fprintf(&cmd, "printf '\\n%s%s===\\n'; cat %s 2>/dev/null; ", metricsSectionPrefix, src.key, ShellQuote(src.path))
	}
	cmd.WriteString("true")

	_, out, _ := runRootT(c.runner(), 2*time.Second, cmd.String())
	if out != "" {
		for k, v := range parseBatchedSections(out) {
			if v != "" {
				values[k] = v
			}
		}
	}
	return values
}

// GetSystemMetrics collects CPU%, RAM GB, uptime hours, and optional battery/SoC temp.
func (c *Controller) GetSystemMetrics() SystemMetrics {
	var m SystemMetrics

	if s1 := c.readProcOrRoot("/proc/stat"); s1 != "" {
		if idle1, tot1, ok1 := parseProcStatCPU(s1); ok1 {
			time.Sleep(500 * time.Millisecond)
			if s2 := c.readProcOrRoot("/proc/stat"); s2 != "" {
				if idle2, tot2, ok2 := parseProcStatCPU(s2); ok2 && tot2 > tot1 {
					dIdle := float64(idle2 - idle1)
					dTot := float64(tot2 - tot1)
					pct := (1.0 - dIdle/dTot) * 100.0
					if pct < 0 {
						pct = 0
					} else if pct > 100 {
						pct = 100
					}
					m.CPUPercent = float64(int(pct*10+0.5)) / 10
				}
			}
		}
	}

	files := c.readStaticMetricFiles()

	if mem := files["meminfo"]; mem != "" {
		var totalKB, availKB, freeKB, bufKB, cachedKB, sreclaimKB float64
		hasAvail := false
		for _, line := range strings.Split(mem, "\n") {
			fields := strings.Fields(line)
			if len(fields) < 2 {
				continue
			}
			val, err := strconv.ParseFloat(fields[1], 64)
			if err != nil {
				continue
			}
			switch fields[0] {
			case "MemTotal:":
				totalKB = val
			case "MemAvailable:":
				availKB = val
				hasAvail = true
			case "MemFree:":
				freeKB = val
			case "Buffers:":
				bufKB = val
			case "Cached:":
				cachedKB = val
			case "SReclaimable:":
				sreclaimKB = val
			}
		}
		if totalKB > 0 {
			usedKB := totalKB - availKB
			if !hasAvail {
				usedKB = totalKB - freeKB - bufKB - cachedKB - sreclaimKB
			}
			if usedKB < 0 {
				usedKB = 0
			}
			const kbPerGB = 1024.0 * 1024.0
			m.MemTotalGB = float64(int((totalKB/kbPerGB)*100+0.5)) / 100
			m.MemUsedGB = float64(int((usedKB/kbPerGB)*100+0.5)) / 100
		}
	}

	if up := files["uptime"]; up != "" {
		fields := strings.Fields(up)
		if len(fields) >= 1 {
			if sec, err := strconv.ParseFloat(fields[0], 64); err == nil {
				m.UptimeHours = float64(int((sec/3600.0)*10+0.5)) / 10
			}
		}
	}

	for _, key := range []string{"bat_temp", "bms_temp"} {
		if raw := strings.TrimSpace(files[key]); raw != "" {
			if v, err := strconv.ParseFloat(raw, 64); err == nil {
				if v > 100 || v < -100 {
					v /= 10.0
				}
				t := float64(int(v*10+0.5)) / 10
				m.BatteryTempC = &t
				break
			}
		}
	}
	if m.BatteryTempC == nil {
		if raw := strings.TrimSpace(files["thermal_temp"]); raw != "" {
			if v, err := strconv.ParseFloat(raw, 64); err == nil {
				if v > 1000 || v < -1000 {
					v /= 1000.0
				}
				t := float64(int(v*10+0.5)) / 10
				m.BatteryTempC = &t
			}
		}
	}

	return m
}

// CheckRobloxLogDisconnected inspects the newest Roblox app log file via root to detect
// in-game disconnects/kicks (Error 267/273/277/278/279, RakNet disconnect, leaveUGCGameInternal)
// without needing a Roblox API cookie (works even when .ROBLOSECURITY is HBA-bound on Android).
func (c *Controller) CheckRobloxLogDisconnected(pkg string, sinceTS int64) (bool, string) {
	r := c.runner()
	qPkg := ShellQuote(pkg)
	cmd := fmt.Sprintf(
		"f=$(ls -t /data/data/%s/files/appData/logs/*.log /sdcard/Android/data/%s/files/appData/logs/*.log 2>/dev/null | head -n 1); "+
			"if [ -n \"$f\" ]; then "+
			"mt=$(stat -c %%Y \"$f\" 2>/dev/null || echo 0); "+
			"echo \"MTIME=$mt\"; "+
			"tail -n 300 \"$f\" 2>/dev/null | grep -niE 'Connection accepted from|Udmux|Replicator created|startGameInternal|ID_CONNECTION_LOST|ID_DISCONNECTION_NOTIFICATION|Connection lost|RakNet disconnecting|leaveUGCGameInternal|You were kicked|Same account launched|Error.?[Cc]ode[:= ]*(267|268|273|277|278|279)|Lost connection|showErrorPrompt|OnErrorPrompt' | tail -n 20; "+
			"fi",
		qPkg, qPkg,
	)
	rc, out, _ := runRootT(r, 4*time.Second, cmd)
	if rc != 0 && strings.TrimSpace(out) == "" {
		return false, ""
	}
	return ParseRobloxLogDisconnect(out, sinceTS)
}

// ParseRobloxLogDisconnect determines whether the latest matching event in Roblox log output
// is a disconnect/kick after the last join event (and after sinceTS).
func ParseRobloxLogDisconnect(out string, sinceTS int64) (bool, string) {
	var mtime int64
	lastEvent := ""
	lastIsDisconnect := false

	for _, rawLine := range strings.Split(out, "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "MTIME=") {
			if v, err := strconv.ParseInt(strings.TrimPrefix(line, "MTIME="), 10, 64); err == nil {
				mtime = v
			}
			continue
		}
		low := strings.ToLower(line)
		isJoin := strings.Contains(low, "connection accepted from") ||
			strings.Contains(low, "udmux") ||
			strings.Contains(low, "replicator created") ||
			strings.Contains(low, "startgameinternal")
		isDisc := strings.Contains(low, "id_connection_lost") ||
			strings.Contains(low, "id_disconnection_notification") ||
			strings.Contains(low, "connection lost") ||
			strings.Contains(low, "raknet disconnecting") ||
			strings.Contains(low, "leaveugcgameinternal") ||
			strings.Contains(low, "you were kicked") ||
			strings.Contains(low, "same account launched") ||
			strings.Contains(low, "lost connection") ||
			strings.Contains(low, "showerrorprompt") ||
			strings.Contains(low, "onerrorprompt") ||
			strings.Contains(low, "error code") ||
			strings.Contains(low, "errorcode")
		if isJoin {
			lastIsDisconnect = false
			lastEvent = line
		} else if isDisc {
			lastIsDisconnect = true
			lastEvent = line
		}
	}

	if sinceTS > 0 && mtime > 0 && mtime < sinceTS-2 {
		return false, ""
	}
	if lastIsDisconnect {
		snippet := lastEvent
		if len(snippet) > 90 {
			snippet = snippet[len(snippet)-90:]
		}
		return true, snippet
	}
	return false, ""
}

// RebootDevice reboots the Android device via root.
func (c *Controller) RebootDevice() bool {
	r := c.runner()
	if rc, _, _ := runRootT(r, 10*time.Second, "reboot"); rc == 0 {
		return true
	}
	rc, _, _ := runRootT(r, 10*time.Second, "setprop sys.powerctl reboot")
	return rc == 0
}
