package telegram

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"html"
	"io"
	"log/slog"
	"mime/multipart"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/zeropause/rowatch/internal/android"
	"github.com/zeropause/rowatch/internal/config"
	"github.com/zeropause/rowatch/internal/presence"
	"github.com/zeropause/rowatch/internal/state"
	"github.com/zeropause/rowatch/internal/watchdog"
)

const (
	maxCaptionLen  = 1020
	maxEventCount  = 3
	apiBasePattern = "https://api.telegram.org/bot%s/%s"
)

// EditResult reports the outcome of a Telegram edit/API call.
type EditResult struct {
	OK            bool
	PermanentGone bool
	RetryAfterSec float64
	Error         string
}

// IsPermanentMessageGoneError returns true only when Telegram confirms the message/chat no longer exists.
func IsPermanentMessageGoneError(desc string) bool {
	if desc == "" {
		return false
	}
	lower := strings.ToLower(desc)
	return strings.Contains(lower, "message to edit not found") ||
		strings.Contains(lower, "message_id_invalid") ||
		strings.Contains(lower, "chat not found") ||
		strings.Contains(lower, "message can't be edited")
}

func statusEmoji(st watchdog.InstanceStatus) string {
	switch st {
	case watchdog.StatusHealthy:
		return "🟢"
	case watchdog.StatusStarting:
		return "🔵"
	case watchdog.StatusDegraded:
		return "🟡"
	case watchdog.StatusReconnecting:
		return "🔄"
	case watchdog.StatusCooldown:
		return "⏳"
	case watchdog.StatusDown:
		return "🔴"
	case watchdog.StatusPaused:
		return "⏸️"
	default:
		return "⚪"
	}
}

func presenceLabel(pt presence.PresenceType) string {
	switch pt {
	case presence.PresenceInGame:
		return "InGame"
	case presence.PresenceOnline:
		return "Lobby/Online"
	case presence.PresenceOffline:
		return "Offline"
	case presence.PresenceInStudio:
		return "InStudio"
	default:
		return "Unknown"
	}
}

func alertEmoji(level string) string {
	switch strings.ToLower(level) {
	case "success":
		return "✅"
	case "warning":
		return "⚠️"
	case "error":
		return "🚨"
	default:
		return "ℹ️"
	}
}

func esc(s string) string {
	return html.EscapeString(s)
}

func truncateRunes(s string, max int) string {
	r := []rune(s)
	if len(r) <= max {
		return s
	}
	if max <= 3 {
		return string(r[:max])
	}
	return string(r[:max-3]) + "..."
}

// FormatPanelHTML renders the live Telegram photo caption in HTML, strictly <= 1024 chars.
func FormatPanelHTML(
	deviceName string,
	metrics *android.SystemMetrics,
	states []watchdog.InstanceState,
	isPaused bool,
	events []string,
) string {
	badge := "🟢 ACTIVE"
	if isPaused {
		badge = "⏸️ PAUSED"
	}

	var lines []string
	lines = append(lines, fmt.Sprintf("<b>🎮 RoWatch — %s</b>  |  %s", esc(deviceName), badge))

	if metrics != nil {
		telem := fmt.Sprintf(
			"CPU <code>%.1f%%</code> | RAM <code>%.2f/%.2f GB</code> | Up <code>%.1fh</code>",
			metrics.CPUPercent, metrics.MemUsedGB, metrics.MemTotalGB, metrics.UptimeHours,
		)
		if metrics.BatteryTempC != nil {
			telem += fmt.Sprintf(" | <code>%.1f°C</code>", *metrics.BatteryTempC)
		}
		lines = append(lines, telem)
	}

	lines = append(lines, "")
	if len(states) == 0 {
		lines = append(lines, "<i>No Roblox instances configured.</i>")
	} else {
		for _, st := range states {
			emoji := statusEmoji(st.Status)
			pidIcon := "❌"
			if st.ProcessAlive {
				pidIcon = "✅"
			}
			pres := presenceLabel(st.PresenceType)
			userStr := ""
			if st.Username != "" {
				userStr = fmt.Sprintf(" (@%s)", esc(st.Username))
			}
			locStr := ""
			if st.LastLocation != "" {
				locStr = " • " + esc(truncateRunes(st.LastLocation, 36))
			}
			lines = append(lines, fmt.Sprintf(
				"%s <b>%s</b>%s\nPID %s | <code>%s</code>%s | Restarts: <code>%d</code>",
				emoji, esc(st.Label), userStr, pidIcon, pres, locStr, st.RestartCount,
			))
			if st.LastError != "" {
				lines = append(lines, fmt.Sprintf("⚠️ <i>%s</i>", esc(truncateRunes(st.LastError, 90))))
			}
		}
	}

	footer := fmt.Sprintf("\n🕒 <i>Updated: %s</i>", time.Now().Format("2006-01-02 15:04:05"))

	if len(events) > 0 {
		start := len(events) - maxEventCount
		if start < 0 {
			start = 0
		}
		recent := events[start:]
		evLines := []string{"\n<b>Events:</b>"}
		for _, ev := range recent {
			evLines = append(evLines, "• "+esc(truncateRunes(ev, 96)))
		}
		candidate := strings.Join(append(append([]string{}, lines...), append(evLines, footer)...), "\n")
		if len([]rune(candidate)) <= maxCaptionLen {
			return candidate
		}
		// Trim to latest 1 event if tight
		evLines = []string{"\n<b>Events:</b>", "• " + esc(truncateRunes(recent[len(recent)-1], 96))}
		candidate = strings.Join(append(append([]string{}, lines...), append(evLines, footer)...), "\n")
		if len([]rune(candidate)) <= maxCaptionLen {
			return candidate
		}
	}

	out := strings.Join(append(lines, footer), "\n")
	return truncateRunes(out, maxCaptionLen)
}

