package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
)

//go:embed roles.json
var roles []byte
var instructions map[string]string

func init() {
	if json.Unmarshal(roles, &instructions) != nil || instructions["extract"] == "" || instructions["validate"] == "" || instructions["approve"] == "" {
		panic("missing role instructions")
	}
}

type toolResult struct {
	Tool     string `json:"tool"`
	ID       string `json:"call_id"`
	ResultID string `json:"result_id"`
	Model    string `json:"model"`
	Input    int64  `json:"input_tokens"`
	Output   int64  `json:"output_tokens"`
	Elapsed  int64  `json:"elapsed_ms"`
}

func enum(values ...string) any { return map[string]any{"type": "string", "enum": values} }

var sentence = map[string]string{"type": "string"}
var rowID = map[string]string{"type": "integer"}

func object(properties map[string]any, required ...string) map[string]any {
	if required == nil {
		required = []string{}
	}
	return map[string]any{"type": "object", "properties": properties, "required": required, "additionalProperties": false}
}

// A flat model response must supply every field exactly once. Decoding
// directly into a Go struct accepts duplicate and case-folded field names.
func exactFields(raw string, required []string, target any) error {
	invalid := errors.New("invalid function arguments")
	dec := json.NewDecoder(strings.NewReader(raw))
	if token, err := dec.Token(); err != nil || token != json.Delim('{') {
		return invalid
	}
	remaining := make(map[string]bool, len(required))
	for _, key := range required {
		remaining[key] = true
	}
	for dec.More() {
		key, err := dec.Token()
		name, ok := key.(string)
		if err != nil || !ok || !remaining[name] {
			return invalid
		}
		delete(remaining, name)
		token, err := dec.Token()
		if err != nil || token == nil {
			return invalid
		}
		if _, nested := token.(json.Delim); nested {
			return invalid
		}
	}
	if len(remaining) != 0 || json.Unmarshal([]byte(raw), target) != nil {
		return invalid
	}
	return nil
}

func prompt(value any) []any {
	return []any{map[string]string{"role": "user", "content": string(mustJSON(value))}}
}
func (a *agentRun) tool(ctx context.Context, system, name string, args map[string]any, input []any, target any) (toolResult, error) {
	start := time.Now()
	t := toolResult{Tool: name}
	if a.post == nil {
		t.Model = "simulation"
		t.ID = fmt.Sprintf("local_%s_%d", a.doc.runID[:10], len(a.calls)+1)
		t.ResultID = t.ID
		a.calls[t.ID] = true
		return t, nil
	}
	reply, err := a.post(ctx, map[string]any{
		"model": a.model, "instructions": system, "input": input, "store": false, "parallel_tool_calls": false,
		"max_output_tokens": 1100, "reasoning": map[string]string{"effort": kit.Effort[name]},
		"tools":       []any{map[string]any{"type": "function", "name": name, "strict": true, "parameters": args}},
		"tool_choice": map[string]string{"type": "function", "name": name},
	})
	if err != nil {
		return t, err
	}
	if reply.Usage.ServerSideTools != 0 {
		return t, errors.New("unexpected provider tool")
	}
	t.Model = reply.Model
	t.Input, t.Output, t.Elapsed = reply.Usage.Input, reply.Usage.Output, time.Since(start).Milliseconds()
	for _, v := range reply.Output {
		if v.Type == "reasoning" || v.Type == "message" {
			continue
		}
		if v.Type != "function_call" || v.Name != name || t.ID != "" || !callIDPattern.MatchString(v.CallID) || a.calls[v.CallID] {
			return t, errors.New("unexpected or repeated tool call")
		}
		if err := exactFields(v.Arguments, args["required"].([]string), target); err != nil {
			return t, err
		}
		t.ID = v.CallID
	}
	if t.ID == "" {
		return t, errors.New("missing required function call")
	}
	a.calls[t.ID] = true
	t.ResultID = t.ID
	return t, nil
}

func validReason(s string) bool { return strings.TrimSpace(s) != "" && len(s) <= 500 }

type patch struct {
	Line   int    `json:"line"`
	Before string `json:"before"`
	After  string `json:"after"`
}

// Construct the only writable candidate from a line's own quantity and unit
// price. Never apply a replacement to a vendor, a date or another amount.
func correction(d document) *patch {
	if d.scanned || len(d.value.Warnings) != 1 || !strings.HasPrefix(d.value.Warnings[0], "Possible OCR") {
		return nil
	}
	for i, s := range strings.Split(string(d.text), "\n") {
		m := textLines[2].FindStringSubmatch(s)
		if m == nil || !strings.Contains(strings.ToUpper(m[4]), "O") {
			continue
		}
		after := strings.ReplaceAll(strings.ToUpper(m[4]), "O", "0")
		item, err := makeLine(m[1], m[2], m[3], after)
		amount, ok := item.amount()
		if err == nil && ok && amount > 0 && item.Reported != nil && *item.Reported == amount && strings.Count(s, m[4]) == 1 {
			return &patch{i + 1, m[4], after}
		}
	}
	return nil
}

type selection struct {
	Action string `json:"action"`
	Vendor int    `json:"vendor_line"`
	Total  int    `json:"total_line"`
	Due    int    `json:"due_line"`
	Reason string `json:"reason"`
}

type extraction struct {
	toolResult
	Status   string    `json:"status"`
	Reason   string    `json:"reason"`
	Invoice  invoice   `json:"invoice"`
	Version  string    `json:"version"`
	Source   string    `json:"sha256"`
	Evidence selection `json:"selection"`
	Change   *patch    `json:"change,omitempty"`
}

