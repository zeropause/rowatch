package config

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// InstanceConfig defines one Roblox Android app instance to monitor.
type InstanceConfig struct {
	Package         string `json:"package"`
	Label           string `json:"label"`
	UserID          *int64 `json:"user_id"`
	Cookie          string `json:"cookie,omitempty"`
	ExpectedPlaceID *int64 `json:"expected_place_id"`
	PrivateURL      string `json:"private_url,omitempty"`
}

// WatchdogConfig controls health checking, reconnect backoff, and cookie extraction.
type WatchdogConfig struct {
	CheckIntervalSec         int  `json:"check_interval_sec"`
	FailThreshold            int  `json:"fail_threshold"`
	PostLaunchWaitSec        int  `json:"post_launch_wait_sec"`
	LaunchGracePeriodSec     int  `json:"launch_grace_period_sec"`
	CooldownBaseSec          int  `json:"cooldown_base_sec"`
	MaxCooldownSec           int  `json:"max_cooldown_sec"`
	MaxUptimeSec             int  `json:"max_uptime_sec"`
	UsePresenceAPI           bool `json:"use_presence_api"`
	ExtractCookiesFromRoot   bool `json:"extract_cookies_from_root"`
	HourlySnapshotEnabled    bool `json:"hourly_snapshot_enabled"`
	HourlySnapshotIntervalSec int `json:"hourly_snapshot_interval_sec"`
}

// TelegramConfig controls the live Telegram screenshot + control panel bot.
type TelegramConfig struct {
	BotToken               string  `json:"bot_token,omitempty"`
	ChatID                 int64   `json:"chat_id"`
	AuthorizedUserIDs      []int64 `json:"authorized_user_ids"`
	PanelUpdateIntervalSec int     `json:"panel_update_interval_sec"`
}

// AppConfig is the top-level RoWatch configuration.
type AppConfig struct {
	DeviceName    string           `json:"device_name"`
	PrivateURL    string           `json:"private_url"`
	Instances     []InstanceConfig `json:"instances"`
	Watchdog      WatchdogConfig   `json:"watchdog"`
	Telegram      TelegramConfig   `json:"telegram"`
	LogDir        string           `json:"log_dir"`
	StateFile     string           `json:"state_file"`
	ScreenshotDir string           `json:"screenshot_dir"`
}

// DefaultAppConfig returns sensible defaults matching config.example.json.
func DefaultAppConfig() AppConfig {
	return AppConfig{
		DeviceName: "R1-VSP",
		Watchdog: WatchdogConfig{
			CheckIntervalSec:          30,
			FailThreshold:             3,
			PostLaunchWaitSec:         18,
			LaunchGracePeriodSec:      60,
			CooldownBaseSec:           30,
			MaxCooldownSec:            300,
			MaxUptimeSec:              0,
			UsePresenceAPI:            true,
			ExtractCookiesFromRoot:    true,
			HourlySnapshotEnabled:     false,
			HourlySnapshotIntervalSec: 3600,
		},
		Telegram: TelegramConfig{
			PanelUpdateIntervalSec: 60,
		},
		LogDir:        "logs",
		StateFile:     "rowatch_state.json",
		ScreenshotDir: "/sdcard/.rowatch_shots",
	}
}

// GetEffectiveURL returns the instance-specific join URL or falls back to global.
func (c AppConfig) GetEffectiveURL(inst InstanceConfig) string {
	if u := strings.TrimSpace(inst.PrivateURL); u != "" {
		return u
	}
	return strings.TrimSpace(c.PrivateURL)
}

// LoadDotEnv loads KEY=VALUE pairs from envPath into process env without overwriting existing vars.
func LoadDotEnv(envPath string) error {
	f, err := os.Open(envPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	defer f.Close()

	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		line = strings.TrimPrefix(line, "export ")
		idx := strings.IndexByte(line, '=')
		if idx <= 0 {
			continue
		}
		key := strings.TrimSpace(line[:idx])
		val := strings.TrimSpace(line[idx+1:])
		if len(val) >= 2 && ((val[0] == '"' && val[len(val)-1] == '"') || (val[0] == '\'' && val[len(val)-1] == '\'')) {
			val = val[1 : len(val)-1]
		}
		if key != "" {
			if cur, exists := os.LookupEnv(key); !exists || strings.TrimSpace(cur) == "" {
				_ = os.Setenv(key, val)
			}
		}
	}
	return scanner.Err()
}

type rawAppConfig struct {
	DeviceName    string            `json:"device_name"`
	PrivateURL    string            `json:"private_url"`
	Instances     []json.RawMessage `json:"instances"`
	Watchdog      *WatchdogConfig   `json:"watchdog"`
	Telegram      *TelegramConfig   `json:"telegram"`
	LogDir        string            `json:"log_dir"`
	StateFile     string            `json:"state_file"`
	ScreenshotDir string            `json:"screenshot_dir"`
}

