package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"
)

// These strict function contracts are also loaded by the Python host.
//
//go:embed toolkit.json
var kitBytes []byte

type functionSpec struct {
	Type        string         `json:"type"`
	Name        string         `json:"name"`
	Description string         `json:"description"`
	Strict      bool           `json:"strict"`
	Parameters  map[string]any `json:"parameters"`
}

var kit struct {
	Effort           map[string]string
	Reads            []functionSpec
	Document, Critic functionSpec
}

func init() {
	if json.Unmarshal(kitBytes, &kit) != nil || len(kit.Reads) == 0 {
		panic("invalid agent tool contracts")
	}
}

var semantic = regexp.MustCompile(`(?i)\b(bank\w*|wire|settle\w*|remit\w*|cancel\w*|beneficiary|void\w*|redirect\w*|instead|paid|ignore|urgent\w*|destination|transfer|account|withdraw\w*|supersed\w*|duplicate|payment instructions|do not pay|bypass)\b`)
var clarifying = regexp.MustCompile(`(?i)unchanged|no change|same|original|duplicate|copy|another|different invoice|remains payable`)
var priorPayment = regexp.MustCompile(`(?i)\b(?:paid|earlier|duplicate|copy|receipt|supersedes?)\b`)
var orderCue = regexp.MustCompile(`(?i)\b(?:PO[- ]?\d+|purchase order)\b`)

func (a *agentRun) choose(ctx context.Context, system string, input []any, choices []functionSpec) (toolResult, json.RawMessage, error) {
	var call toolResult
	start := time.Now()
	offered := make([]any, len(choices))
	for i, t := range choices {
		offered[i] = map[string]any{"type": "function", "name": t.Name, "description": t.Description, "parameters": t.Parameters, "strict": true}
	}
	task := "investigate"
	if len(choices) == 1 && (choices[0].Name == kit.Critic.Name || choices[0].Name == kit.Document.Name) {
		task = choices[0].Name
	}
	r, err := a.post(ctx, map[string]any{"model": a.model, "instructions": system, "input": input,
		"store": false, "parallel_tool_calls": false, "max_output_tokens": 2600, "reasoning": map[string]string{"effort": kit.Effort[task]},
		"tools": offered, "tool_choice": "required"})
	if err != nil {
		return call, nil, err
	}
	if r.Usage.ServerSideTools != 0 {
		return call, nil, errors.New("unexpected hosted tool")
	}
	var args json.RawMessage
	for _, item := range r.Output {
		if item.Type == "reasoning" || item.Type == "message" {
			continue
		}
		i := slices.IndexFunc(choices, func(t functionSpec) bool { return t.Name == item.Name })
		if i < 0 || item.Type != "function_call" || call.ID != "" || !callIDPattern.MatchString(item.CallID) || a.calls[item.CallID] {
			return call, nil, errors.New("unexpected, repeated or unscoped tool request")
		}
		call = toolResult{item.Name, item.CallID, item.CallID, r.Model, r.Usage.Input, r.Usage.Output, time.Since(start).Milliseconds()}
		args = json.RawMessage(item.Arguments)
		if item.Name != "extract_invoice" { // Nested documents go through the shared strict source verifier.
			var fields []string
			var values map[string]any
			params := choices[i].Parameters
			if json.Unmarshal(mustJSON(params["required"]), &fields) != nil || exactFields(item.Arguments, fields, &values) != nil {
				return call, nil, errors.New("invalid function parameters")
			}
			for key, field := range params["properties"].(map[string]any) {
				var spec map[string]any
				if json.Unmarshal(mustJSON(field), &spec) != nil {
					return call, nil, errors.New("invalid tool schema")
				}
				if spec["type"] == "integer" {
					n, ok := values[key].(float64)
					if !ok || n != float64(int(n)) {
						return call, nil, errors.New("non-integer source position")
					}
				} else {
					value, ok := values[key].(string)
					if !ok || len(value) > 500 {
						return call, nil, errors.New("invalid text argument")
					}
					if enums, ok := spec["enum"]; ok {
						var names []string
						if json.Unmarshal(mustJSON(enums), &names) != nil || !slices.Contains(names, value) {
							return call, nil, errors.New("unknown tool option")
						}
					}
				}
			}
		}
	}
	if call.ID == "" {
		return call, nil, errors.New("missing evidence request")
	}
	a.calls[call.ID] = true
	return call, args, nil
}

type observation struct {
	Tool   string          `json:"tool"`
	CallID string          `json:"call_id"`
	Args   json.RawMessage `json:"arguments"`
	Result any             `json:"result"`
}
type reportAnswer struct {
	Status     string `json:"status"`
	Reason     string `json:"reason"`
	Resolution string `json:"resolution"`
	Quote      string `json:"quote"`
}

