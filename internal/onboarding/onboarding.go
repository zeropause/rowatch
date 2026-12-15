package onboarding

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"runtime"
	"strconv"
	"strings"

	"github.com/zeropause/rowatch/internal/config"
)

func readLine(r *bufio.Reader, w io.Writer, prompt string) (string, error) {
	_, _ = fmt.Fprint(w, prompt)
	line, err := r.ReadString('\n')
	if err != nil && len(line) == 0 {
		return "", err
	}
	return strings.TrimSpace(line), nil
}

func promptStr(r *bufio.Reader, w io.Writer, label, def string, required bool) string {
	suffix := ""
	if def != "" {
		suffix = fmt.Sprintf(" [%s]", def)
	}
	for {
		raw, err := readLine(r, w, label+suffix+": ")
		if err != nil {
			return def
		}
		if raw == "" {
			raw = def
		}
		if raw != "" || !required {
			return raw
		}
		_, _ = fmt.Fprintln(w, "  -> This field is required. Please enter a value.")
	}
}

func promptBool(r *bufio.Reader, w io.Writer, label string, def bool) bool {
	hint := "y/N"
	if def {
		hint = "Y/n"
	}
	for {
		raw, err := readLine(r, w, fmt.Sprintf("%s [%s]: ", label, hint))
		if err != nil || raw == "" {
			return def
		}
		switch strings.ToLower(raw) {
		case "y", "yes", "1", "true":
			return true
		case "n", "no", "0", "false":
			return false
		default:
			_, _ = fmt.Fprintln(w, "  -> Please answer 'y' or 'n'.")
		}
	}
}

func promptInt(r *bufio.Reader, w io.Writer, label string, def *int64, minVal *int64, nonZero bool) int64 {
	suffix := ""
	if def != nil {
		suffix = fmt.Sprintf(" [%d]", *def)
	}
	for {
		raw, err := readLine(r, w, label+suffix+": ")
		if err != nil && def != nil {
			return *def
		}
		if raw == "" {
			if def != nil && !(nonZero && *def == 0) {
				return *def
			}
			_, _ = fmt.Fprintln(w, "  -> This number is required.")
			continue
		}
		val, convErr := strconv.ParseInt(raw, 10, 64)
		if convErr != nil {
			_, _ = fmt.Fprintln(w, "  -> Invalid number. Please enter digits only (negative allowed for group Chat IDs).")
			continue
		}
		if nonZero && val == 0 {
			_, _ = fmt.Fprintln(w, "  -> Value cannot be 0. Please enter a valid ID.")
			continue
		}
		if minVal != nil && val < *minVal {
			_, _ = fmt.Fprintf(w, "  -> Please enter an integer >= %d.\n", *minVal)
			continue
		}
		return val
	}
}

func promptToken(r *bufio.Reader, w io.Writer) string {
	for {
		raw, err := readLine(r, w, "Telegram Bot Token from @BotFather (type 'skip' for headless mode): ")
		if err != nil {
			return ""
		}
		if raw == "" {
			_, _ = fmt.Fprintln(w, "  -> Bot Token cannot be empty. Paste your token from @BotFather, or type 'skip'.")
			continue
		}
		if strings.EqualFold(raw, "skip") {
			return ""
		}
		if !strings.Contains(raw, ":") || len(raw) < 20 {
			_, _ = fmt.Fprintln(w, "  -> That doesn't look like a valid Telegram Bot Token (expected: 123456789:ABCdef...).")
			continue
		}
		return raw
	}
}

func parseIntList(raw string) []int64 {
	var out []int64
	for _, p := range strings.Split(raw, ",") {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		if v, err := strconv.ParseInt(p, 10, 64); err == nil {
			out = append(out, v)
		}
	}
	return out
}

