//go:build windows

package android

import (
	"os/exec"
	"time"
)

func configureCommandIsolation(c *exec.Cmd) {
	c.WaitDelay = 2 * time.Second
}