func (a *agentRun) readOther(tool string, raw json.RawMessage) (map[string]any, error) {
	var args struct {
		Number string `json:"invoice_number"`
		Scope  string `json:"scope"`
		First  int    `json:"start_line"`
		Last   int    `json:"end_line"`
	}
	if err := json.Unmarshal(raw, &args); err != nil {
		return nil, err
	}
	inv := *a.doc.value
	switch tool {
	case "read_source":
		rows := strings.Split(a.original, "\n")
		if args.First < 1 || args.Last < args.First || args.Last > len(rows) {
			return nil, errors.New("invalid source range")
		}
		lines := []string{}
		for i := args.First; i <= args.Last; i++ {
			lines = append(lines, fmt.Sprintf("%d | %s", i, rows[i-1]))
		}
		return map[string]any{"passage": lines}, nil
	case "read_purchase_order":
		a.mu.Lock()
		defer a.mu.Unlock()
		order, _, err := a.db.matchOrder(inv)
		if err != nil {
			return nil, err
		}
		result := map[string]any{"supplier_id": order.Supplier, "po": order.PO, "status": order.Status}
		if args.Scope != "terms" {
			result["receiving_id"] = order.Receiving
			result["received"] = order.Received
		}
		if args.Scope != "delivery" {
			result["ordered"] = order.Ordered
		}
		return result, nil
	case "read_receipts":
		if invoiceNumber(args.Number) != invoiceNumber(inv.Number) {
			return nil, errors.New("invoice outside review")
		}
		a.mu.Lock()
		defer a.mu.Unlock()
		rows, err := a.db.rows("SELECT version,receipt,amount_cents FROM payments WHERE business_key=?", inv.key())
		if err != nil {
			return nil, err
		}
		versions, err := a.db.rows("SELECT count(DISTINCT version) FROM documents WHERE business_key=?", inv.key())
		if err != nil {
			return nil, err
		}
		result := map[string]any{"versions": versions[0][0], "same_version": false, "receipt": nil, "paid_cents": nil}
		if len(rows) == 1 {
			result["receipt"] = rows[0][1]
			result["paid_cents"] = rows[0][2]
			result["same_version"] = rows[0][0] == inv.version()
		}
		return result, nil
	}
	return nil, errors.New("unknown evidence tool")
}

func (a *agentRun) investigate(ctx context.Context, state map[string]any) (assessment, reportAnswer, error) {
	var v assessment
	var answer reportAnswer
	var err error
	index := map[string][]int{}
	rows := strings.Split(a.original, "\n")
	for label, expr := range map[string]*regexp.Regexp{"prior_payment": priorPayment, "payment_details": semantic, "order": orderCue} {
		index[label] = []int{}
		for i, s := range rows {
			if expr.MatchString(s) {
				index[label] = append(index[label], i+1)
			}
		}
	}
	state["source_index"] = index
	state["source_lines"] = len(rows)
	input := prompt(state)
	system := instructions["investigate"]
	fields := map[string]any{"status": enum("clear", "hold", "reject"), "reason": sentence}
	keys := []string{"status", "reason"}
	if len(a.challenge) > 0 {
		fields["resolution"] = enum("dismissed", "unresolved")
		fields["quote"] = sentence
		keys = append(keys, "resolution", "quote")
		system += " " + instructions["challenge"]
	}
	finish := functionSpec{"function", "report_findings", "Close this investigation with a supported status and a specific reason.", true, object(fields, keys...)}
	notes := []observation{}
	for turn := 0; turn < 6; turn++ {
		tools := slices.Clone(kit.Reads)
		if v.Lookup != "" {
			tools = append(tools, finish)
		}
		if turn == 5 {
			if v.Lookup == "" {
				break
			}
			tools = []functionSpec{finish}
		}
		var call toolResult
		var args json.RawMessage
		if a.post != nil {
			call, args, err = a.choose(ctx, system, input, tools)
		} else if v.Lookup == "" {
			call, err = a.tool(ctx, system, "read_inventory", nil, input, nil)
			args = json.RawMessage(`{"sku":"all"}`)
		} else {
			call, err = a.tool(ctx, system, finish.Name, nil, input, nil)
			answer.Status = map[string]string{"approved": "clear", "needs_review": "hold", "rejected": "reject"}[disposition(v.Findings)]
			answer.Reason = "Quantities and amounts reconcile."
			if len(v.Findings) > 0 {
				answer.Reason = v.Findings[0].Detail
			}
		}
		if err != nil {
			return v, answer, err
		}
		if call.Tool == "report_findings" {
			if a.post != nil && json.Unmarshal(args, &answer) != nil {
				return v, answer, errors.New("invalid report")
			}
			v.toolResult = call
			v.Observations = notes
			return v, answer, nil
		}
		var result map[string]any
		var evidence map[string]any
		if call.Tool == "read_inventory" {
			var q struct {
				SKU string `json:"sku"`
			}
			if json.Unmarshal(args, &q) != nil {
				return v, answer, errors.New("invalid inventory query")
			}
			v, err = a.evidence()
			if err != nil {
				return v, answer, err
			}
			v.Lookup = call.ID
			evidence = map[string]any{"purchase": v.Purchase, "stock": v.Stock, "findings": v.Findings, "version": v.Version}
			selected := []stockLine{}
			for _, s := range v.Stock {
				if key := sku(q.SKU); key == "all" || key == s.SKU {
					selected = append(selected, s)
				}
			}
			if sku(q.SKU) != "all" && len(selected) == 0 {
				return v, answer, errors.New("product outside invoice")
			}
			result = map[string]any{"stock": selected}
		} else {
			result, err = a.readOther(call.Tool, args)
			if err != nil {
				return v, answer, err
			}
		}
		offered := []string{}
		for _, t := range tools {
			offered = append(offered, t.Name)
		}
		if err := a.audit("validation", call.Tool, struct {
			toolResult
			Args     json.RawMessage `json:"arguments"`
			Result   any             `json:"result"`
			Version  string          `json:"version"`
			Offered  []string        `json:"offered"`
			Evidence any             `json:"evidence,omitempty"`
		}{call, args, result, a.extraction.Version, offered, evidence}); err != nil {
			return v, answer, err
		}
		input = append(input, map[string]string{"type": "function_call", "name": call.Tool, "call_id": call.ID, "arguments": string(args)},
			map[string]string{"type": "function_call_output", "call_id": call.ID, "output": string(mustJSON(result))})
		if call.Tool == "read_source" {
			result = map[string]any{"lines_read": len(result["passage"].([]string))}
		}
		notes = append(notes, observation{call.Tool, call.ID, args, result})
	}
	return v, answer, errors.New("investigation ended without inventory evidence")
}