// LoadConfig loads .env and config.json, applying non-empty environment variable overrides.
func LoadConfig(configPath, envPath string) (AppConfig, error) {
	if envPath != "" {
		_ = LoadDotEnv(envPath)
	}

	data, err := os.ReadFile(configPath)
	if err != nil {
		return AppConfig{}, err
	}

	cfg := DefaultAppConfig()
	raw := rawAppConfig{
		Watchdog: &cfg.Watchdog,
		Telegram: &cfg.Telegram,
	}
	if err := json.Unmarshal(data, &raw); err != nil {
		return AppConfig{}, fmt.Errorf("invalid config JSON: %w", err)
	}

	if s := strings.TrimSpace(raw.DeviceName); s != "" {
		cfg.DeviceName = s
	}
	cfg.PrivateURL = strings.TrimSpace(raw.PrivateURL)
	if s := strings.TrimSpace(raw.LogDir); s != "" {
		cfg.LogDir = s
	}
	if s := strings.TrimSpace(raw.StateFile); s != "" {
		cfg.StateFile = s
	}
	if s := strings.TrimSpace(raw.ScreenshotDir); s != "" {
		cfg.ScreenshotDir = s
	}

	// Parse instances (supports both object and legacy "pkg:label" strings)
	for i, item := range raw.Instances {
		var legacy string
		if err := json.Unmarshal(item, &legacy); err == nil {
			legacy = strings.TrimSpace(legacy)
			if legacy == "" {
				return AppConfig{}, fmt.Errorf("instances[%d] must not be empty", i)
			}
			pkg := legacy
			label := legacy
			if parts := strings.SplitN(legacy, ":", 2); len(parts) == 2 {
				pkg = strings.TrimSpace(parts[0])
				label = strings.TrimSpace(parts[1])
				if label == "" {
					label = pkg
				}
			}
			cfg.Instances = append(cfg.Instances, InstanceConfig{Package: pkg, Label: label})
			continue
		}

		var obj InstanceConfig
		if err := json.Unmarshal(item, &obj); err != nil {
			return AppConfig{}, fmt.Errorf("instances[%d] invalid: %w", i, err)
		}
		obj.Package = strings.TrimSpace(obj.Package)
		obj.Label = strings.TrimSpace(obj.Label)
		if obj.Package == "" {
			return AppConfig{}, fmt.Errorf("instances[%d].package must not be empty", i)
		}
		if obj.Label == "" {
			obj.Label = obj.Package
		}
		cfg.Instances = append(cfg.Instances, obj)
	}

	// Environment variable overrides
	if v := strings.TrimSpace(os.Getenv("TELEGRAM_BOT_TOKEN")); v != "" {
		cfg.Telegram.BotToken = v
	}
	if v := strings.TrimSpace(os.Getenv("TELEGRAM_CHAT_ID")); v != "" {
		id, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			return AppConfig{}, fmt.Errorf("TELEGRAM_CHAT_ID must be an integer: %w", err)
		}
		cfg.Telegram.ChatID = id
	}
	if v := strings.TrimSpace(os.Getenv("DEVICE_NAME")); v != "" {
		cfg.DeviceName = v
	}
	if v := strings.TrimSpace(os.Getenv("PRIVATE_URL")); v != "" {
		cfg.PrivateURL = v
	}

	if strings.TrimSpace(cfg.DeviceName) == "" {
		return AppConfig{}, errors.New("'device_name' must not be empty")
	}
	if cfg.Watchdog.CheckIntervalSec < 5 {
		cfg.Watchdog.CheckIntervalSec = 5
	}
	if cfg.Watchdog.FailThreshold < 1 {
		cfg.Watchdog.FailThreshold = 1
	}
	if cfg.Telegram.PanelUpdateIntervalSec < 10 {
		cfg.Telegram.PanelUpdateIntervalSec = 10
	}

	return cfg, nil
}

// ResolveProjectPath resolves rawPath in CWD first, falling back to executable's directory or parent.
func ResolveProjectPath(rawPath, defaultName string) string {
	if filepath.IsAbs(rawPath) || rawPath != defaultName {
		return rawPath
	}
	if _, err := os.Stat(rawPath); err == nil {
		return rawPath
	}
	if exe, err := os.Executable(); err == nil {
		exeDir := filepath.Dir(exe)
		for _, cand := range []string{
			filepath.Join(exeDir, rawPath),
			filepath.Join(filepath.Dir(exeDir), rawPath),
		} {
			if _, err := os.Stat(cand); err == nil {
				return cand
			}
		}
	}
	return rawPath
}
