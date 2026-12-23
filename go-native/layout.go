package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

// Map literal source labels only. The uncredentialed adapter changes no invoice
// values. Reparse with the native controls and bind the original file digest.
func (a *agentRun) recoverLayout(ctx context.Context) error {
	switch strings.ToLower(filepath.Ext(a.doc.source)) {
	case ".json", ".txt", ".pdf":
	default:
		return nil
	}
	if !utf8.Valid(a.doc.text) {
		return nil
	}
	state := map[string]any{"source": string(a.doc.text)}
	if a.jev != nil {
		s, err := a.judge(ctx, state, "unambiguous", "identified")
		if err != nil {
			return err
		}
		if s.Unambiguous == nil || s.Identified == nil {
			return errors.New("missing layout evidence")
		}
		if err = a.audit("screening", "layout_check", map[string]any{"model": s.Model, "elapsed_ms": s.Elapsed, "input_tokens": s.Input, "output_tokens": s.Output, "unambiguous": s.Unambiguous, "identified": s.Identified}); err != nil {
			return err
		}
	}
	var m struct{ Action, Labels, Reason string }
	state["parse_error"] = a.doc.err.Error()
	spec := object(map[string]any{"action": enum("map", "unresolved"), "labels": sentence, "reason": sentence}, "action", "labels", "reason")
	t, err := a.tool(ctx, instructions["layout"], "map_layout", spec, prompt(state), &m)
	if err != nil {
		return err
	}
	if !validReason(m.Reason) || !validReason(m.Labels) || (m.Action != "map" && m.Action != "unresolved") {
		return errors.New("invalid layout response")
	}
	status := "unresolved"
	if m.Action == "map" {
		py := os.Getenv("INVOICE_PYTHON")
		if py == "" {
			py = "../.venv/bin/python"
			if _, e := os.Stat(py); e != nil {
				py = "python3"
			}
		}
		cmd := exec.CommandContext(ctx, py, "-I", "-B", "../agents/layout.py")
		cmd.Env = []string{"PATH=" + os.Getenv("PATH")}
		cmd.Stdin = bytes.NewReader(mustJSON(map[string]string{"source": string(a.doc.text), "suffix": strings.ToLower(filepath.Ext(a.doc.source)), "labels": m.Labels}))
		body, e := cmd.Output()
		if e != nil {
			return errors.New("layout adapter interrupted")
		}
		var parsed struct{ Text string }
		if json.Unmarshal(body, &parsed) == nil && parsed.Text != "" {
			amended := []byte(parsed.Text)
			if inv, e := parseSource(a.doc.source, amended, a.doc.scanned); e == nil {
				a.doc.text, a.doc.value, a.doc.err = amended, &inv, nil
				status = "recovered"
			}
		}
	}
	if err := a.audit("extraction", "map_layout", struct {
		toolResult
		Action string `json:"action"`
		Labels string `json:"labels"`
		Reason string `json:"reason"`
		Digest string `json:"sha256"`
		Status string `json:"status"`
	}{t, m.Action, m.Labels, m.Reason, a.doc.digest, status}); err != nil {
		return err
	}
	if a.doc.err != nil {
		a.doc.err = fmt.Errorf("%w. %s", a.doc.err, m.Reason)
		return nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.db.registerIntake(a.doc, nil)
}