// BuildControlKeyboard builds the Telegram InlineKeyboardMarkup JSON object.
func BuildControlKeyboard(states []watchdog.InstanceState, isPaused, confirmReboot bool) map[string]any {
	if confirmReboot {
		return map[string]any{
			"inline_keyboard": [][]map[string]string{
				{
					{"text": "✅ Confirm Reboot", "callback_data": "rw:reboot_confirm"},
					{"text": "❌ Cancel", "callback_data": "rw:reboot_cancel"},
				},
			},
		}
	}

	pauseLabel := "⏸️ Pause"
	if isPaused {
		pauseLabel = "▶️ Resume"
	}

	rows := [][]map[string]string{
		{
			{"text": "🔄 Reconnect", "callback_data": "rw:reconnect_all"},
			{"text": "📸 Refresh Shot", "callback_data": "rw:snapshot"},
		},
		{
			{"text": pauseLabel, "callback_data": "rw:toggle_pause"},
			{"text": "🔁 Reboot", "callback_data": "rw:reboot_ask"},
		},
	}

	if len(states) > 1 {
		var row []map[string]string
		for idx, st := range states {
			row = append(row, map[string]string{
				"text":          "🔄 " + st.Label,
				"callback_data": fmt.Sprintf("rw:reconnect:%d", idx),
			})
			if len(row) == 2 {
				rows = append(rows, row)
				row = nil
			}
		}
		if len(row) > 0 {
			rows = append(rows, row)
		}
	}

	return map[string]any{"inline_keyboard": rows}
}

// Notifier wraps Telegram Bot HTTP API calls using net/http.
type Notifier struct {
	cfg        config.AppConfig
	httpClient *http.Client
	apiBase    string
}

func NewNotifier(cfg config.AppConfig) *Notifier {
	transport := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:        10,
		IdleConnTimeout:     60 * time.Second,
		TLSHandshakeTimeout: 10 * time.Second,
	}
	return &Notifier{
		cfg: cfg,
		httpClient: &http.Client{
			Timeout:   45 * time.Second,
			Transport: transport,
		},
		apiBase: apiBasePattern,
	}
}

func (n *Notifier) SetAPIBaseForTest(pattern string) {
	n.apiBase = pattern
}

func (n *Notifier) Token() string {
	return strings.TrimSpace(n.cfg.Telegram.BotToken)
}

func (n *Notifier) ChatID() int64 {
	return n.cfg.Telegram.ChatID
}

func (n *Notifier) Enabled() bool {
	return n.Token() != "" && n.ChatID() != 0
}

// TGAPIResponse represents a decoded Telegram Bot API response.
type TGAPIResponse struct {
	OK          bool            `json:"ok"`
	Description string          `json:"description"`
	Result      json.RawMessage `json:"result"`
	Parameters  struct {
		RetryAfter      float64 `json:"retry_after"`
		MigrateToChatID int64   `json:"migrate_to_chat_id"`
	} `json:"parameters"`
}

func (n *Notifier) APICall(method string, payload map[string]any) (TGAPIResponse, EditResult) {
	return n.APICallContext(context.Background(), method, payload)
}

