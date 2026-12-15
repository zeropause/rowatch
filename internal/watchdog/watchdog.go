package watchdog

import (
	"fmt"
	"log/slog"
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

	mu             sync.RWMutex
	states         map[string]*InstanceState
	order          []string
	cookies        map[string]string
	lastCookieTry  map[string]int64
	instLocks      map[string]*sync.Mutex
	launchLock     sync.Mutex
	pausedAll      bool

	stopCh chan struct{}
	wg     sync.WaitGroup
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
		states:         make(map[string]*InstanceState, len(cfg.Instances)),
		cookies:        make(map[string]string, len(cfg.Instances)),
		lastCookieTry:  make(map[string]int64, len(cfg.Instances)),
		instLocks:      make(map[string]*sync.Mutex, len(cfg.Instances)),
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
	m.stopCh = make(chan struct{})
	m.wg.Add(1)
	m.mu.Unlock()

	go m.loop()
}

func (m *Manager) Stop() {
	m.mu.Lock()
	ch := m.stopCh
	m.stopCh = nil
	m.mu.Unlock()
	if ch != nil {
		close(ch)
	}
	m.wg.Wait()
}

func (m *Manager) loop() {
	defer m.wg.Done()
	m.CheckOnce()

	interval := time.Duration(m.cfg.Watchdog.CheckIntervalSec) * time.Second
	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	for {
		select {
		case <-m.stopCh:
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
		}
	}
}

// CheckOnce runs one full 2-layer health check cycle across all non-paused instances.
func (m *Manager) CheckOnce() {
	if m.IsAllPaused() {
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

	// Layer 2: Batched Roblox Presence API query (+ one-shot cookie refresh on 401/403)
	presences := make(map[int64]presence.Result)
	if m.cfg.Watchdog.UsePresenceAPI && len(userIDs) > 0 && m.presenceClient != nil {
		presences = m.presenceClient.GetPresences(userIDs, firstCookie)
		if m.presenceClient.CookieRefreshNeeded() && m.cfg.Watchdog.ExtractCookiesFromRoot {
			for _, t := range targets {
				m.resolveIdentity(t.inst, true)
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
			}
		}
	}

	// Evaluate health and trigger reconnects if needed
	for _, t := range targets {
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

		failReason := ""
		if !st.ProcessAlive {
			failReason = "Android process not running"
		} else if m.cfg.Watchdog.UsePresenceAPI && st.UserID != nil {
			if pr, ok := presences[*st.UserID]; ok {
				st.PresenceType = pr.PresenceType
				st.LastLocation = pr.LastLocation
				st.PlaceID = pr.PlaceID
				if pr.PresenceType != presence.PresenceUnknown && pr.PresenceType != presence.PresenceInGame {
					failReason = fmt.Sprintf("Presence is %s (not IN_GAME)", pr.PresenceType.String())
				} else if t.inst.ExpectedPlaceID != nil && pr.PlaceID != nil && *pr.PlaceID != *t.inst.ExpectedPlaceID {
					failReason = fmt.Sprintf("Wrong Place ID (%d != %d)", *pr.PlaceID, *t.inst.ExpectedPlaceID)
				}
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
			st.LastError = ""
			m.mu.Unlock()
			if wasDown {
				m.emitStateChange()
			}
			continue
		}

		st.ConsecutiveFailures++
		st.LastError = failReason
		// If the Android process itself is completely dead, reconnect immediately instead of waiting
		// multiple check_interval_sec cycles (fail_threshold still guards Presence API hiccups).
		if st.ProcessAlive && st.ConsecutiveFailures < m.cfg.Watchdog.FailThreshold {
			st.Status = StatusDegraded
			m.mu.Unlock()
			m.emitStateChange()
			continue
		}

		st.Status = StatusDown
		m.mu.Unlock()

		slog.Warn("Triggering reconnect", "label", st.Label, "pkg", st.Package, "reason", failReason)
		m.emitAlert("warning", fmt.Sprintf("Reconnecting %s", st.Label), failReason)
		m.ReconnectInstance(t.inst.Package, failReason)
	}
}

// ReconnectInstance force-stops and relaunches pkg safely under per-instance & global launch locks.
func (m *Manager) ReconnectInstance(pkg, reason string) (bool, string) {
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
	m.android.ForceStop(pkg)
	time.Sleep(1 * time.Second)
	url := m.cfg.GetEffectiveURL(*targetCfg)
	okLaunch, detail := m.android.LaunchRoblox(pkg, url, m.cfg.Watchdog.PostLaunchWaitSec)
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
