package state

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
)

// PanelLocation stores the persistent Telegram panel message ID and type.
type PanelLocation struct {
	ChannelID int64 `json:"channel_id"`
	MessageID int64 `json:"message_id"`
	IsPhoto   bool  `json:"is_photo"`
}

type statePayload struct {
	Paused bool                     `json:"paused"`
	Panels map[string]PanelLocation `json:"panels,omitempty"`
}

// Store persists lightweight runtime state atomically to a local JSON file.
type Store struct {
	path string
	mu   sync.RWMutex
	data statePayload
}

// NewStore loads or initializes a local JSON state store at path.
func NewStore(path string) *Store {
	s := &Store{
		path: path,
		data: statePayload{Panels: make(map[string]PanelLocation)},
	}
	s.load()
	return s
}

func (s *Store) load() {
	s.mu.Lock()
	defer s.mu.Unlock()

	raw, err := os.ReadFile(s.path)
	if err != nil || len(raw) == 0 {
		return
	}
	var parsed statePayload
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return
	}
	if parsed.Panels == nil {
		parsed.Panels = make(map[string]PanelLocation)
	}
	s.data = parsed
}

func (s *Store) saveLocked() error {
	dir := filepath.Dir(s.path)
	if dir != "" && dir != "." {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return err
		}
	} else {
		dir = "."
	}

	raw, err := json.MarshalIndent(s.data, "", "  ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')

	tmp, err := os.CreateTemp(dir, "."+filepath.Base(s.path)+".*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if _, err := tmp.Write(raw); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, s.path)
}

// IsPaused returns whether the watchdog pause state is persisted.
func (s *Store) IsPaused() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.data.Paused
}

// SetPaused persists the watchdog pause flag atomically.
func (s *Store) SetPaused(paused bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.data.Paused = paused
	return s.saveLocked()
}

// GetPanelMessage returns the saved Telegram panel location for deviceName, if any.
func (s *Store) GetPanelMessage(deviceName string) (PanelLocation, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	loc, ok := s.data.Panels[deviceName]
	return loc, ok
}

// SavePanelMessage persists the Telegram panel location for deviceName atomically.
func (s *Store) SavePanelMessage(deviceName string, loc PanelLocation) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.data.Panels == nil {
		s.data.Panels = make(map[string]PanelLocation)
	}
	s.data.Panels[deviceName] = loc
	return s.saveLocked()
}