func (n *Notifier) APICallContext(ctx context.Context, method string, payload map[string]any) (TGAPIResponse, EditResult) {
	var out TGAPIResponse
	if n.Token() == "" {
		return out, EditResult{Error: "missing bot token"}
	}

	bodyBytes, _ := json.Marshal(payload)
	url := fmt.Sprintf(n.apiBase, n.Token(), method)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(bodyBytes))
	if err != nil {
		return out, EditResult{Error: err.Error()}
	}
	req.Header.Set("Content-Type", "application/json")

	resp, err := n.httpClient.Do(req)
	if err != nil {
		return out, EditResult{Error: err.Error()}
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))

	if err := json.Unmarshal(raw, &out); err != nil {
		return out, EditResult{Error: fmt.Sprintf("HTTP %d invalid JSON", resp.StatusCode)}
	}
	if out.OK {
		return out, EditResult{OK: true}
	}
	if strings.Contains(strings.ToLower(out.Description), "message is not modified") {
		out.OK = true
		return out, EditResult{OK: true}
	}
	if resp.StatusCode == http.StatusTooManyRequests || out.Parameters.RetryAfter > 0 {
		ra := out.Parameters.RetryAfter
		if ra <= 0 {
			ra = 5
		}
		return out, EditResult{
			RetryAfterSec: ra,
			Error:         fmt.Sprintf("HTTP 429 retry_after=%.0fs", ra),
		}
	}
	if out.Parameters.MigrateToChatID != 0 && out.Parameters.MigrateToChatID != n.cfg.Telegram.ChatID {
		slog.Warn("Telegram group upgraded to supergroup; auto-switching chat_id",
			"old_chat_id", n.cfg.Telegram.ChatID,
			"new_chat_id", out.Parameters.MigrateToChatID,
		)
		n.cfg.Telegram.ChatID = out.Parameters.MigrateToChatID
		if payload != nil {
			payload["chat_id"] = out.Parameters.MigrateToChatID
		}
		return n.APICallContext(ctx, method, payload)
	}
	if method != "getUpdates" {
		slog.Warn("Telegram API error", "method", method, "desc", out.Description)
	}
	return out, EditResult{
		PermanentGone: IsPermanentMessageGoneError(out.Description),
		Error:         out.Description,
	}
}

func (n *Notifier) DeleteMessage(msgID int64, chatID int64) {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	if chatID == 0 || msgID == 0 || n.Token() == "" {
		return
	}
	_, _ = n.APICall("deleteMessage", map[string]any{
		"chat_id":    chatID,
		"message_id": msgID,
	})
}

func (n *Notifier) GetMe() (string, int64, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	res, er := n.APICallContext(ctx, "getMe", map[string]any{})
	if !er.OK {
		return "", 0, false
	}
	var me struct {
		ID       int64  `json:"id"`
		Username string `json:"username"`
	}
	if err := json.Unmarshal(res.Result, &me); err != nil {
		return "", 0, false
	}
	return me.Username, me.ID, true
}

func (n *Notifier) SendMessage(text string, chatID int64, kb map[string]any) (int64, bool) {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	if chatID == 0 || n.Token() == "" {
		return 0, false
	}
	payload := map[string]any{
		"chat_id":                  chatID,
		"text":                     text,
		"parse_mode":               "HTML",
		"disable_web_page_preview": true,
	}
	if kb != nil {
		payload["reply_markup"] = kb
	}
	res, er := n.APICall("sendMessage", payload)
	if !er.OK {
		return 0, false
	}
	var msg struct {
		MessageID int64 `json:"message_id"`
	}
	if err := json.Unmarshal(res.Result, &msg); err != nil {
		return 0, false
	}
	return msg.MessageID, true
}

func (n *Notifier) EditMessage(msgID int64, text string, chatID int64, kb map[string]any) EditResult {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	payload := map[string]any{
		"chat_id":                  chatID,
		"message_id":               msgID,
		"text":                     text,
		"parse_mode":               "HTML",
		"disable_web_page_preview": true,
	}
	if kb != nil {
		payload["reply_markup"] = kb
	}
	_, er := n.APICall("editMessageText", payload)
	return er
}

func (n *Notifier) EditCaption(msgID int64, caption string, chatID int64, kb map[string]any) EditResult {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	payload := map[string]any{
		"chat_id":    chatID,
		"message_id": msgID,
		"caption":    truncateRunes(caption, maxCaptionLen),
		"parse_mode": "HTML",
	}
	if kb != nil {
		payload["reply_markup"] = kb
	}
	_, er := n.APICall("editMessageCaption", payload)
	return er
}

