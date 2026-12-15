package config_test

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/zeropause/rowatch/internal/config"
)

func TestLoadConfigJSONAndEnvOverrides(t *testing.T) {
	t.Setenv("TELEGRAM_BOT_TOKEN", "")
	t.Setenv("TELEGRAM_CHAT_ID", "")
	t.Setenv("DEVICE_NAME", "")
	t.Setenv("PRIVATE_URL", "")

	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.json")
	envPath := filepath.Join(dir, ".env")

	cfgJSON := `{
  "device_name": "R1-ORIG",
  "private_url": "roblox://placeId=111",
  "instances": ["com.roblox.client:Main", "com.mangcut.rulod"],
  "telegram": {"chat_id": 100, "authorized_user_ids": [42], "panel_update_interval_sec": 45}
}`
	if err := os.WriteFile(cfgPath, []byte(cfgJSON), 0o644); err != nil {
		t.Fatal(err)
	}
	envData := "TELEGRAM_BOT_TOKEN=123456:OVERRIDE\nTELEGRAM_CHAT_ID=-100999\nDEVICE_NAME=R9-ENV\n"
	if err := os.WriteFile(envPath, []byte(envData), 0o600); err != nil {
		t.Fatal(err)
	}

	cfg, err := config.LoadConfig(cfgPath, envPath)
	if err != nil {
		t.Fatalf("LoadConfig failed: %v", err)
	}
	if cfg.DeviceName != "R9-ENV" {
		t.Fatalf("expected DeviceName R9-ENV, got %q", cfg.DeviceName)
	}
	if cfg.Telegram.BotToken != "123456:OVERRIDE" {
		t.Fatalf("expected BotToken override, got %q", cfg.Telegram.BotToken)
	}
	if cfg.Telegram.ChatID != -100999 {
		t.Fatalf("expected ChatID -100999, got %d", cfg.Telegram.ChatID)
	}
	if len(cfg.Instances) != 2 || cfg.Instances[0].Label != "Main" || cfg.Instances[1].Label != "com.mangcut.rulod" {
		t.Fatalf("unexpected instances: %+v", cfg.Instances)
	}
}
