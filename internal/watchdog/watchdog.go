package watchdog

import (
	"fmt"
	"log/slog"
	"net"
	"strings"
	"sync"
	"time"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/config"
	"github.com/zeropause/rowatch/internal/presence"
)

// InstanceStatus represents the health state of a monitored Roblox instance.
type InstanceStatus string

const (
	StatusStarting     InstanceStatus = "starting"
	StatusHealthy      InstanceStatus = "healthy"
	StatusDegraded     InstanceStatus = "degraded"
	StatusDown         InstanceStatus = "down"
	StatusReconnecting InstanceStatus = "reconnecting"
	StatusCooldown     InstanceStatus = "cooldown"
	StatusPaused       InstanceStatus = "paused"
)

// InstanceState holds live telemetry and watchdog counters for one Roblox instance.
type InstanceState struct {
	Package             string
	Label               string
	Status              InstanceStatus
	ProcessAlive        bool
	PresenceType        presence.PresenceType
	UserID              *int64
	Username            string
	LastLocation        string
	PlaceID             *int64
	ConsecutiveFailures int
	RestartCount        int
	LastCheckTS         int64
	LastLaunchTS        int64
	LastHealthyTS       int64
	CooldownUntilTS     int64
	Paused              bool
	LastError           string
}

// UptimeSinceLaunch returns seconds since the last launch, or 0 if never launched.
func (s InstanceState) UptimeSinceLaunch() float64 {
	if s.LastLaunchTS <= 0 {
		return 0
	}
	d := float64(time.Now().Unix() - s.LastLaunchTS)
	if d < 0 {
		return 0
	}
	return d
}

// AlertFunc receives watchdog alerts (level: info|success|warning|error).
type AlertFunc func(level, title, message string)

// StateChangeFunc is called when instance states change.
type StateChangeFunc func()

// Manager runs the 2-layer background watchdog loop.
type Manager struct {
	cfg            config.AppConfig
	android        *android.Controller
	presenceClient *presence.Client
	cookieExt      *presence.CookieExtractor
	onAlert        AlertFunc
	onStateChange  StateChangeFunc

	mu                     sync.RWMutex
	states                 map[string]*InstanceState
	order                  []string
	cookies                map[string]string
	lastCookieTry          map[string]int64
	lastAuthWarnTS         int64
	cookieRejected         bool
	instLocks              map[string]*sync.Mutex
	launchLock             sync.Mutex
	pausedAll              bool
	networkDownSince       int64
	outageReconnectPending map[string]bool
	noUserIDWarned         map[string]bool
	netProbeFn             func() bool

	stopCh  chan struct{}
	stopped bool
	wg      sync.WaitGroup
}

// NewManager creates a WatchdogManager for cfg.
func NewManager(
	cfg config.AppConfig,
	ctrl *android.Controller,
	pres *presence.Client,
	ext *presence.CookieExtractor,
	onAlert AlertFunc,
	onStateChange StateChangeFunc,
) *Manager {
	m := &Manager{
		cfg:            cfg,
		android:        ctrl,
		presenceClient: pres,
		cookieExt:      ext,
		onAlert:        onAlert,
		onStateChange:  onStateChange,
		states:                 make(map[string]*InstanceState, len(cfg.Instances)),
		cookies:                make(map[string]string, len(cfg.Instances)),
		lastCookieTry:          make(map[string]int64, len(cfg.Instances)),
		instLocks:              make(map[string]*sync.Mutex, len(cfg.Instances)),
		outageReconnectPending: make(map[string]bool, len(cfg.Instances)),
		noUserIDWarned:         make(map[string]bool, len(cfg.Instances)),
		netProbeFn:             defaultNetProbe,
	}
	for _, inst := range cfg.Instances {
		var uidCopy *int64
		if inst.UserID != nil {
			v := *inst.UserID
			uidCopy = &v
		}
		m.order = append(m.order, inst.Package)
		m.states[inst.Package] = &InstanceState{
			Package:      inst.Package,
			Label:        inst.Label,
			Status:       StatusStarting,
			PresenceType: presence.PresenceUnknown,
			UserID:       uidCopy,
		}
		if inst.Cookie != "" {
			m.cookies[inst.Package] = inst.Cookie
		}
		m.instLocks[inst.Package] = &sync.Mutex{}
	}
	return m
}