func (n *Notifier) SendPhotoPanel(photoPath, caption string, chatID int64, kb map[string]any) (int64, bool) {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	if chatID == 0 || n.Token() == "" {
		return 0, false
	}
	photoBytes, err := os.ReadFile(photoPath)
	if err != nil {
		return 0, false
	}

	var buf bytes.Buffer
	w := multipart.NewWriter(&buf)
	_ = w.WriteField("chat_id", strconv.FormatInt(chatID, 10))
	if caption != "" {
		_ = w.WriteField("caption", truncateRunes(caption, maxCaptionLen))
		_ = w.WriteField("parse_mode", "HTML")
	}
	if kb != nil {
		kbBytes, _ := json.Marshal(kb)
		_ = w.WriteField("reply_markup", string(kbBytes))
	}
	part, err := w.CreateFormFile("photo", filepath.Base(photoPath))
	if err != nil {
		return 0, false
	}
	_, _ = part.Write(photoBytes)
	_ = w.Close()

	url := fmt.Sprintf(n.apiBase, n.Token(), "sendPhoto")
	req, err := http.NewRequest(http.MethodPost, url, &buf)
	if err != nil {
		return 0, false
	}
	req.Header.Set("Content-Type", w.FormDataContentType())

	resp, err := n.httpClient.Do(req)
	if err != nil {
		slog.Warn("Telegram sendPhoto error", "err", err)
		return 0, false
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))

	var parsed TGAPIResponse
	if err := json.Unmarshal(raw, &parsed); err != nil || !parsed.OK {
		if parsed.Parameters.MigrateToChatID != 0 && parsed.Parameters.MigrateToChatID != chatID {
			slog.Warn("Telegram group upgraded to supergroup during sendPhoto; retrying with new chat_id",
				"old_chat_id", chatID,
				"new_chat_id", parsed.Parameters.MigrateToChatID,
			)
			n.cfg.Telegram.ChatID = parsed.Parameters.MigrateToChatID
			return n.SendPhotoPanel(photoPath, caption, parsed.Parameters.MigrateToChatID, kb)
		}
		slog.Warn("Telegram sendPhoto failed", "desc", parsed.Description)
		return 0, false
	}
	var msg struct {
		MessageID int64 `json:"message_id"`
	}
	if err := json.Unmarshal(parsed.Result, &msg); err != nil {
		return 0, false
	}
	return msg.MessageID, true
}

func (n *Notifier) EditPhotoPanel(msgID int64, photoPath, caption string, chatID int64, kb map[string]any) EditResult {
	if chatID == 0 {
		chatID = n.ChatID()
	}
	if chatID == 0 || n.Token() == "" {
		return EditResult{Error: "not configured"}
	}
	photoBytes, err := os.ReadFile(photoPath)
	if err != nil {
		return EditResult{Error: err.Error()}
	}

	mediaJSON, _ := json.Marshal(map[string]any{
		"type":       "photo",
		"media":      "attach://snapshot",
		"caption":    truncateRunes(caption, maxCaptionLen),
		"parse_mode": "HTML",
	})

	var buf bytes.Buffer
	w := multipart.NewWriter(&buf)
	_ = w.WriteField("chat_id", strconv.FormatInt(chatID, 10))
	_ = w.WriteField("message_id", strconv.FormatInt(msgID, 10))
	_ = w.WriteField("media", string(mediaJSON))
	if kb != nil {
		kbBytes, _ := json.Marshal(kb)
		_ = w.WriteField("reply_markup", string(kbBytes))
	}
	part, err := w.CreateFormFile("snapshot", "snapshot.png")
	if err != nil {
		return EditResult{Error: err.Error()}
	}
	_, _ = part.Write(photoBytes)
	_ = w.Close()

	url := fmt.Sprintf(n.apiBase, n.Token(), "editMessageMedia")
	req, err := http.NewRequest(http.MethodPost, url, &buf)
	if err != nil {
		return EditResult{Error: err.Error()}
	}
	req.Header.Set("Content-Type", w.FormDataContentType())

	resp, err := n.httpClient.Do(req)
	if err != nil {
		return EditResult{Error: err.Error()}
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2<<20))

	var parsed TGAPIResponse
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return EditResult{Error: fmt.Sprintf("HTTP %d invalid JSON", resp.StatusCode)}
	}
	if parsed.OK {
		return EditResult{OK: true}
	}
	if strings.Contains(strings.ToLower(parsed.Description), "message is not modified") {
		return EditResult{OK: true}
	}
	if resp.StatusCode == http.StatusTooManyRequests || parsed.Parameters.RetryAfter > 0 {
		ra := parsed.Parameters.RetryAfter
		if ra <= 0 {
			ra = 5
		}
		return EditResult{
			RetryAfterSec: ra,
			Error:         fmt.Sprintf("HTTP 429 retry_after=%.0fs", ra),
		}
	}
	return EditResult{
		PermanentGone: IsPermanentMessageGoneError(parsed.Description),
		Error:         parsed.Description,
	}
}

