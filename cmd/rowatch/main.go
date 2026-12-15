package main

import (
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/config"
	"github.com/zeropause/rowatch/internal/onboarding"
	"github.com/zeropause/rowatch/internal/presence"
	"github.com/zeropause/rowatch/internal/state"
	"github.com/zeropause/rowatch/internal/telegram"
	"github.com/zeropause/rowatch/internal/watchdog"
)

func setupLogger(logDir, level string) (*os.File, error) {
	if err := os.MkdirAll(logDir, 0o755); err != nil {
		return nil, err
	}
	logPath := filepath.Join(logDir, "rowatch.log")
	// Rotate if > 5MB
	if info, err := os.Stat(logPath); err == nil && info.Size() >= 5*1024*1024 {
		_ = os.Rename(logPath, logPath+".1")
	}
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return nil, err
	}
	lvl := slog.LevelInfo
	switch strings.ToUpper(strings.TrimSpace(level)) {
	case "DEBUG":
		lvl = slog.LevelDebug
	case "WARN", "WARNING":
		lvl = slog.LevelWarn
	case "ERROR":
		lvl = slog.LevelError
	}
	h := slog.NewTextHandler(io.MultiWriter(os.Stdout, f), &slog.HandlerOptions{Level: lvl})
	slog.SetDefault(slog.New(h))
	return f, nil
}

func acquirePIDLock(pidPath string) (func(), bool) {
	if raw, err := os.ReadFile(pidPath); err == nil {
		if oldPID, convErr := strconv.Atoi(strings.TrimSpace(string(raw))); convErr == nil && oldPID > 0 && oldPID != os.Getpid() {
			if proc, pErr := os.FindProcess(oldPID); pErr == nil {
				if sigErr := proc.Signal(syscall.Signal(0)); sigErr == nil {
					slog.Error("Another RoWatch instance is already running", "pid", oldPID, "lockfile", pidPath)
					return nil, false
				}
			}
		}
		_ = os.Remove(pidPath)
	}
	_ = os.MkdirAll(filepath.Dir(pidPath), 0o755)
	_ = os.WriteFile(pidPath, []byte(strconv.Itoa(os.Getpid())+"\n"), 0o644)
	return func() {
		if raw, err := os.ReadFile(pidPath); err == nil && strings.TrimSpace(string(raw)) == strconv.Itoa(os.Getpid()) {
			_ = os.Remove(pidPath)
		}
	}, true
}

func isInteractiveTTY() bool {
	info, err := os.Stdin.Stat()
	if err != nil {
		return false
	}
	return (info.Mode() & os.ModeCharDevice) != 0
}

func main() {
	cfgFlag := flag.String("config", "config.json", "Path to JSON configuration file")
	envFlag := flag.String("env", ".env", "Path to .env file")
	pidFlag := flag.String("pid-file", "rowatch.pid", "Path to PID lockfile")
	logLevelFlag := flag.String("log-level", "INFO", "Log level (DEBUG, INFO, WARN, ERROR)")
	setupFlag := flag.Bool("setup", false, "Run interactive onboarding wizard")
	flag.Parse()

	cfgPath := config.ResolveProjectPath(*cfgFlag, "config.json")
	envPath := config.ResolveProjectPath(*envFlag, ".env")

	_, statErr := os.Stat(cfgPath)
	cfgMissing := os.IsNotExist(statErr)
	if *setupFlag || cfgMissing {
		if *setupFlag || isInteractiveTTY() {
			if cfgMissing && !*setupFlag {
				fmt.Printf("Configuration file '%s' not found. Starting onboarding wizard...\n", cfgPath)
			}
			if err := onboarding.Run(cfgPath, envPath, os.Stdin, os.Stdout); err != nil {
				fmt.Fprintf(os.Stderr, "Onboarding failed: %v\n", err)
				os.Exit(1)
			}
			if *setupFlag {
				return
			}
		} else {
			fmt.Fprintf(os.Stderr, "ERROR: Configuration file '%s' not found. Run 'rowatch --setup' interactively.\n", cfgPath)
			os.Exit(1)
		}
	}

	cfg, err := config.LoadConfig(cfgPath, envPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Failed to load config: %v\n", err)
		os.Exit(1)
	}

	absCfg, err := filepath.Abs(cfgPath)
	baseDir := filepath.Dir(cfgPath)
	if err == nil {
		baseDir = filepath.Dir(absCfg)
	}
	if !filepath.IsAbs(cfg.LogDir) {
		cfg.LogDir = filepath.Join(baseDir, cfg.LogDir)
	}
	if !filepath.IsAbs(cfg.StateFile) {
		cfg.StateFile = filepath.Join(baseDir, cfg.StateFile)
	}
	pidPath := *pidFlag
	if !filepath.IsAbs(pidPath) {
		pidPath = filepath.Join(baseDir, pidPath)
	}

	logFile, err := setupLogger(cfg.LogDir, *logLevelFlag)
	if err == nil {
		defer logFile.Close()
	}

	releasePID, ok := acquirePIDLock(pidPath)
	if !ok {
		os.Exit(1)
	}
	defer releasePID()

	slog.Info("Starting RoWatch (native Go)", "device", cfg.DeviceName, "instances", len(cfg.Instances))

	ctrl := android.NewController()
	cookieExt := presence.NewCookieExtractor(ctrl)
	presClient := presence.NewClient()
	store := state.NewStore(cfg.StateFile)
	notifier := telegram.NewNotifier(cfg)

	var bot *telegram.Bot
	onAlert := func(level, title, msg string) {
		if bot != nil {
			bot.RecordEvent(level, fmt.Sprintf("%s: %s", title, msg))
		}
	}
	onStateChange := func() {
		if bot != nil {
			bot.RequestPanelRefresh()
		}
	}

	wd := watchdog.NewManager(cfg, ctrl, presClient, cookieExt, onAlert, onStateChange)
	if store.IsPaused() {
		slog.Info("Restoring persisted paused watchdog state")
		wd.PauseAll()
	}

	if cfg.Telegram.BotToken != "" {
		bot = telegram.NewBot(cfg, ctrl, wd, store, notifier)
	} else {
		slog.Warn("TELEGRAM_BOT_TOKEN is empty; running in headless watchdog-only mode")
	}

	wd.Start()
	if bot != nil {
		bot.Start()
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	sig := <-sigCh
	slog.Info("Shutdown signal received", "signal", sig.String())

	if bot != nil {
		bot.Stop()
	}
	wd.Stop()
	slog.Info("RoWatch shutdown complete")
}
