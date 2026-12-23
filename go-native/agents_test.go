package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func stubCall(name, id, args string) grokResponse {
	return grokResponse{Model: "grok-test", Output: []grokItem{{Type: "function_call", Name: name, CallID: id, Arguments: args}}}
}

func TestAgentEvidenceAndReplays(t *testing.T) {
	db := testStore(t)
	var count, reads, repairs int
	var prev *string
	post := func(_ context.Context, p map[string]any) (grokResponse, error) {
		count++
		if p["store"] != false || p["parallel_tool_calls"] != false || len(p["tools"].([]any)) < 1 {
			t.Fatal("unexpected provider access")
		}
		tool, ok := p["tools"].([]any)[0].(map[string]any)
		if !ok || tool["type"] != "function" {
			t.Fatal("a hosted tool was offered to the provider")
		}
		choice, ok := scriptedChoice(p)
		if !ok {
			var r grokResponse
			if !strings.Contains(string(mustJSON(p["input"])), "report_findings") && len(p["input"].([]any)) == 3 {
				t.Fatal("missing validation report")
			}
			err := json.Unmarshal([]byte(`{"output":[{"type":"message","content":[{"type":"output_text","text":"{\"recommendation\":\"approve\",\"reason\":\"check complete\"}"}]}]}`), &r)
			return r, err
		}
		name := choice["name"]
		args := "{}"
		switch name {
		case "select_fields":
			repairs++
			line := 14
			if repairs == 1 {
				line = 99
			}
			args = fmt.Sprintf(`{"action":"accept","reason":"fields match","vendor_line":3,"due_line":6,"total_line":%d}`, line)
		case "critique_decision":
			args = supportProposal
		case "read_inventory":
			args = `{"sku":"all"}`
			reads++
		case "report_findings":
			input := p["input"].([]any)
			if len(input) != 3 || input[1].(map[string]string)["call_id"] != input[2].(map[string]string)["call_id"] || !strings.Contains(input[2].(map[string]string)["output"], "available") {
				t.Fatal("missing SQLite readback")
			}
			args = `{"status":"clear","reason":"stock matches"}`
		case snapshotTool:
		default:
			t.Fatal("unscoped tool", name)
		}
		return stubCall(name, fmt.Sprint("c", count), args), nil
	}
	for index, want := range []string{"paid", "already_paid", "rejected"} {
		if index == 2 {
			if err := db.exec("UPDATE inventory SET quantity=1 WHERE sku='widgeta'"); err != nil {
				t.Fatal(err)
			}
		}
		if index == 1 {
			path := filepath.Join(t.TempDir(), "additional.txt")
			body, err := os.ReadFile("../data/invoices/invoice_1001.txt")
			if err != nil {
				t.Fatal(err)
			}
			if err = os.WriteFile(path, append(body, []byte("\nPurchase order: PO-41")...), 0600); err != nil {
				t.Fatal(err)
			}
			fresh := agentRun{db: db, mu: &sync.Mutex{}, post: post, model: "grok-test"}
			got, err := runInvoiceCLI(db, path, &fresh, false)
			if err != nil || got.Status != want || prev == nil || got.Receipt == nil || *got.Receipt != *prev {
				t.Fatal("new file failed to reuse the receipt", got.Status, err)
			}
			continue
		}
		run := agentRun{db: db, mu: &sync.Mutex{}, doc: importFixture(t, db, "invoice_1001.txt"), post: post, model: "grok-test"}
		got, f, e := run.run(context.Background(), false)
		if f != nil || e != nil || got.Status != want {
			t.Fatal(got.Status, want, f, e)
		}
		if index == 0 {
			prev = got.Receipt
		}
		if index == 2 && (got.Receipt != nil || run.validation.Stock[0].Available == nil || *run.validation.Stock[0].Available != 1) {
			t.Fatal("missed changed evidence")
		}
	}
	if countRows(t, db, "select count(*) from payments") != 1 || reads != 4 || repairs != 4 {
		t.Fatal("unbounded or missing retries", reads, repairs)
	}
}