func (n *Notifier) AnswerCallback(cbID, text string, showAlert bool) {
	_, _ = n.APICall("answerCallbackQuery", map[string]any{
		"callback_query_id": cbID,
		"text":              truncateRunes(text, 200),
		"show_alert":        showAlert,
	})
}

// BotPanelSender abstracts Notifier methods for clean unit testing of Bot.
type BotPanelSender interface {
	Enabled() bool
	ChatID() int64
	GetMe() (string, int64, bool)
	APICall(method string, payload map[string]any) (TGAPIResponse, EditResult)
	APICallContext(ctx context.Context, method string, payload map[string]any) (TGAPIResponse, EditResult)
	SendMessage(text string, chatID int64, kb map[string]any) (int64, bool)
	DeleteMessage(msgID int64, chatID int64)
	EditMessage(msgID int64, text string, chatID int64, kb map[string]any) EditResult
	EditCaption(msgID int64, caption string, chatID int64, kb map[string]any) EditResult
	SendPhotoPanel(photoPath, caption string, chatID int64, kb map[string]any) (int64, bool)
	EditPhotoPanel(msgID int64, photoPath, caption string, chatID int64, kb map[string]any) EditResult
	AnswerCallback(cbID, text string, showAlert bool)
}

// Bot maintains ONE persistent Telegram photo + control panel message and handles commands/buttons.
type Bot struct {
	cfg      config.AppConfig
	android  *android.Controller
	watchdog *watchdog.Manager
	store    *state.Store
	sender   BotPanelSender

	panelMu     sync.Mutex
	eventsMu    sync.Mutex
	events      []string
	refreshCh   chan struct{}
	stopCh      chan struct{}
	ctx         context.Context
	cancel      context.CancelFunc
	stopOnce    sync.Once
	wg          sync.WaitGroup
	offset      int64
	lastRefresh time.Time
}

func NewBot(
	cfg config.AppConfig,
	ctrl *android.Controller,
	wd *watchdog.Manager,
	store *state.Store,
	sender BotPanelSender,
) *Bot {
	return &Bot{
		cfg:       cfg,
		android:   ctrl,
		watchdog:  wd,
		store:     store,
		sender:    sender,
		refreshCh: make(chan struct{}, 1),
	}
}

func (b *Bot) isAuthorized(userID, chatID int64) bool {
	if len(b.cfg.Telegram.AuthorizedUserIDs) > 0 {
		for _, id := range b.cfg.Telegram.AuthorizedUserIDs {
			if id == userID {
				return true
			}
		}
		return false
	}
	if b.cfg.Telegram.ChatID != 0 {
		return chatID == b.cfg.Telegram.ChatID
	}
	return true
}

// RecordEvent appends a timestamped event to the rolling 3-event history inside the single panel.
func (b *Bot) RecordEvent(level, text string) {
	entry := fmt.Sprintf("%s %s %s", time.Now().Format("15:04"), alertEmoji(level), strings.TrimSpace(text))
	b.eventsMu.Lock()
	b.events = append(b.events, entry)
	if len(b.events) > maxEventCount {
		b.events = b.events[len(b.events)-maxEventCount:]
	}
	b.eventsMu.Unlock()
	b.RequestPanelRefresh()
}

func (b *Bot) getEvents() []string {
	b.eventsMu.Lock()
	defer b.eventsMu.Unlock()
	cp := make([]string, len(b.events))
	copy(cp, b.events)
	return cp
}

func (b *Bot) RequestPanelRefresh() {
	select {
	case b.refreshCh <- struct{}{}:
	default:
	}
}

