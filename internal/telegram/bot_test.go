package telegram_test

import (
	"context"
	"path/filepath"
	"sync"
	"testing"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/config"
	"github.com/zeropause/rowatch/internal/state"
	"github.com/zeropause/rowatch/internal/telegram"
	"github.com/zeropause/rowatch/internal/watchdog"
)

type fakeSender struct {
	mu             sync.Mutex
	sendPhotoCalls int
	editPhotoCalls int
	editCapCalls   int
	sendMsgCalls   int
	editMsgCalls   int
	editPhotoRes   telegram.EditResult
	editCapRes     telegram.EditResult
	nextPhotoID    int64
}

func (f *fakeSender) Enabled() bool               { return true }
func (f *fakeSender) ChatID() int64               { return 999 }
func (f *fakeSender) GetMe() (string, int64, bool) { return "rowatch_bot", 1, true }
func (f *fakeSender) APICall(_ string, _ map[string]any) (telegram.TGAPIResponse, telegram.EditResult) {
	return telegram.TGAPIResponse{OK: true}, telegram.EditResult{OK: true}
}
func (f *fakeSender) SendMessage(_ string, _ int64, _ map[string]any) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sendMsgCalls++
	return 6001, true
}
func (f *fakeSender) DeleteMessage(_ int64, _ int64) {}
func (f *fakeSender) EditMessage(_ int64, _ string, _ int64, _ map[string]any) telegram.EditResult {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.editMsgCalls++
	return telegram.EditResult{OK: true}
}
func (f *fakeSender) EditCaption(_ int64, _ string, _ int64, _ map[string]any) telegram.EditResult {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.editCapCalls++
	return f.editCapRes
}
func (f *fakeSender) SendPhotoPanel(_, _ string, _ int64, _ map[string]any) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sendPhotoCalls++
	if f.nextPhotoID == 0 {
		f.nextPhotoID = 5001
	} else {
		f.nextPhotoID++
	}
	return f.nextPhotoID, true
}
func (f *fakeSender) EditPhotoPanel(_ int64, _, _ string, _ int64, _ map[string]any) telegram.EditResult {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.editPhotoCalls++
	return f.editPhotoRes
}
func (f *fakeSender) AnswerCallback(_, _ string, _ bool) {}

type shotRunner struct {
	bytes []byte
}

func (s *shotRunner) RunRoot(_ context.Context, cmd string) (int, string, string) {
	if len(cmd) >= 7 && cmd[:7] == "dumpsys" {
		return 0, "mWakefulness=Awake", ""
	}
	return 1, "", "fail"
}
func (s *shotRunner) RunRootBytes(_ context.Context, _ string) (int, []byte, string) {
	if len(s.bytes) > 0 {
		return 0, s.bytes, ""
	}
	return 1, nil, "no shot"
}

func TestSinglePersistentPanelNeverDuplicatesOnTransientFailure(t *testing.T) {
	dir := t.TempDir()
	cfg := config.DefaultAppConfig()
	cfg.DeviceName = "R1-TG"
	cfg.Telegram.BotToken = "123:FAKE"
	cfg.Telegram.ChatID = 999
	cfg.Instances = []config.InstanceConfig{{Package: "com.roblox.client", Label: "R1-TG"}}

	store := state.NewStore(filepath.Join(dir, "state.json"))
	validPNG := append([]byte{0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a}, make([]byte, 120)...)
	ctrl := &android.Controller{Runner: &shotRunner{bytes: validPNG}}
	wd := watchdog.NewManager(cfg, ctrl, nil, nil, nil, nil)
	sender := &fakeSender{
		editPhotoRes: telegram.EditResult{OK: false, Error: "timeout"},
		editCapRes:   telegram.EditResult{OK: true},
	}

	bot := telegram.NewBot(cfg, ctrl, wd, store, sender)

	// 1. First call creates ONE photo panel (5001)
	id1 := bot.EnsurePanelMessage(false, true)
	if id1 != 5001 || sender.sendPhotoCalls != 1 {
		t.Fatalf("expected initial panel 5001, got id=%d sendPhotoCalls=%d", id1, sender.sendPhotoCalls)
	}

	// 2. Transient editMessageMedia failure falls back to editCaption on SAME 5001 (never duplicates!)
	id2 := bot.EnsurePanelMessage(false, true)
	if id2 != 5001 || sender.sendPhotoCalls != 1 || sender.editCapCalls != 1 {
		t.Fatalf("expected fallback on 5001 without duplicate, got id=%d sendPhoto=%d editCap=%d", id2, sender.sendPhotoCalls, sender.editCapCalls)
	}

	// 3. Permanent message-gone error recreates panel (5002)
	sender.editPhotoRes = telegram.EditResult{OK: false, PermanentGone: true, Error: "message to edit not found"}
	id3 := bot.EnsurePanelMessage(false, true)
	if id3 != 5002 || sender.sendPhotoCalls != 2 {
		t.Fatalf("expected recreate to 5002 on permanent gone, got id=%d sendPhoto=%d", id3, sender.sendPhotoCalls)
	}
}
