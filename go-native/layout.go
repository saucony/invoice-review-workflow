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

// Preserve the source digest through both narrative extraction and JSON relabeling.
func (a *agentRun) recoverLayout(ctx context.Context) error {
	switch strings.ToLower(filepath.Ext(a.doc.source)) {
	case ".json", ".txt", ".pdf":
	default:
		return nil
	}
	if !utf8.Valid(a.doc.text) {
		return nil
	}
	if strings.ToLower(filepath.Ext(a.doc.source)) != ".json" {
		return a.extractDocument(ctx)
	}
	state := map[string]any{"source": string(a.doc.text)}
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

func (d *document) requireSourceFields() {
	ext := strings.ToLower(filepath.Ext(d.source))
	if in := d.value; in != nil && (ext == ".txt" || ext == ".pdf") && (in.Vendor == "" || in.Number == "" || in.DueDate == "" || len(in.Lines) == 0) {
		d.err = errors.New("incomplete text fields, extract directly from the source")
		d.value = nil
	}
}

// The host owns the provider and ledger. A credential-free verifier checks exact
// source spans and arithmetic using the same contract as Python.
func (a *agentRun) extractDocument(ctx context.Context) error {
	rows := strings.Split(a.original, "\n")
	for i, s := range rows {
		rows[i] = fmt.Sprintf("%d | %s", i+1, s)
	}
	state := map[string]any{"source": rows}
	py := os.Getenv("INVOICE_PYTHON")
	if py == "" {
		py = "../.venv/bin/python"
		if _, err := os.Stat(py); err != nil {
			py = "python3"
		}
	}
	for attempt := 0; attempt < 2; attempt++ {
		call, raw, err := a.choose(ctx, instructions["document"], prompt(state), []functionSpec{kit.Document})
		if err != nil {
			return err
		}
		var fields selection
		if json.Unmarshal(raw, &fields) != nil || !validReason(fields.Reason) {
			return errors.New("invalid source selection")
		}
		cmd := exec.CommandContext(ctx, py, "-I", "-B", "../agents/document.py")
		cmd.Env = []string{"PATH=" + os.Getenv("PATH")}
		cmd.Stdin = bytes.NewReader(mustJSON(map[string]any{"source": a.original, "fields": raw, "scanned": a.doc.scanned}))
		out, err := cmd.Output()
		var checked struct {
			Invoice  *invoice `json:"invoice"`
			Feedback string   `json:"feedback"`
		}
		if err != nil || json.Unmarshal(out, &checked) != nil {
			return errors.New("source verifier unavailable")
		}
		if checked.Invoice == nil {
			status := "repair"
			if fields.Action == "hold" || attempt == 1 {
				status = "hold"
			}
			if err := a.audit("extraction", "extract_invoice", struct {
				toolResult
				Status string          `json:"status"`
				Fields json.RawMessage `json:"fields"`
				Reason string          `json:"reason"`
				Source string          `json:"sha256"`
			}{call, status, raw, checked.Feedback, a.doc.digest}); err != nil {
				return err
			}
			if status == "hold" {
				a.doc.err = errors.New(checked.Feedback)
				if fields.Action == "hold" {
					a.doc.err = errors.New(fields.Reason)
				}
				return nil
			}
			state["previous"], state["feedback"] = raw, checked.Feedback
			continue
		}
		inv := checked.Invoice
		a.doc.value, a.doc.err = inv, nil
		fields.Action = "accept"
		a.recovered = &extraction{toolResult: call, Status: "verified", Invoice: *inv, Source: a.doc.digest, Reason: fields.Reason,
			Evidence: fields, Version: inv.version()}
		if err := a.audit("extraction", "extract_invoice", struct {
			extraction
			Fields json.RawMessage `json:"fields"`
		}{*a.recovered, raw}); err != nil {
			return err
		}
		a.mu.Lock()
		defer a.mu.Unlock()
		return a.db.registerIntake(a.doc, nil)
	}
	return nil
}