// EnsurePanelMessage updates the SINGLE persistent panel message in-place (or creates it once).
func (b *Bot) EnsurePanelMessage(forceNew, withScreenshot bool) int64 {
	if !b.sender.Enabled() {
		return 0
	}

	b.panelMu.Lock()
	defer b.panelMu.Unlock()
	start := time.Now()

	var shot string
	var metrics android.SystemMetrics
	var wg sync.WaitGroup
	if withScreenshot {
		wg.Add(1)
		go func() {
			defer wg.Done()
			shot = b.android.CaptureScreenshot(b.cfg.ScreenshotDir)
		}()
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		metrics = b.android.GetSystemMetrics()
	}()
	wg.Wait()

	if shot != "" {
		defer func(p string) { _ = os.Remove(p) }(shot)
	}

	states := b.watchdog.GetStates()
	paused := b.watchdog.IsAllPaused()
	caption := FormatPanelHTML(b.cfg.DeviceName, &metrics, states, paused, b.getEvents())
	kb := BuildControlKeyboard(states, paused, false)

	saved, hasSaved := b.store.GetPanelMessage(b.cfg.DeviceName)
	sameChat := hasSaved && saved.ChannelID == b.sender.ChatID()
	hasShot := shot != ""
	slog.Info("Panel sync", "chat_id", b.sender.ChatID(), "has_shot", hasShot, "has_saved", sameChat)

	if !forceNew && sameChat {
		if saved.IsPhoto {
			if hasShot {
				res := b.sender.EditPhotoPanel(saved.MessageID, shot, caption, 0, kb)
				if res.OK {
					slog.Info("Panel updated in-place", "msg_id", saved.MessageID, "mode", "photo", "ms", time.Since(start).Milliseconds())
					return saved.MessageID
				}
				if !res.PermanentGone {
					slog.Warn("editMessageMedia failed transiently; falling back to editMessageCaption", "msg_id", saved.MessageID, "err", res.Error)
					capRes := b.sender.EditCaption(saved.MessageID, caption, 0, kb)
					if capRes.OK {
						slog.Info("Panel updated in-place", "msg_id", saved.MessageID, "mode", "caption_fallback", "ms", time.Since(start).Milliseconds())
						return saved.MessageID
					}
					if !capRes.PermanentGone {
						return saved.MessageID
					}
				}
				slog.Warn("Saved photo panel permanently gone; recreating", "msg_id", saved.MessageID)
			} else {
				capRes := b.sender.EditCaption(saved.MessageID, caption, 0, kb)
				if capRes.OK {
					slog.Info("Panel updated in-place", "msg_id", saved.MessageID, "mode", "caption", "ms", time.Since(start).Milliseconds())
					return saved.MessageID
				}
				if !capRes.PermanentGone {
					return saved.MessageID
				}
				slog.Warn("Saved photo panel permanently gone; recreating", "msg_id", saved.MessageID)
			}
		} else {
			// Saved panel is text-only: if we now have a valid screenshot, upgrade it once
			// to a photo panel and delete the old text placeholder so only 1 message remains.
			if hasShot {
				if newID, ok := b.sender.SendPhotoPanel(shot, caption, 0, kb); ok && newID > 0 {
					b.sender.DeleteMessage(saved.MessageID, 0)
					_ = b.store.SavePanelMessage(b.cfg.DeviceName, state.PanelLocation{
						ChannelID: b.sender.ChatID(),
						MessageID: newID,
						IsPhoto:   true,
					})
					slog.Info("Upgraded text panel to photo panel", "old_msg_id", saved.MessageID, "msg_id", newID, "ms", time.Since(start).Milliseconds())
					return newID
				}
			}
			res := b.sender.EditMessage(saved.MessageID, caption, 0, kb)
			if res.OK {
				slog.Info("Panel updated in-place", "msg_id", saved.MessageID, "mode", "text", "ms", time.Since(start).Milliseconds())
				return saved.MessageID
			}
			if !res.PermanentGone {
				return saved.MessageID
			}
			slog.Warn("Saved text panel permanently gone; recreating", "msg_id", saved.MessageID)
		}
	}

	if hasShot {
		if newID, ok := b.sender.SendPhotoPanel(shot, caption, 0, kb); ok && newID > 0 {
			slog.Info("Created live Telegram photo panel", "msg_id", newID, "chat_id", b.sender.ChatID())
			_ = b.store.SavePanelMessage(b.cfg.DeviceName, state.PanelLocation{
				ChannelID: b.sender.ChatID(),
				MessageID: newID,
				IsPhoto:   true,
			})
			return newID
		}
	}

	if newID, ok := b.sender.SendMessage(caption, 0, kb); ok && newID > 0 {
		slog.Info("Created fallback Telegram text panel", "msg_id", newID, "chat_id", b.sender.ChatID())
		_ = b.store.SavePanelMessage(b.cfg.DeviceName, state.PanelLocation{
			ChannelID: b.sender.ChatID(),
			MessageID: newID,
			IsPhoto:   false,
		})
		return newID
	}
	return 0
}

func (b *Bot) showRebootConfirmation() {
	saved, hasSaved := b.store.GetPanelMessage(b.cfg.DeviceName)
	if !hasSaved || saved.ChannelID != b.sender.ChatID() {
		b.EnsurePanelMessage(false, false)
		saved, hasSaved = b.store.GetPanelMessage(b.cfg.DeviceName)
	}
	if !hasSaved {
		return
	}
	b.panelMu.Lock()
	defer b.panelMu.Unlock()
	kb := BuildControlKeyboard(b.watchdog.GetStates(), b.watchdog.IsAllPaused(), true)
	prompt := fmt.Sprintf("⚠️ <b>Confirm reboot for %s?</b>", esc(b.cfg.DeviceName))
	if saved.IsPhoto {
		b.sender.EditCaption(saved.MessageID, prompt, 0, kb)
	} else {
		b.sender.EditMessage(saved.MessageID, prompt, 0, kb)
	}
}

