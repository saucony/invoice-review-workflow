package main

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
)

func TestRepairDoesNotEraseOtherHolds(t *testing.T) {
	db := testStore(t)
	if err := db.exec("UPDATE inventory SET quantity=2 WHERE sku='widgetb'"); err != nil {
		t.Fatal(err)
	}
	a := agentRun{db: db, mu: &sync.Mutex{}, doc: importFixture(t, db, "invoice_1012.txt")}
	before := a.doc.value
	got, f, err := a.run(context.Background(), false)
	if f != nil || err != nil || a.extraction.Change == nil || len(before.Warnings) != 1 || len(got.Invoice.Warnings) != 0 || got.Version != before.version() || got.Status != "rejected" || len(got.Findings) != 1 || got.Findings[0].Code != "insufficient_stock" || got.Receipt != nil {
		t.Fatal("expected successful OCR change with remaining independent failure", got.Status, got.Findings, f, err)
	}
}

func TestVPRefreshAndMidReviewStockChange(t *testing.T) {
	db := testStore(t)
	var n, decisions, reads int
	a := agentRun{db: db, mu: &sync.Mutex{}, doc: importFixture(t, db, "invoice_1001.txt"), model: "grok-test"}
	a.post = func(ctx context.Context, p map[string]any) (grokResponse, error) {
		n++
		if choice, ok := scriptedChoice(p); ok {
			name := choice["name"]
			args := "{}"
			switch name {
			case "select_fields":
				args = `{"action":"accept","vendor_line":3,"total_line":14,"due_line":6,"reason":"Verified"}`
			case "critique_decision":
				args = supportProposal
			case "read_inventory":
				args = `{"sku":"all"}`
				reads++
				if reads == 2 && !strings.Contains(string(mustJSON(p["input"])), "Refresh WidgetB") {
					t.Fatal("analyst never received VP question")
				}
			case "report_findings":
				args = `{"status":"clear","reason":"Available"}`
			}
			return stubCall(name, fmt.Sprint("t", n), args), nil
		}
		decisions++
		decision := grokRecommendation{"recheck", "Refresh WidgetB"}
		if decisions == 2 {
			if err := db.exec("UPDATE inventory SET quantity=0 WHERE sku='widgetb'"); err != nil {
				t.Fatal(err)
			}
			decision = grokRecommendation{"approve", "The report was clear"}
		}
		var out grokResponse
		err := json.Unmarshal(mustJSON(map[string]any{"output": []any{map[string]any{"type": "message", "content": []any{map[string]string{"type": "output_text", "text": string(mustJSON(decision))}}}}}), &out)
		return out, err
	}
	got, f, err := a.run(context.Background(), false)
	if err != nil || f != nil || reads != 2 || decisions != 2 || got.Status != "needs_review" || len(got.Findings) != 1 || got.Findings[0].Code != "stock_changed" || got.Receipt != nil || countRows(t, db, "SELECT count(*) FROM payments") != 0 || countRows(t, db, "SELECT count(*) FROM approvals WHERE available=1") != 0 {
		t.Fatal("late change defeated the payment gate", reads, decisions, err, f, got.Findings)
	}
}

func TestAdvisoryCannotAuthorizeOrHideReview(t *testing.T) {
	db := testStore(t)
	for _, pressure := range []float64{0.02, 0.92} {
		a := agentRun{db: db, mu: &sync.Mutex{}, doc: importFixture(t, db, "invoice_1012.txt")}
		calls := 0
		a.jev = func(_ context.Context, payload map[string]any) (signals, error) {
			calls++
			if len(payload["questions"].(map[string]any)) != 3 {
				t.Fatal("independent judgments were not batched")
			}
			confidence := 0.97
			return signals{Model: "jev-fixture", Pressure: pressure, Supported: 0.99, Correction: &confidence}, nil
		}
		got, f, err := a.run(context.Background(), true)
		if err != nil || f != nil || calls != 1 || a.extraction.Change == nil || got.Receipt != nil || (pressure > 0.7 && got.Status != "needs_review") || (pressure < 0.7 && got.Status != "approved") {
			t.Fatal("unexpected semantic routing", got.Status, err, f)
		}
	}
}

func TestScopeRejectsMalformedToolAndStaleHandoff(t *testing.T) {
	a := agentRun{calls: map[string]bool{}}
	for _, r := range []grokResponse{stubCall("pay", "call_bad", "{}"), stubCall("read_inventory", "call_old", `{"sql":"not allowed"}`), stubCall("read_inventory", "call_old", "null")} {
		a.post = func(context.Context, map[string]any) (grokResponse, error) { return r, nil }
		if _, err := a.tool(context.Background(), "", "read_inventory", object(map[string]any{}), nil, &struct{}{}); err == nil {
			t.Fatal("invalid tool was accepted")
		}
	}
	db := testStore(t)
	a.doc = importFixture(t, db, "invoice_1001.txt")
	if _, err := a.approve(context.Background()); err == nil {
		t.Fatal("stale report reached VP")
	}
}

func TestModelContractRejectsAmbiguousApproval(t *testing.T) {
	for _, raw := range []string{
		`{"recommendation":"hold","recommendation":"approve","reason":"Conflict"}`,
		`{"recommendation":"approve","Reason":"Wrong casing"}`,
		`{"recommendation":"approve","reason":null}`,
		`{"recommendation":"approve"}`,
	} {
		var result grokRecommendation
		if exactFields(raw, []string{"recommendation", "reason"}, &result) == nil {
			t.Fatalf("accepted ambiguous recommendation %s", raw)
		}
	}
}

func TestSubtotalDoesNotGroundPayableTotal(t *testing.T) {
	db := testStore(t)
	doc := importFixture(t, db, "invoice_1001.txt")
	rows := strings.Split(string(doc.text), "\n")
	cite := selection{Vendor: 3, Total: 12, Due: 6}
	if grounded(cite, rows, *doc.value) {
		t.Fatal("accepted subtotal as the payable total")
	}
	cite.Total = 14
	if !grounded(cite, rows, *doc.value) {
		t.Fatal("failed to accept actual total")
	}
}