// Run runs the interactive 5-step onboarding wizard writing configPath and envPath.
func Run(configPath, envPath string, in io.Reader, out io.Writer) error {
	r := bufio.NewReader(in)
	_, _ = fmt.Fprintln(out, "\n==========================================")
	_, _ = fmt.Fprintln(out, "   RoWatch (Go) — Telegram Setup Wizard")
	_, _ = fmt.Fprintln(out, "==========================================")
	_, _ = fmt.Fprint(out, "Answer each question one by one (press Enter for [default]).\n\n")

	_, _ = fmt.Fprintln(out, "[1/5] Device Identity")
	deviceName := promptStr(r, out, "Device name (e.g. R1-VSP)", "R1-VSP", true)

	_, _ = fmt.Fprintln(out, "\n[2/5] Telegram Bot Control Panel")
	botToken := promptToken(r, out)
	var chatID int64
	var authIDs []int64
	if botToken != "" {
		chatID = promptInt(r, out, "Telegram Chat ID (your user ID or group ID like -100...)", nil, nil, true)
		authRaw := promptStr(r, out, "Authorized Telegram User IDs (comma-separated, Enter to allow configured chat)", "", false)
		authIDs = parseIntList(authRaw)
	}

	_, _ = fmt.Fprintln(out, "\n[3/5] Roblox Join Target")
	_, _ = fmt.Fprintln(out, "  1) Public Lobby (by Place ID -> roblox://placeId=<ID>)")
	_, _ = fmt.Fprintln(out, "  2) Private Server URL (https://www.roblox.com/share?...)")
	var joinMode string
	for {
		joinMode = promptStr(r, out, "Choose mode (1 or 2)", "1", true)
		if joinMode == "1" || joinMode == "2" {
			break
		}
		_, _ = fmt.Fprintln(out, "  -> Please enter '1' or '2'.")
	}

	var privateURL string
	var expectedPlaceID *int64
	if joinMode == "1" {
		minOne := int64(1)
		pid := promptInt(r, out, "Roblox Place ID (e.g. 2753915549)", nil, &minOne, true)
		expectedPlaceID = &pid
		privateURL = fmt.Sprintf("roblox://placeId=%d", pid)
	} else {
		privateURL = promptStr(r, out, "Private Server / Deep-Link URL", "", true)
		opt := promptStr(r, out, "Expected Place ID for verification (optional, Enter to skip)", "", false)
		if v, err := strconv.ParseInt(opt, 10, 64); err == nil && v > 0 {
			expectedPlaceID = &v
		}
	}

	_, _ = fmt.Fprintln(out, "\n[4/5] Roblox Instance")
	pkg := promptStr(r, out, "Roblox Android package name", "com.roblox.client", true)
	label := promptStr(r, out, "Instance label", deviceName, true)
	uidRaw := promptStr(r, out, "Manual Roblox User ID (optional, Enter for auto-detect via root cookie)", "", false)
	var uidPtr *int64
	if v, err := strconv.ParseInt(uidRaw, 10, 64); err == nil && v > 0 {
		uidPtr = &v
	}

	instances := []config.InstanceConfig{
		{
			Package:         pkg,
			Label:           label,
			UserID:          uidPtr,
			ExpectedPlaceID: expectedPlaceID,
		},
	}

	for promptBool(r, out, "Add another Roblox instance (clone)?", false) {
		exPkg := promptStr(r, out, "Clone package name (e.g. com.mangcut.rulod)", "", true)
		exLbl := promptStr(r, out, "Clone label", fmt.Sprintf("%s-%d", deviceName, len(instances)+1), true)
		exUIDRaw := promptStr(r, out, "Manual Roblox User ID (optional)", "", false)
		var exUID *int64
		if v, err := strconv.ParseInt(exUIDRaw, 10, 64); err == nil && v > 0 {
			exUID = &v
		}
		instances = append(instances, config.InstanceConfig{
			Package:         exPkg,
			Label:           exLbl,
			UserID:          exUID,
			ExpectedPlaceID: expectedPlaceID,
		})
	}

	_, _ = fmt.Fprintln(out, "\n[5/5] Watchdog & Live Screenshot Panel Settings")
	usePresence := promptBool(r, out, "Enable Roblox Presence API watchdog (detects lobby/disconnect in background)?", true)
	extractCookies := false
	if usePresence {
		extractCookies = promptBool(r, out, "Auto-extract .ROBLOSECURITY cookie via root for Presence API?", true)
	}
	defInt := int64(60)
	minInt := int64(15)
	panelInterval := promptInt(r, out, "Live screenshot & panel auto-refresh interval in seconds", &defInt, &minInt, false)

	cfg := config.DefaultAppConfig()
	cfg.DeviceName = deviceName
	cfg.PrivateURL = privateURL
	cfg.Instances = instances
	cfg.Watchdog.UsePresenceAPI = usePresence
	cfg.Watchdog.ExtractCookiesFromRoot = extractCookies
	cfg.Telegram = config.TelegramConfig{
		ChatID:                 chatID,
		AuthorizedUserIDs:      authIDs,
		PanelUpdateIntervalSec: int(panelInterval),
	}

	cfgBytes, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	if err := os.WriteFile(configPath, append(cfgBytes, '\n'), 0o644); err != nil {
		return err
	}

	envContent := fmt.Sprintf(
		"# Generated by RoWatch Onboarding Wizard\nTELEGRAM_BOT_TOKEN=%s\nTELEGRAM_CHAT_ID=%d\nDEVICE_NAME=%s\n",
		botToken, chatID, deviceName,
	)
	if err := os.WriteFile(envPath, []byte(envContent), 0o600); err != nil {
		return err
	}
	if runtime.GOOS != "windows" {
		_ = os.Chmod(envPath, 0o600)
	}

	if _, err := config.LoadConfig(configPath, envPath); err != nil {
		return err
	}

	_, _ = fmt.Fprintf(out, "\nSaved %s and %s successfully!\n", configPath, envPath)
	return nil
}