type tgUpdate struct {
	UpdateID      int64            `json:"update_id"`
	Message       *tgMessage       `json:"message"`
	CallbackQuery *tgCallbackQuery `json:"callback_query"`
}

type tgMessage struct {
	MessageID int64  `json:"message_id"`
	Text      string `json:"text"`
	Chat      struct {
		ID int64 `json:"id"`
	} `json:"chat"`
	From struct {
		ID int64 `json:"id"`
	} `json:"from"`
}

type tgCallbackQuery struct {
	ID      string     `json:"id"`
	Data    string     `json:"data"`
	Message *tgMessage `json:"message"`
	From    struct {
		ID int64 `json:"id"`
	} `json:"from"`
}

func (b *Bot) handleCommand(msg *tgMessage) {
	if msg == nil || !strings.HasPrefix(strings.TrimSpace(msg.Text), "/") {
		return
	}
	if !b.isAuthorized(msg.From.ID, msg.Chat.ID) {
		b.RecordEvent("warning", fmt.Sprintf("Unauthorized cmd from user %d", msg.From.ID))
		b.EnsurePanelMessage(false, false)
		return
	}

	fields := strings.Fields(msg.Text)
	cmd := strings.ToLower(strings.SplitN(fields[0], "@", 2)[0])

	switch cmd {
	case "/start", "/panel":
		b.EnsurePanelMessage(true, true)
	case "/status", "/snapshot":
		b.EnsurePanelMessage(false, true)
	case "/reconnect":
		b.RecordEvent("info", "Reconnect triggered via command")
		b.EnsurePanelMessage(false, false)
		res := b.watchdog.ReconnectAll("telegram_command")
		okCount := 0
		for _, r := range res {
			if r.OK {
				okCount++
			}
		}
		b.RecordEvent("success", fmt.Sprintf("Reconnect done (%d/%d OK)", okCount, len(res)))
		b.EnsurePanelMessage(false, true)
	case "/pause":
		b.watchdog.PauseAll()
		_ = b.store.SetPaused(true)
		b.RecordEvent("info", "Watchdog paused")
		b.EnsurePanelMessage(false, false)
	case "/resume":
		b.watchdog.ResumeAll()
		_ = b.store.SetPaused(false)
		b.RecordEvent("success", "Watchdog resumed")
		b.EnsurePanelMessage(false, false)
	case "/reboot":
		b.showRebootConfirmation()
	}
}

func (b *Bot) handleCallback(cb *tgCallbackQuery) {
	if cb == nil {
		return
	}
	var chatID int64
	if cb.Message != nil {
		chatID = cb.Message.Chat.ID
	}
	if !b.isAuthorized(cb.From.ID, chatID) {
		b.sender.AnswerCallback(cb.ID, "⛔ Not authorized.", true)
		return
	}

	switch {
	case cb.Data == "rw:reconnect_all":
		b.sender.AnswerCallback(cb.ID, "🔄 Reconnecting...", false)
		b.RecordEvent("info", "Manual reconnect started")
		b.EnsurePanelMessage(false, false)
		res := b.watchdog.ReconnectAll("telegram_button")
		okCount := 0
		for _, r := range res {
			if r.OK {
				okCount++
			}
		}
		b.RecordEvent("success", fmt.Sprintf("Reconnect done (%d/%d OK)", okCount, len(res)))
		b.EnsurePanelMessage(false, true)

	case strings.HasPrefix(cb.Data, "rw:reconnect:"):
		idxStr := strings.TrimPrefix(cb.Data, "rw:reconnect:")
		idx, err := strconv.Atoi(idxStr)
		states := b.watchdog.GetStates()
		if err != nil || idx < 0 || idx >= len(states) {
			b.sender.AnswerCallback(cb.ID, "Instance not found.", false)
			return
		}
		target := states[idx]
		b.sender.AnswerCallback(cb.ID, "🔄 Reconnecting "+target.Label+"...", false)
		b.RecordEvent("info", "Reconnecting "+target.Label)
		b.EnsurePanelMessage(false, false)
		ok, detail := b.watchdog.ReconnectInstance(target.Package, "telegram_button")
		lvl := "error"
		if ok {
			lvl = "success"
		}
		b.RecordEvent(lvl, fmt.Sprintf("%s: %s", target.Label, detail))
		b.EnsurePanelMessage(false, true)

	case cb.Data == "rw:toggle_pause":
		if b.watchdog.IsAllPaused() {
			b.watchdog.ResumeAll()
			_ = b.store.SetPaused(false)
			b.RecordEvent("success", "Watchdog resumed")
			b.sender.AnswerCallback(cb.ID, "▶️ Watchdog resumed", false)
		} else {
			b.watchdog.PauseAll()
			_ = b.store.SetPaused(true)
			b.RecordEvent("info", "Watchdog paused")
			b.sender.AnswerCallback(cb.ID, "⏸️ Watchdog paused", false)
		}
		b.EnsurePanelMessage(false, false)

	case cb.Data == "rw:snapshot":
		b.sender.AnswerCallback(cb.ID, "📸 Updating screenshot...", false)
		b.RecordEvent("info", "Manual screenshot refresh")
		b.EnsurePanelMessage(false, true)

	case cb.Data == "rw:reboot_ask":
		b.sender.AnswerCallback(cb.ID, "Confirm reboot?", false)
		b.showRebootConfirmation()

	case cb.Data == "rw:reboot_cancel":
		b.sender.AnswerCallback(cb.ID, "Reboot cancelled.", false)
		b.EnsurePanelMessage(false, false)

	case cb.Data == "rw:reboot_confirm":
		b.sender.AnswerCallback(cb.ID, "🔁 Rebooting device...", false)
		b.RecordEvent("warning", "Reboot command sent")
		b.EnsurePanelMessage(false, false)
		b.android.RebootDevice()

	default:
		b.sender.AnswerCallback(cb.ID, "", false)
	}
}

