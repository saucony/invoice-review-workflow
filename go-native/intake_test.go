package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestAdaptiveAgentReviews(t *testing.T) {
	const clarification = "Only the duplicate copy was cancelled. The original remains payable."
	cases := []struct {
		name, note, extra, mapping, status string
		amount                             float64
		checks, extractions                int
		challenge                          bool
	}{
		{"invoice at limit", "", "", "", "paid", 10000, 1, 1, false},
		{"invoice above limit", "", "", "", "paid", 10000.01, 2, 1, false},
		{"dismiss with quotation", clarification, "", "", "paid", 250, 2, 1, true},
		{"quotation absent", "Settled yesterday.", "", "", "needs_review", 250, 2, 1, true},
		{"unfamiliar metadata", "", "office", "metadata", "paid", 250, 1, 1, false},
		{"duplicate total", "", "balance_due", "total", "needs_review", 250, 0, 0, false},
		{"independent amount reread", "Bank details unchanged.", "", "", "paid", 250, 1, 2, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			db := testStore(t)
			payload := map[string]any{"invoice_number": "INV-8855", "vendor": "A new supplier", "currency": "USD", "due_date": "2027-01-30", "total": tc.amount,
				"line_items": []any{map[string]any{"item": "WidgetA", "quantity": 1, "unit_price": tc.amount}}, "notes": tc.note}
			if tc.extra != "" {
				payload[tc.extra] = "Office"
			}
			path := filepath.Join(t.TempDir(), "incoming.json")
			if err := os.WriteFile(path, mustJSON(payload), 0600); err != nil {
				t.Fatal(err)
			}
			low, high := 0.01, 0.98
			a := agentRun{db: db, mu: &sync.Mutex{}, model: "grok-test"}
			a.jev = func(ctx context.Context, p map[string]any) (signals, error) {
				s := signals{Model: "jev-test", Supported: high, Identified: &high, Unambiguous: &high, Cancelled: &low, Redirect: &low}
				if tc.challenge {
					s.Cancelled = &high
				}
				if tc.extractions == 2 {
					s.Supported = low
				}
				return s, nil
			}
			n, reads, attempts := 0, 0, 0
			a.post = func(ctx context.Context, p map[string]any) (grokResponse, error) {
				n++
				if choice, ok := scriptedChoice(p); ok {
					args := map[string]any{}
					name := choice["name"]
					switch name {
					case "map_layout":
						args = map[string]any{"action": "map", "labels": string(mustJSON(map[string]string{tc.extra: tc.mapping})), "reason": "Map extra field"}
					case "select_fields":
						attempts++
						if attempts == 1 && strings.Contains(string(mustJSON(p["input"])), "total_supported") {
							t.Fatal("anchored first pass")
						}
						args = map[string]any{"action": "accept", "vendor_line": 1, "due_line": 1, "total_line": 1, "reason": "Exact fields"}
					case "critique_decision":
						return stubCall(name, fmt.Sprintf("check%d", n), supportProposal), nil
					case "read_inventory":
						args = map[string]any{"sku": "all"}
						reads++
					case "report_findings":
						args = map[string]any{"status": "clear", "reason": "Stock passed"}
						if tc.challenge && reads > 1 {
							args["resolution"] = "dismissed"
							args["quote"] = clarification
						}
					}
					return stubCall(name, fmt.Sprintf("check%d", n), string(mustJSON(args))), nil
				}
				verdict := "approve"
				if tc.amount > 10000 && reads == 1 {
					verdict = "recheck"
				}
				d := grokRecommendation{verdict, "Verify the terms and units"}
				var out grokResponse
				err := json.Unmarshal(mustJSON(map[string]any{"output": []any{map[string]any{"type": "message", "content": []any{map[string]string{"type": "output_text", "text": string(mustJSON(d))}}}}}), &out)
				return out, err
			}
			got, err := runInvoiceCLI(db, path, &a, false)
			if err != nil || reads != tc.checks || attempts != tc.extractions || got.Status != tc.status || (got.Receipt != nil) != (tc.status == "paid") {
				t.Fatalf("decision=%s lookups=%d selections=%d findings=%v err=%v", got.Status, reads, attempts, got.Findings, err)
			}
			if countRows(t, db, "SELECT count(*) FROM approvals WHERE available=1") != 0 {
				t.Fatal("approval left open")
			}
			if tc.challenge && countRows(t, db, "SELECT count(*) FROM audit WHERE event='challenge_resolved'") != 1 {
				t.Fatal("missing disagreement trail")
			}
		})
	}
}