func (a *agentRun) extract(ctx context.Context, retry bool) (extraction, error) {
	d := a.doc
	in := *d.value
	ex := extraction{Invoice: in, Version: in.version(), Source: d.digest}
	if len(d.text) > 16000 {
		return ex, errors.New("source exceeds model input limit")
	}
	fix := correction(d)
	if !retry {
		if err := a.screen(ctx, fix); err != nil {
			return ex, err
		}
	}
	if a.recovered != nil && !retry {
		checked := *a.recovered
		if a.signals != nil && a.signals.Supported < .8 {
			checked.Status, checked.Reason = "repair", "Recheck the total on the original line after the independent objection."
		}
		return checked, nil
	}
	rows := strings.Split(string(d.text), "\n")
	numbered := make([]string, len(rows))
	for i, s := range rows {
		numbered[i] = fmt.Sprintf("%d | %s", i+1, s)
	}
	state := map[string]any{"source": numbered, "candidate": in, "allowed_change": fix}
	if retry {
		state["screen"] = a.signals
		state["feedback"] = a.extraction.Reason
		state["previous_selection"] = a.extraction.Evidence
		state["last_attempt"] = true
	}
	sel := selection{}
	if a.post == nil {
		sel = selection{Action: "accept", Reason: "Local parser supplied the invoice fields."}
		if fix != nil {
			sel.Action = "correct"
			sel.Reason = "Replacing the letter O with zero reconciles the line amount with quantity and price."
		}
	}
	spec := object(map[string]any{"action": enum("accept", "correct", "inspect", "hold"), "vendor_line": rowID, "total_line": rowID, "due_line": rowID, "reason": sentence}, "action", "vendor_line", "total_line", "due_line", "reason")
	system := instructions["extract"]
	tool, err := a.tool(ctx, system, "select_fields", spec, prompt(state), &sel)
	if err != nil {
		return ex, err
	}
	ex.toolResult = tool
	ex.Evidence = sel
	ex.Reason = sel.Reason
	ex.Status = "verified"
	feedback := ""
	switch {
	case sel.Action == "inspect" && validReason(sel.Reason):
		feedback = "Inspect again using the numbered source. " + sel.Reason
	case !validReason(sel.Reason) || (sel.Action != "hold" && sel.Action != "correct" && sel.Action != "accept"):
		feedback = "Supply a valid extraction decision and a short reason."
	case sel.Action == "hold":
		ex.Status = "hold"
	case a.recovered != nil && (sel.Vendor != a.recovered.Evidence.Vendor || sel.Total != a.recovered.Evidence.Total || sel.Due != a.recovered.Evidence.Due):
		feedback = "The second reading changed the source references."
	case a.post != nil && a.recovered == nil && !grounded(sel, rows, in):
		feedback = "Re-read the numbered lines. Cite the exact vendor, final total and due date, or hold if missing."
	case !retry && a.signals != nil && a.signals.Supported < .8:
		feedback = "The independent total check disagrees. Inspect the final amount, excluding tax and subtotals as separate candidates."
	case sel.Action == "correct" && fix == nil:
		feedback = "No supported correction is available. Accept the source as-is or hold."
	case fix != nil && !retry && (sel.Action != "correct" || a.signals == nil || a.signals.Correction == nil || *a.signals.Correction < 0.95):
		feedback = fmt.Sprintf("Re-read line %d. Its quantity times price matches %s. Confirm the proposed glyph repair or hold.", fix.Line, fix.After)
	case sel.Action == "correct":
		rows[fix.Line-1] = strings.Replace(rows[fix.Line-1], fix.Before, fix.After, 1)
		amended, e := parseSource(d.source, []byte(strings.Join(rows, "\n")), d.scanned)
		if e != nil || amended.key() != in.key() || amended.version() != in.version() || len(amended.Warnings) > 0 {
			feedback = "The amended copy did not reconcile. Keep the original."
		} else {
			ex.Status, ex.Change, ex.Invoice = "corrected", fix, amended
			a.doc.value = &amended
		}
	}
	if retry && feedback == "" && (ex.Status == "corrected" || ex.Status == "verified") && a.signals != nil && a.signals.Supported < .8 {
		a.totalRechecked = true
		if err := a.audit("extraction", "total_rechecked", map[string]any{"line": sel.Total, "total_cents": in.Total, "reason": ex.Reason, "call_id": tool.ID}); err != nil {
			return ex, err
		}
	}
	if feedback != "" {
		ex.Status, ex.Reason = "repair", feedback
		if retry {
			ex.Status = "hold"
		}
	}
	return ex, a.audit("extraction", "select_fields", ex)
}

var payableLabel = regexp.MustCompile(`(?i)\b(?:total|amt|amount +due|amount +payable|balance +payable)\b`)
var amountTokens = regexp.MustCompile(`-?\d+(?:\.\d{1,2})?`)
var dateTokens = regexp.MustCompile(`(?i)\b(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|\d{1,2}-[a-z]{3}-\d{4}|[a-z]+ \d{1,2}, \d{4})\b`)

func grounded(sel selection, rows []string, in invoice) bool {
	line := func(i int) string {
		if i <= 0 || i > len(rows) {
			return ""
		}
		return strings.ToLower(rows[i-1])
	}
	v := line(sel.Vendor)
	due := line(sel.Due)
	total := strings.ReplaceAll(line(sel.Total), ",", "")
	if v == "" || due == "" || !payableLabel.MatchString(total) || in.Vendor == "" || !strings.Contains(v, strings.ToLower(in.Vendor)) {
		return false
	}
	ok := false
	for _, raw := range amountTokens.FindAllString(total, -1) {
		if n, e := cents(raw); e == nil && n == in.Total {
			ok = true
		}
	}
	for _, raw := range dateTokens.FindAllString(due, -1) {
		if ok && dueDate(raw) == in.DueDate {
			return true
		}
	}
	return false
}
