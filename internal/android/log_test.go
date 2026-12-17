package android_test

import (
	"testing"

	"github.com/zeropause/rowatch/internal/android"
)

func TestParseRobloxLogDisconnect(t *testing.T) {
	// Joined and still in game
	okLog := "MTIME=1000\n12:[FLog::Network] Connection accepted from 1.2.3.4:50000\n"
	if disc, _ := android.ParseRobloxLogDisconnect(okLog, 900); disc {
		t.Fatal("expected not disconnected after join")
	}

	// Joined then kicked (Error 267)
	kickLog := "MTIME=1000\n12:[FLog::Network] Connection accepted from 1.2.3.4:50000\n45:[FLog::Output] You were kicked from this experience (Error Code: 267)\n"
	if disc, snip := android.ParseRobloxLogDisconnect(kickLog, 900); !disc || snip == "" {
		t.Fatalf("expected disconnect detected after kick, got disc=%v snip=%q", disc, snip)
	}

	// Old log from before last launch is ignored
	if disc, _ := android.ParseRobloxLogDisconnect(kickLog, 1050); disc {
		t.Fatal("expected stale log before sinceTS to be ignored")
	}

	// Disconnected then rejoined -> NOT disconnected
	rejoinLog := "MTIME=1000\n10:[FLog::Network] Connection lost\n50:[FLog::Network] Connection accepted from 1.2.3.4:50001\n"
	if disc, _ := android.ParseRobloxLogDisconnect(rejoinLog, 900); disc {
		t.Fatal("expected not disconnected after subsequent rejoin")
	}
}
