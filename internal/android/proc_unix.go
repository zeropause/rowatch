//go:build !windows

package android

import (
	"os/exec"
	"syscall"
	"time"
)

func configureCommandIsolation(c *exec.Cmd) {
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	c.Cancel = func() error {
		if c.Process != nil && c.Process.Pid > 0 {
			// Kill the entire process group (su + any hung grandchild like screencap)
			_ = syscall.Kill(-c.Process.Pid, syscall.SIGKILL)
			return c.Process.Kill()
		}
		return nil
	}
	c.WaitDelay = 2 * time.Second
}