func (m *Manager) Start() {
	m.mu.Lock()
	if m.stopCh != nil {
		m.mu.Unlock()
		return
	}
	ch := make(chan struct{})
	m.stopCh = ch
	m.stopped = false
	m.wg.Add(1)
	m.mu.Unlock()

	go m.loop(ch)
}

func (m *Manager) Stop() {
	m.mu.Lock()
	ch := m.stopCh
	m.stopCh = nil
	if ch != nil {
		m.stopped = true
	}
	m.mu.Unlock()
	if ch != nil {
		close(ch)
	}
	m.wg.Wait()
}

func (m *Manager) stopSignal() (<-chan struct{}, bool) {
	m.mu.RLock()
	ch, stopped := m.stopCh, m.stopped
	m.mu.RUnlock()
	return ch, stopped
}

func (m *Manager) isStopped() bool {
	_, stopped := m.stopSignal()
	return stopped
}

// sleepOrStop waits for d or until Stop() is called.
// It returns true if the full duration elapsed, or false if interrupted by Stop().
func (m *Manager) sleepOrStop(d time.Duration) bool {
	if d <= 0 {
		return !m.isStopped()
	}
	ch, stopped := m.stopSignal()
	if stopped {
		return false
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	if ch == nil {
		<-timer.C
		return true
	}
	select {
	case <-ch:
		return false
	case <-timer.C:
		return true
	}
}

func (m *Manager) logInstanceSummary(pkg string) {
	m.mu.RLock()
	st, ok := m.states[pkg]
	if !ok {
		m.mu.RUnlock()
		return
	}
	label := st.Label
	alive := st.ProcessAlive
	pres := st.PresenceType.String()
	status := string(st.Status)
	failures := st.ConsecutiveFailures
	restarts := st.RestartCount
	m.mu.RUnlock()

	slog.Info("Watchdog check",
		"label", label,
		"pid_alive", alive,
		"presence", pres,
		"status", status,
		"failures", failures,
		"restarts", restarts,
	)
}

func (m *Manager) loop(stopCh chan struct{}) {
	defer m.wg.Done()
	m.CheckOnce()

	select {
	case <-stopCh:
		return
	default:
	}

	interval := time.Duration(m.cfg.Watchdog.CheckIntervalSec) * time.Second
	if interval <= 0 {
		interval = 30 * time.Second
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	for {
		select {
		case <-stopCh:
			return
		case <-ticker.C:
			m.CheckOnce()
		}
	}
}

func (m *Manager) emitAlert(level, title, msg string) {
	if m.onAlert != nil {
		m.onAlert(level, title, msg)
	}
}

func (m *Manager) emitStateChange() {
	if m.onStateChange != nil {
		m.onStateChange()
	}
}

func (m *Manager) resolveIdentity(inst config.InstanceConfig, forceRefresh bool) {
	m.mu.RLock()
	st := m.states[inst.Package]
	cookie := m.cookies[inst.Package]
	lastTry := m.lastCookieTry[inst.Package]
	uid := st.UserID
	m.mu.RUnlock()

	now := time.Now().Unix()
	if (cookie == "" || forceRefresh) && m.cfg.Watchdog.ExtractCookiesFromRoot && m.cookieExt != nil {
		if now-lastTry >= 60 {
			m.mu.Lock()
			m.lastCookieTry[inst.Package] = now
			m.mu.Unlock()
			if extracted := m.cookieExt.ExtractCookie(inst.Package); extracted != "" {
				cookie = extracted
				m.mu.Lock()
				m.cookies[inst.Package] = extracted
				m.mu.Unlock()
			}
		}
	}

	if cookie != "" && (uid == nil || forceRefresh) && m.presenceClient != nil {
		if resolvedID, uname, ok := m.presenceClient.GetAuthenticatedUser(cookie); ok {
			m.mu.Lock()
			st.UserID = &resolvedID
			st.Username = uname
			m.mu.Unlock()
			return
		}
	}

	// Fallback when .ROBLOSECURITY is encrypted (Android 12+) or unavailable:
	// auto-discover numeric userId from Roblox shared_prefs / logs so public Presence API still works.
	if uid == nil && m.cfg.Watchdog.ExtractCookiesFromRoot && m.cookieExt != nil {
		if now-lastTry >= 60 || lastTry == now {
			if discoveredID, ok := m.cookieExt.ExtractUserIDFromAppData(inst.Package); ok {
				m.mu.Lock()
				st.UserID = &discoveredID
				m.mu.Unlock()
			}
		}
	}
}

// CheckOnce runs one full 2-layer health check cycle across all non-paused instances.
func (m *Manager) CheckOnce() {
	if m.IsAllPaused() || m.isStopped() {
		return
	}

	now := time.Now().Unix()
	type checkTarget struct {
		inst config.InstanceConfig
		st   *InstanceState
	}
	var targets []checkTarget
	for _, inst := range m.cfg.Instances {
		m.mu.RLock()
		st := m.states[inst.Package]
		paused := st.Paused
		m.mu.RUnlock()
		if !paused {
			targets = append(targets, checkTarget{inst: inst, st: st})
		}
	}
	if len(targets) == 0 {
		return
	}

	// Layer 1: Local Android process checks & identity resolution
	var userIDs []int64
	var firstCookie string
	for _, t := range targets {
		if m.isStopped() {
			return
		}
		alive := false
		func() {
			defer func() {
				if r := recover(); r != nil {
					slog.Error("Recovered panic in process check", "pkg", t.inst.Package, "err", r)
				}
			}()
			alive = m.android.IsProcessRunning(t.inst.Package)
		}()

		m.mu.Lock()
		t.st.ProcessAlive = alive
		t.st.LastCheckTS = now
		m.mu.Unlock()

		if m.cfg.Watchdog.UsePresenceAPI {
			m.resolveIdentity(t.inst, false)
			m.mu.RLock()
			if t.st.UserID != nil {
				userIDs = append(userIDs, *t.st.UserID)
			}
			if firstCookie == "" && m.cookies[t.inst.Package] != "" {
				firstCookie = m.cookies[t.inst.Package]
			}
			m.mu.RUnlock()
		}
	}

	if m.isStopped() {
		return
	}

	// Layer 2: Batched Roblox Presence API query (+ one-shot cookie refresh on 401/403
	// + unauthenticated fallback if cookie is expired/invalid)
	presences := make(map[int64]presence.Result)
	networkError := false
	rateLimited := false

	if m.cfg.Watchdog.UsePresenceAPI && len(userIDs) > 0 && m.presenceClient != nil && !m.isCookieRejected() {
		presences = m.presenceClient.GetPresences(userIDs, firstCookie)
		if m.presenceClient.CookieRefreshNeeded() {
			if m.cfg.Watchdog.ExtractCookiesFromRoot {
				for _, t := range targets {
					m.resolveIdentity(t.inst, true)
				}
			}
			m.mu.RLock()
			var newCookie string
			for _, t := range targets {
				if c := m.cookies[t.inst.Package]; c != "" {
					newCookie = c
					break
				}
			}
			m.mu.RUnlock()
			if newCookie != "" && newCookie != firstCookie {
				presences = m.presenceClient.GetPresences(userIDs, newCookie)
				if !m.presenceClient.CookieRefreshNeeded() {
					m.setCookieRejected(false)
				}
			}
			if m.presenceClient.CookieRefreshNeeded() {
				m.setCookieRejected(true)
				m.mu.Lock()
				shouldWarn := now-m.lastAuthWarnTS >= 300
				if shouldWarn {
					m.lastAuthWarnTS = now
				}
				m.mu.Unlock()
				if shouldWarn {
					slog.Warn("Roblox cookie rejected (401 — likely Android HBA-bound); switching to local Roblox log + network outage watchdog (paste a browser .ROBLOSECURITY cookie in config.json to re-enable Presence API)")
				}
			}
		}

		// Inspect whether the batch call failed due to network outage vs HTTP 429 rate limit
		anyValid := false
		for _, pr := range presences {
			if pr.PresenceType != presence.PresenceUnknown {
				anyValid = true
				break
			}
			if pr.Error != "" {
				low := strings.ToLower(pr.Error)
				if strings.Contains(low, "429") || strings.Contains(low, "rate limit") {
					rateLimited = true
				} else if !pr.AuthFailed {
					networkError = true
				}
			}
		}
		if anyValid {
			networkError = false
			rateLimited = false
		}
	} else if m.cfg.Watchdog.UsePresenceAPI && (len(userIDs) == 0 || m.isCookieRejected()) && m.presenceClient != nil {
		// No usable cookie/user_id; probe internet reachability directly so we still
		// detect internet outages and reconnect Roblox (Error 277) once internet returns.
		if m.netProbeFn != nil && !m.netProbeFn() {
			networkError = true
		}
	}

	// Track internet outage state across ticks
	m.mu.Lock()
	if networkError {
		if m.networkDownSince == 0 {
			m.networkDownSince = now
			slog.Warn("Internet / Roblox API unreachable; pausing reconnects until connection recovers")
			m.mu.Unlock()
			m.emitAlert("warning", "Network Offline", "Waiting for internet to recover before reconnecting")
			m.mu.Lock()
		}
		// Mark all currently alive instances as needing reconnect/verification once internet returns
		for _, t := range targets {
			if t.st.ProcessAlive {
				m.outageReconnectPending[t.inst.Package] = true
			}
			t.st.Status = StatusDegraded
			t.st.LastError = "Network offline (waiting for recovery)"
		}
		m.mu.Unlock()
		m.emitStateChange()
		for _, t := range targets {
			m.logInstanceSummary(t.inst.Package)
		}
		return
	}
	if m.networkDownSince != 0 {
		downSec := now - m.networkDownSince
		m.networkDownSince = 0
		slog.Info("Internet connectivity recovered", "downtime_sec", downSec)
		m.mu.Unlock()
		m.emitAlert("info", "Network Recovered", fmt.Sprintf("Offline for %ds — checking Roblox status", downSec))
		m.mu.Lock()
	}
	m.mu.Unlock()

	// Evaluate health and trigger reconnects if needed
	for _, t := range targets {
		if m.isStopped() {
			return
		}
		st := t.st
		m.mu.Lock()
		if st.LastLaunchTS > 0 && (now-st.LastLaunchTS) < int64(m.cfg.Watchdog.LaunchGracePeriodSec) {
			if st.ProcessAlive {
				st.Status = StatusStarting
				st.ConsecutiveFailures = 0
				m.mu.Unlock()
				continue
			}
		}

		if st.CooldownUntilTS > now {
			st.Status = StatusCooldown
			m.mu.Unlock()
			continue
		}

		pendingOutage := m.outageReconnectPending[t.inst.Package]
		failReason := ""
		immediateReconnect := false

		if !st.ProcessAlive {
			failReason = "Android process not running"
			immediateReconnect = true
		} else {
			// Layer 1.5: Local Roblox app log disconnect/kick detection (works without cookie / HBA!)
			lastLaunch := st.LastLaunchTS
			m.mu.Unlock()
			logDisc, logSnippet := m.android.CheckRobloxLogDisconnected(t.inst.Package, lastLaunch)
			m.mu.Lock()
			if logDisc {
				failReason = "Roblox disconnected/kicked (" + logSnippet + ")"
				immediateReconnect = true
			}
		}

		if failReason == "" && m.cfg.Watchdog.UsePresenceAPI && st.UserID != nil && !m.cookieRejected {
			if pr, ok := presences[*st.UserID]; ok {
				prevPresence := st.PresenceType
				if pr.PresenceType != presence.PresenceUnknown {
					if prevPresence != pr.PresenceType {
						slog.Info("Roblox presence changed", "label", st.Label, "from", prevPresence.String(), "to", pr.PresenceType.String())
					}
					st.PresenceType = pr.PresenceType
					st.LastLocation = pr.LastLocation
					st.PlaceID = pr.PlaceID
				}
				if pr.PresenceType == presence.PresenceInGame {
					if t.inst.ExpectedPlaceID != nil && pr.PlaceID != nil && *pr.PlaceID != *t.inst.ExpectedPlaceID {
						failReason = fmt.Sprintf("Wrong Place ID (%d != %d)", *pr.PlaceID, *t.inst.ExpectedPlaceID)
					} else {
						delete(m.outageReconnectPending, t.inst.Package)
					}
				} else if pr.PresenceType != presence.PresenceUnknown {
					failReason = fmt.Sprintf("Presence is %s (not IN_GAME)", pr.PresenceType.String())
					if pendingOutage {
						failReason = fmt.Sprintf("Not in-game (%s) after network outage", pr.PresenceType.String())
						immediateReconnect = true
					} else if prevPresence == presence.PresenceInGame {
						// Was actively InGame and suddenly dropped to Offline/Online (kicked / Error 267 / 277)
						// -> reconnect immediately on this check!
						failReason = fmt.Sprintf("Dropped from IN_GAME to %s (kicked/disconnected)", pr.PresenceType.String())
						immediateReconnect = true
					}
				} else {
					// PresenceUnknown (e.g. HTTP 429 or transient error): do NOT reset ConsecutiveFailures
					// and do NOT falsely mark HEALTHY.
					if rateLimited {
						st.Status = StatusDegraded
						st.LastError = "Presence API rate limited (429)"
						m.mu.Unlock()
						continue
					}
					if pendingOutage {
						failReason = "Presence unknown after network outage"
						immediateReconnect = true
					} else {
						st.Status = StatusDegraded
						st.LastError = "Presence check returned unknown"
						m.mu.Unlock()
						continue
					}
				}
			}
		} else if failReason == "" && m.cfg.Watchdog.UsePresenceAPI && (st.UserID == nil || m.cookieRejected) {
			if pendingOutage {
				failReason = "Network recovered (reconnecting after outage)"
				immediateReconnect = true
			} else if st.UserID == nil && !m.noUserIDWarned[t.inst.Package] {
				m.noUserIDWarned[t.inst.Package] = true
				slog.Warn("Presence API enabled but user_id/cookie unavailable; using local log + network watchdog", "pkg", t.inst.Package)
			}
		}

		if failReason == "" {
			// Check optional max_uptime_sec
			if m.cfg.Watchdog.MaxUptimeSec > 0 && st.LastLaunchTS > 0 && (now-st.LastLaunchTS) >= int64(m.cfg.Watchdog.MaxUptimeSec) {
				failReason = "Scheduled max_uptime_sec reached"
			}
		}

		if failReason == "" {
			wasDown := st.ConsecutiveFailures > 0 || st.Status != StatusHealthy
			st.ConsecutiveFailures = 0
			st.Status = StatusHealthy
			st.LastHealthyTS = now
			if m.cfg.Watchdog.UsePresenceAPI && m.cookieRejected && m.presenceClient != nil {
				st.LastError = "Local watchdog active (PID + logs; HBA cookie 401)"
			} else if m.cfg.Watchdog.UsePresenceAPI && st.UserID == nil && m.presenceClient != nil {
				st.LastError = "Local watchdog active (PID + logs)"
			} else {
				st.LastError = ""
			}
			delete(m.outageReconnectPending, t.inst.Package)
			m.mu.Unlock()
			if wasDown {
				m.emitStateChange()
			}
			continue
		}

		st.ConsecutiveFailures++
		st.LastError = failReason
		// Reconnect immediately if process is dead or recovering from a network outage;
		// otherwise wait for fail_threshold consecutive Presence API failures.
		if !immediateReconnect && st.ConsecutiveFailures < m.cfg.Watchdog.FailThreshold {
			st.Status = StatusDegraded
			m.mu.Unlock()
			m.emitStateChange()
			continue
		}

		delete(m.outageReconnectPending, t.inst.Package)
		st.Status = StatusDown
		m.mu.Unlock()

		slog.Warn("Triggering reconnect", "label", st.Label, "pkg", st.Package, "reason", failReason)
		m.emitAlert("warning", fmt.Sprintf("Reconnecting %s", st.Label), failReason)
		m.ReconnectInstance(t.inst.Package, failReason)
	}

	if !m.isStopped() {
		for _, t := range targets {
			m.logInstanceSummary(t.inst.Package)
		}
	}
}

// ReconnectInstance force-stops and relaunches pkg safely under per-instance & global launch locks.
func (m *Manager) ReconnectInstance(pkg, reason string) (bool, string) {
	if m.isStopped() {
		return false, "Watchdog stopped"
	}
	m.mu.RLock()
	instLock, ok := m.instLocks[pkg]
	st := m.states[pkg]
	m.mu.RUnlock()
	if !ok || st == nil {
		return false, "Unknown package: " + pkg
	}

	var targetCfg *config.InstanceConfig
	for i := range m.cfg.Instances {
		if m.cfg.Instances[i].Package == pkg {
			targetCfg = &m.cfg.Instances[i]
			break
		}
	}
	if targetCfg == nil {
		return false, "Instance config missing"
	}

	instLock.Lock()
	defer instLock.Unlock()

	m.mu.Lock()
	st.Status = StatusReconnecting
	m.mu.Unlock()
	m.emitStateChange()

	m.launchLock.Lock()
	if m.isStopped() {
		m.launchLock.Unlock()
		return false, "Watchdog stopped"
	}
	m.android.ForceStop(pkg)
	if !m.sleepOrStop(1 * time.Second) {
		m.launchLock.Unlock()
		m.mu.Lock()
		st.Status = StatusDown
		st.LastError = "Reconnect interrupted by shutdown"
		m.mu.Unlock()
		return false, "Reconnect interrupted by shutdown"
	}
	url := m.cfg.GetEffectiveURL(*targetCfg)
	okLaunch, detail := m.android.LaunchRoblox(pkg, url, 0)
	if okLaunch && m.cfg.Watchdog.PostLaunchWaitSec > 0 {
		_ = m.sleepOrStop(time.Duration(m.cfg.Watchdog.PostLaunchWaitSec) * time.Second)
	}
	m.launchLock.Unlock()

	now := time.Now().Unix()
	m.mu.Lock()
	if okLaunch {
		st.RestartCount++
		st.ConsecutiveFailures = 0
		st.LastLaunchTS = now
		st.CooldownUntilTS = 0
		st.Status = StatusStarting
		st.LastError = ""
		m.mu.Unlock()
		m.emitAlert("success", fmt.Sprintf("Launched %s", st.Label), detail)
		m.emitStateChange()
		return true, detail
	}

	// Exponential backoff cooldown on failed launch
	backoff := m.cfg.Watchdog.CooldownBaseSec
	if backoff <= 0 {
		backoff = 30
	}
	for i := 1; i < st.ConsecutiveFailures && i < 6; i++ {
		backoff *= 2
	}
	if m.cfg.Watchdog.MaxCooldownSec > 0 && backoff > m.cfg.Watchdog.MaxCooldownSec {
		backoff = m.cfg.Watchdog.MaxCooldownSec
	}
	st.CooldownUntilTS = now + int64(backoff)
	st.Status = StatusCooldown
	st.LastError = detail
	m.mu.Unlock()

	m.emitAlert("error", fmt.Sprintf("Launch Failed (%s)", st.Label), detail)
	m.emitStateChange()
	return false, detail
}

// ReconnectResult summarizes a single instance reconnect outcome.
type ReconnectResult struct {
	Package string
	OK      bool
	Detail  string
}

// ReconnectAll reconnects all configured instances sequentially.
func (m *Manager) ReconnectAll(reason string) []ReconnectResult {
	results := make([]ReconnectResult, 0, len(m.cfg.Instances))
	for _, inst := range m.cfg.Instances {
		if m.isStopped() {
			break
		}
		ok, detail := m.ReconnectInstance(inst.Package, reason)
		results = append(results, ReconnectResult{Package: inst.Package, OK: ok, Detail: detail})
	}
	return results
}

func (m *Manager) PauseAll() {
	m.mu.Lock()
	m.pausedAll = true
	for _, st := range m.states {
		st.Paused = true
		st.Status = StatusPaused
	}
	m.mu.Unlock()
	m.emitStateChange()
}

func (m *Manager) ResumeAll() {
	m.mu.Lock()
	m.pausedAll = false
	for _, st := range m.states {
		st.Paused = false
		st.ConsecutiveFailures = 0
		st.Status = StatusStarting
	}
	m.mu.Unlock()
	m.emitStateChange()
}

func (m *Manager) IsAllPaused() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.pausedAll
}

// GetStates returns a thread-safe snapshot of all InstanceStates in config order.
func (m *Manager) GetStates() []InstanceState {
	m.mu.RLock()
	defer m.mu.RUnlock()
	out := make([]InstanceState, 0, len(m.order))
	for _, pkg := range m.order {
		if st, ok := m.states[pkg]; ok {
			cp := *st
			if st.UserID != nil {
				u := *st.UserID
				cp.UserID = &u
			}
			if st.PlaceID != nil {
				p := *st.PlaceID
				cp.PlaceID = &p
			}
			out = append(out, cp)
		}
	}
	return out
}

func (m *Manager) isCookieRejected() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.cookieRejected
}

func (m *Manager) setCookieRejected(v bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.cookieRejected = v
}

// defaultNetProbe performs a lightweight TCP connectivity check to Roblox/Cloudflare.
func defaultNetProbe() bool {
	for _, addr := range []string{"presence.roblox.com:443", "1.1.1.1:443"} {
		conn, err := net.DialTimeout("tcp", addr, 3*time.Second)
		if err == nil {
			_ = conn.Close()
			return true
		}
	}
	return false
}

// GetState returns a copy of a single InstanceState.
func (m *Manager) GetState(pkg string) (InstanceState, bool) {
	m.mu.RLock()
	defer m.mu.RUnlock()
	st, ok := m.states[pkg]
	if !ok {
		return InstanceState{}, false
	}
	return *st, true
}
