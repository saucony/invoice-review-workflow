package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
)

// Exercise the real provider protocol, graph worker, checker and native ledger.
// Only provider replies are substituted. Each turn checks the offered menu.
type scriptedTurn struct {
	name     string
	args     any
	evidence string
}

func runTurns(t *testing.T, db *database, file string, turns []scriptedTurn) tracedOutcome {
	t.Helper()
	n := 0
	a := agentRun{model: "test", db: db, mu: &sync.Mutex{}}
	a.post = func(_ context.Context, p map[string]any) (grokResponse, error) {
		if n >= len(turns) {
			return grokResponse{}, fmt.Errorf("extra turn %d", n)
		}
		turn := turns[n]
		n++
		if turn.evidence != "" && !strings.Contains(string(mustJSON(p["input"])), turn.evidence) {
			return grokResponse{}, fmt.Errorf("turn %d missing evidence %s", n, turn.evidence)
		}
		if turn.name == "decision" {
			var out grokResponse
			err := json.Unmarshal(mustJSON(map[string]any{"output": []any{map[string]any{"type": "message", "content": []any{
				map[string]string{"type": "output_text", "text": string(mustJSON(turn.args))}}}}}), &out)
			return out, err
		}
		offered := p["tools"].([]any)
		for _, tool := range offered {
			if tool.(map[string]any)["name"] == turn.name {
				return stubCall(turn.name, fmt.Sprintf("choice-%d", n), string(mustJSON(turn.args))), nil
			}
		}
		return grokResponse{}, fmt.Errorf("turn %d did not offer %s", n, turn.name)
	}
	row, err := runInvoiceCLI(db, "../examples/"+file, &a, false)
	if err != nil || n != len(turns) {
		t.Fatalf("turn %d of %d: %v, status %s, findings %v", n, len(turns), err, row.Status, row.Findings)
	}
	return row
}

func TestCriticInvestigatesEarlierReceipt(t *testing.T) {
	raw, err := os.ReadFile("../docs/traces/python-9182.json")
	if err != nil {
		t.Fatal(err)
	}
	var capture struct {
		Trace []struct {
			Event  string
			Detail struct{ Fields json.RawMessage }
		}
	}
	if err := json.Unmarshal(raw, &capture); err != nil {
		t.Fatal(err)
	}
	var fields json.RawMessage
	for _, e := range capture.Trace {
		if e.Event == "extract_invoice" {
			fields = e.Detail.Fields
		}
	}
	if fields == nil {
		t.Fatal("missing real extraction")
	}
	db := testStore(t)
	read := scriptedTurn{"read_inventory", map[string]string{"sku": "WidgetA"}, ""}
	report := scriptedTurn{"report_findings", map[string]string{"status": "clear", "reason": "Stock matches"}, "available"}
	snapshot := scriptedTurn{snapshotTool, struct{}{}, ""}
	ok := scriptedTurn{"decision", grokRecommendation{"approve", "Evidence reconciles"}, "report_findings"}
	critique := scriptedTurn{"critique_decision", json.RawMessage(supportProposal), "proposal"}
	first := []scriptedTurn{{"extract_invoice", fields, "Willow Equipment"}, read, report, snapshot, ok}
	paid := runTurns(t, db, "distill.txt", append(first, critique))
	if paid.Status != "paid" || paid.Receipt == nil {
		t.Fatal("expected first receipt")
	}
	question := "Check the original receipt for this version"
	challenge := scriptedTurn{"critique_decision", map[string]string{"verdict": "recheck", "focus": "receipts", "reason": question}, ""}
	check := scriptedTurn{"read_receipts", map[string]string{"invoice_number": "INV-9182"}, question}
	read.evidence = *paid.Receipt
	ok.evidence = question
	replay := runTurns(t, db, "distill.txt", append(first, challenge, check, read, report, snapshot, ok, critique))
	if replay.Status != "already_paid" || replay.Receipt == nil || *replay.Receipt != *paid.Receipt || countRows(t, db, "SELECT count(*) FROM payments") != 1 {
		t.Fatal("did not reuse the original receipt", replay.Status)
	}
}

func TestVPObjectionSurvivesThreshold(t *testing.T) {
	db := testStore(t)
	concern := "Investigate the pending version"
	turns := []scriptedTurn{
		{"select_fields", selection{"accept", 3, 9, 4, "Source matches"}, ""},
		{"read_inventory", map[string]string{"sku": "all"}, ""},
		{"report_findings", map[string]string{"status": "clear", "reason": "Demand is covered"}, "gadgetx"},
		{snapshotTool, struct{}{}, ""},
		{"decision", grokRecommendation{"hold", concern}, "vp_review"},
		{"critique_decision", json.RawMessage(supportProposal), concern},
	}
	row := runTurns(t, db, "equipment.json", turns)
	if row.Receipt != nil || row.Status != "needs_review" || countRows(t, db, "SELECT count(*) FROM audit WHERE event='vp_scrutiny'") != 0 ||
		countRows(t, db, "SELECT count(*) FROM audit WHERE event='proposal' AND detail LIKE '%Investigate the pending version%'") != 1 {
		t.Fatal("VP's hold was superseded by the threshold")
	}
}