func (b *Bot) pollLoop() {
	defer b.wg.Done()
	backoff := 3 * time.Second
	for {
		select {
		case <-b.ctx.Done():
			return
		case <-b.stopCh:
			return
		default:
		}

		res, er := b.sender.APICallContext(b.ctx, "getUpdates", map[string]any{
			"offset":          b.offset,
			"timeout":         25,
			"allowed_updates": []string{"message", "callback_query"},
		})
		if !er.OK {
			if b.ctx.Err() != nil {
				return
			}
			wait := backoff
			if er.RetryAfterSec > 0 {
				wait = time.Duration(er.RetryAfterSec) * time.Second
			}
			select {
			case <-b.ctx.Done():
				return
			case <-b.stopCh:
				return
			case <-time.After(wait):
			}
			if backoff < 30*time.Second {
				backoff *= 2
			}
			continue
		}

		backoff = 3 * time.Second
		var updates []tgUpdate
		if err := json.Unmarshal(res.Result, &updates); err != nil {
			continue
		}
		for _, u := range updates {
			if u.UpdateID >= b.offset {
				b.offset = u.UpdateID + 1
			}
			if u.CallbackQuery != nil {
				go b.handleCallback(u.CallbackQuery)
			} else if u.Message != nil {
				go b.handleCommand(u.Message)
			}
		}
	}
}

func (b *Bot) panelRefreshLoop() {
	defer b.wg.Done()
	interval := time.Duration(b.cfg.Telegram.PanelUpdateIntervalSec) * time.Second
	if interval < 15*time.Second {
		interval = 15 * time.Second
	}
	timer := time.NewTimer(interval)
	defer timer.Stop()

	for {
		triggeredByEvent := false
		select {
		case <-b.stopCh:
			return
		case <-b.refreshCh:
			triggeredByEvent = true
			if since := time.Since(b.lastRefresh); since < 3*time.Second {
				select {
				case <-b.stopCh:
					return
				case <-time.After(3*time.Second - since):
				}
			}
		case <-timer.C:
		}

		b.EnsurePanelMessage(false, !triggeredByEvent)
		b.lastRefresh = time.Now()
		timer.Reset(interval)
	}
}

func (b *Bot) Start() {
	if uname, id, ok := b.sender.GetMe(); ok {
		slog.Info("Telegram bot connected", "username", uname, "id", id, "device", b.cfg.DeviceName)
	} else {
		slog.Warn("Telegram getMe failed; will keep retrying in background")
	}
	b.ctx, b.cancel = context.WithCancel(context.Background())
	b.stopCh = make(chan struct{})
	b.wg.Add(2)
	go b.pollLoop()
	go b.panelRefreshLoop()

	if b.sender.Enabled() {
		go func() {
			b.EnsurePanelMessage(false, true)
			b.lastRefresh = time.Now()
		}()
	}
}

func (b *Bot) Stop() {
	b.stopOnce.Do(func() {
		if b.cancel != nil {
			b.cancel()
		}
		if b.stopCh != nil {
			close(b.stopCh)
		}
	})
	b.wg.Wait()
}