func TestFailedProviderAndUnconfirmedChange(t *testing.T) {
	for _, path := range []string{"scripted", "jev", "grok", "bad graph"} {
		db := testStore(t)
		a := agentRun{db: db, mu: &sync.Mutex{}, doc: importFixture(t, db, "invoice_1012.txt")}
		switch path {
		case "jev":
			a.jev = func(context.Context, map[string]any) (signals, error) {
				return signals{}, errors.New("Jev unavailable")
			}
		case "grok":
			a.post = func(context.Context, map[string]any) (grokResponse, error) {
				return grokResponse{}, errors.New("Grok unavailable")
			}
		case "bad graph":
			t.Setenv("INVOICE_PYTHON", "/no/such/python")
		}
		got, f, err := a.run(context.Background(), true)
		if err != nil || got.Receipt != nil || countRows(t, db, "select count(*) from approvals") != 0 {
			t.Fatal(err)
		}
		if path == "scripted" {
			if f != nil || got.Status != "approved" || a.extraction.Change == nil || a.extraction.Change.After != "$3,500.00" {
				t.Fatal("repair failed", f, got.Status)
			}
		} else if f == nil || got.Status != "needs_review" {
			t.Fatal("failure did not close", f)
		}
	}
}
func TestVariableInputAndCredentialBoundary(t *testing.T) {
	raw, err := os.ReadFile("../data/invoices/invoice_1001.txt")
	if err != nil {
		t.Fatal(err)
	}
	for before, after := range map[string]string{"Vendor:": "Supplier:", "Total Amount:": "Balance payable:", "Items:": "Currency: CAD\nItems:", "Payment Terms:": "Corrected total: $5,100.00\nPayment Terms:"} {
		in, e := parseText(strings.Replace(string(raw), before, after, 1))
		if e != nil || in.Vendor == "" || in.Total != 500000 || (before == "Items:" && in.Currency != "CAD") || (before == "Payment Terms:" && len(in.Warnings) == 0) {
			t.Fatal(before, e)
		}
	}
	path := t.TempDir() + "/fake"
	if err := os.WriteFile(path, []byte("fixture-value"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SAMPLE_KEY", "")
	t.Setenv("SAMPLE_KEY_FILE", path)
	if _, err := credential("SAMPLE_KEY"); err != nil {
		t.Fatal(err)
	}
	if os.Chmod(path, 0644) != nil {
		t.Fatal("chmod")
	}
	if _, err := credential("SAMPLE_KEY"); err == nil {
		t.Fatal("accepted public file")
	}
}

func TestPrivateFileErrorsAreRedacted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "private-example")
	t.Setenv("XAI_API_KEY", "")
	t.Setenv("XAI_API_KEY_FILE", path)
	for _, bad := range []string{"bad-fixture-\xff", strings.Repeat("X", 4097), "bad-fixture-\x00", "bad-fixture-\nsecond"} {
		if err := os.WriteFile(path, []byte(bad), 0600); err != nil {
			t.Fatal("write synthetic fixture")
		}
		_, err := credential("XAI_API_KEY")
		if err == nil || strings.Contains(err.Error(), path) || strings.Contains(err.Error(), "bad-fixture") {
			t.Fatal("invalid file accepted or included in the error")
		}
	}
	if err := os.WriteFile(path, []byte("local-fixture"), 0600); err != nil {
		t.Fatal("write synthetic fixture")
	}
	t.Setenv("XAI_API_KEY", "conflict")
	if _, err := credential("XAI_API_KEY"); err == nil {
		t.Fatal("accepted two credential sources")
	}
	t.Setenv("XAI_API_KEY", "")
	if err := os.Symlink(path, path+".link"); err != nil {
		t.Fatal("create test link")
	}
	t.Setenv("XAI_API_KEY_FILE", path+".link")
	if _, err := credential("XAI_API_KEY"); err == nil {
		t.Fatal("accepted a linked file")
	}
}

// Test transport for the new analyst menu. Requests are still validated by the host.
func scriptedChoice(p map[string]any) (map[string]string, bool) {
	if p["tool_choice"] != "required" {
		choice, ok := p["tool_choice"].(map[string]string)
		return choice, ok
	}
	tools := p["tools"].([]any)
	name := tools[0].(map[string]any)["name"].(string)
	for _, item := range tools {
		if item.(map[string]any)["name"] == "report_findings" {
			name = "report_findings"
		}
	}
	return map[string]string{"name": name}, true
}

const supportProposal = `{"verdict":"concur","reason":"The proposal follows the evidence","focus":"none"}`
