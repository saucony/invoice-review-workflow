package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func testStore(t *testing.T) *database {
	t.Helper()
	db, err := openDatabase(filepath.Join(t.TempDir(), "test.sqlite3"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.close)
	return db
}

func importFixture(t *testing.T, db *database, filename string) document {
	t.Helper()
	doc, err := db.ingest(filepath.Join("..", "data", "invoices", filename), "")
	if err != nil || doc.err != nil {
		t.Fatalf("%s could not be ingested: %v / %v", filename, err, doc.err)
	}
	return doc
}

func countRows(t *testing.T, db *database, query string, args ...any) int64 {
	t.Helper()
	rows, err := db.rows(query, args...)
	if err != nil || len(rows) != 1 {
		t.Fatalf("could not read SQLite count: %v, %v", rows, err)
	}
	return rows[0][0].(int64)
}

func TestIssuedBatch(t *testing.T) {
	db := testStore(t)
	expected := map[string]string{
		"invoice_1001.txt": "paid", "invoice_1002.txt": "rejected",
		"invoice_1003.txt": "rejected", "invoice_1004.json": "needs_review",
		"invoice_1004_revised.json": "needs_review", "invoice_1005.json": "rejected",
		"invoice_1006.csv": "paid", "invoice_1007.csv": "rejected",
		"invoice_1008.txt": "rejected", "invoice_1009.json": "rejected",
		"invoice_1010.txt": "paid", "invoice_1011.pdf": "paid",
		"invoice_1011.txt": "already_paid", "invoice_1012.pdf": "needs_review",
		"invoice_1012.txt": "needs_review", "invoice_1013.json": "rejected",
		"invoice_1013.pdf": "rejected", "invoice_1014.xml": "needs_review",
		"invoice_1015.csv": "paid", "invoice_1016.json": "rejected",
	}
	files, err := os.ReadDir("../data/invoices")
	if err != nil || len(files) != len(expected) {
		t.Fatalf("unexpected fixture list: %d, %v", len(files), err)
	}
	docs := make([]document, 0, len(files))
	for _, file := range files {
		docs = append(docs, importFixture(t, db, file.Name()))
	}
	observed := map[string]outcome{}
	for _, doc := range docs {
		result, err := db.decide(doc, rulesReviewer{}, false)
		if err != nil || result.Status != expected[doc.source] {
			t.Fatalf("%s: status %q, want %q, error %v", doc.source, result.Status, expected[doc.source], err)
		}
		observed[doc.source] = result
	}
	pdf, plain := observed["invoice_1011.pdf"], observed["invoice_1011.txt"]
	if pdf.Digest == plain.Digest || pdf.Version != plain.Version || pdf.Receipt == nil || plain.Receipt == nil || *pdf.Receipt != *plain.Receipt {
		t.Fatal("separate sources for the same invoice version should share a receipt")
	}
	original, revision := observed["invoice_1004.json"], observed["invoice_1004_revised.json"]
	if original.Version == revision.Version || original.Receipt != nil || revision.Receipt != nil {
		t.Fatal("competing registered versions must both wait for reconciliation")
	}
	if got := countRows(t, db, "SELECT count(*) FROM payments"); got != 5 {
		t.Fatalf("got %d mock receipts, want 5", got)
	}
	invalid := observed["invoice_1009.json"]
	if !slices.ContainsFunc(invalid.Findings, func(f finding) bool { return f.Code == "subtotal_mismatch" }) {
		t.Fatal("invalid negative quantities still contribute to explaining the arithmetic discrepancy")
	}
}

func TestPaymentOutcomeRollbackAndRetry(t *testing.T) {
	db := testStore(t)
	doc := importFixture(t, db, "invoice_1001.txt")
	err := db.script(`CREATE TRIGGER fail_outcome BEFORE INSERT ON outcomes WHEN new.status = 'paid'
		BEGIN SELECT RAISE(ABORT, 'simulated outcome failure'); END;`)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.decide(doc, rulesReviewer{}, false); err == nil {
		t.Fatal("expected the transaction to fail")
	}
	for _, table := range []string{"payments", "outcomes", "approvals"} {
		if got := countRows(t, db, "SELECT count(*) FROM "+table); got != 0 {
			t.Fatalf("%s retained %d rows after rollback", table, got)
		}
	}
	if got := countRows(t, db, "SELECT count(*) FROM audit WHERE stage = 'payment'"); got != 0 {
		t.Fatal("payment event escaped the rolled back transaction")
	}
	if err := db.exec("DROP TRIGGER fail_outcome"); err != nil {
		t.Fatal(err)
	}
	result, err := db.decide(doc, rulesReviewer{}, false)
	if err != nil || result.Status != "paid" {
		t.Fatalf("retry should pay once, found %q, %v", result.Status, err)
	}
	repeat := importFixture(t, db, "invoice_1001.txt")
	reused, err := db.decide(repeat, rulesReviewer{}, false)
	if err != nil || reused.Status != "already_paid" || reused.Receipt == nil || *reused.Receipt != *result.Receipt {
		t.Fatalf("retry after commit did not recover the original receipt: %s, %v", reused.Status, err)
	}
}

func TestGrokToolContractCannotOverrideStock(t *testing.T) {
	db := testStore(t)
	doc := importFixture(t, db, "invoice_1002.txt")
	call := grokItem{Type: "function_call", Name: snapshotTool, CallID: "call_test", Arguments: "{}"}
	requests := 0
	reasoner := &grokReviewer{model: "grok-test", post: func(_ context.Context, body map[string]any) (grokResponse, error) {
		requests++
		if body["store"] != false || body["parallel_tool_calls"] != false {
			t.Fatal("unexpected remote request settings")
		}
		tools := body["tools"].([]any)
		if len(tools) != 1 {
			t.Fatal("expected exactly one local tool")
		}
		lookup := tools[0].(map[string]any)
		if lookup["type"] != "function" || lookup["name"] != snapshotTool {
			t.Fatal("Grok received a tool other than the local validation snapshot")
		}
		if requests == 1 {
			return grokResponse{Model: "grok-test", Output: []grokItem{call}}, nil
		}
		items := body["input"].([]any)
		raw := `{"output":[{"type":"message","content":[{"type":"output_text","text":"{\"recommendation\":\"approve\",\"reason\":\"Model ignored the stock failure\"}"}]}]}`
		switch requests {
		case 2:
			if len(items) != 3 {
				t.Fatal("expected a matching lookup response")
			}
			toolResult := items[2].(map[string]string)
			if body["tool_choice"] != "none" || toolResult["call_id"] != call.CallID ||
				toolResult["output"] == "" {
				t.Fatal("expected a matching lookup response and no more tools")
			}
		case 3:
			if len(items) != 1 {
				t.Fatal("expected only the bounded local critique")
			}
			input := items[0].(map[string]string)
			if body["tool_choice"] != "none" ||
				!strings.Contains(input["content"], `"initial_recommendation":"approve"`) ||
				!strings.Contains(input["content"], `"code":"insufficient_stock"`) ||
				!strings.Contains(input["content"], `"code":"vp_review"`) {
				t.Fatalf("expected a single structured reconsideration with only local findings: %v", items)
			}
			raw = `{"output":[{"type":"message","content":[{"type":"output_text","text":"{\"recommendation\":\"hold\",\"reason\":\"Stock and VP approval both require review\"}"}]}]}`
		default:
			t.Fatalf("unexpected model request %d", requests)
		}
		var model grokResponse
		if err := json.Unmarshal([]byte(raw), &model); err != nil {
			t.Fatal(err)
		}
		return model, nil
	}}
	result, err := db.decide(doc, reasoner, false)
	if err != nil || reasoner.err != nil || requests != 3 || result.Status != "rejected" ||
		countRows(t, db, "SELECT count(*) FROM payments") != 0 {
		t.Fatalf("stock must veto the model: %q, requests %d, DB error %v, model error %v", result.Status, requests, err, reasoner.err)
	}
	trace, err := db.trace(result.RunID)
	if err != nil {
		t.Fatal(err)
	}
	var stages []string
	for _, event := range trace {
		if event.Stage == "approval" {
			stages = append(stages, event.Event)
		}
	}
	if !slices.Equal(stages, []string{"proposal", "critique", "grok_reconsideration", "revised_proposal"}) {
		t.Fatalf("expected the initial approval, local critique and revised advice, got %v", stages)
	}
}

func TestLiveRoutePreservesAnUnprocessedCompetingVersion(t *testing.T) {
	db := testStore(t)
	fixtures, err := fixtureManifest()
	if err != nil {
		t.Fatal(err)
	}
	app := &reviewServer{db: db, model: "grok-test", fixtures: fixtures, paths: slices.Sorted(maps.Keys(fixtures))}
	request := func() *httptest.ResponseRecorder {
		r := httptest.NewRequest(http.MethodPost, "/api/runs/grok", strings.NewReader(`{"fixture":"invoice_1004.json"}`))
		r.Header.Set("Content-Type", "application/json")
		recorder := httptest.NewRecorder()
		app.create(recorder, r)
		return recorder
	}
	if got := request(); got.Code != http.StatusServiceUnavailable {
		t.Fatalf("without a provider, got %d, want %d", got.Code, http.StatusServiceUnavailable)
	}
	failReconsideration := false
	app.post = func(_ context.Context, body map[string]any) (grokResponse, error) {
		if choice, ok := scriptedChoice(body); ok {
			args := map[string]string{"select_fields": `{"action":"accept","vendor_line":4,"total_line":16,"due_line":8,"reason":"The printed values agree"}`, "report_findings": `{"status":"hold","reason":"Disputed order"}`, "critique_decision": supportProposal, "read_inventory": `{"sku":"all"}`, snapshotTool: "{}"}
			return stubCall(choice["name"], choice["name"], args[choice["name"]]), nil
		}
		if failReconsideration && len(body["input"].([]any)) == 1 {
			return grokResponse{}, errors.New("simulated reconsideration timeout")
		}
		var proposal grokResponse
		err := json.Unmarshal([]byte(`{"output":[{"type":"message","content":[{"type":"output_text","text":"{\"recommendation\":\"approve\",\"reason\":\"Stock validation passed\"}"}]}]}`), &proposal)
		return proposal, err
	}
	reply := request()
	var result tracedOutcome
	if err := json.Unmarshal(reply.Body.Bytes(), &result); err != nil || reply.Code != http.StatusCreated {
		t.Fatalf("expected a live review outcome, got %d: %s", reply.Code, reply.Body.String())
	}
	if result.Status != "needs_review" || result.Reviewer != "grok_agents" || result.Receipt != nil {
		t.Fatalf("a model approval must not pay a disputed invoice: %#v", result)
	}
	caseView, err := db.runReview(result.RunID)
	if err != nil || len(caseView.Alternatives) != 1 || caseView.Alternatives[0].Source != "invoice_1004_revised.json" {
		t.Fatalf("expected the unprocessed revision in the case view: %#v, %v", caseView.Alternatives, err)
	}
	if caseView.Reconsideration == nil || caseView.Reconsideration.Recommendation != "approve" {
		t.Fatalf("expected the conflicting Grok advice to remain visible: %#v", caseView.Reconsideration)
	}
	failReconsideration = true
	reply = request()
	if err := json.Unmarshal(reply.Body.Bytes(), &result); err != nil || reply.Code != http.StatusCreated ||
		result.Status != "needs_review" || result.Receipt != nil {
		t.Fatalf("the disputed invoice must stay on hold after a reconsideration error: %d %s", reply.Code, reply.Body.String())
	}
	caseView, err = db.runReview(result.RunID)
	if err != nil || caseView.Proposal == nil || caseView.Proposal.Recommendation != "hold" ||
		caseView.Reconsideration == nil || caseView.Reconsideration.Error != "simulated reconsideration timeout" {
		t.Fatalf("missing initial recommendation or recorded retry failure: %#v, %v", caseView, err)
	}
	if countRows(t, db, "SELECT count(*) FROM payments") != 0 || countRows(t, db, "SELECT count(*) FROM outcomes") != 2 {
		t.Fatal("the live route must review only the selected invoice and write no payment for a disputed record")
	}
}

func TestGrokFailureHoldsCleanInvoice(t *testing.T) {
	db := testStore(t)
	doc := importFixture(t, db, "invoice_1001.txt")
	reasoner := &grokReviewer{model: "grok-test", post: func(context.Context, map[string]any) (grokResponse, error) {
		return grokResponse{}, errors.New("simulated missing response")
	}}
	result, err := db.decide(doc, reasoner, false)
	if err != nil || reasoner.err == nil || result.Status != "needs_review" ||
		countRows(t, db, "SELECT count(*) FROM payments") != 0 {
		t.Fatalf("reasoning failure should stay visible as a hold: %s, %v", result.Status, err)
	}
}

func TestVPReviewStartsAboveTenThousand(t *testing.T) {
	db := testStore(t)
	if err := db.script(`INSERT INTO suppliers VALUES ('synthetic supplier','TEST','TEST',1);
 INSERT INTO purchase_orders VALUES ('TEST','VP-0','A','USD','2027-01-01',0,0,'current','[["widgeta",1000000,1]]'),('TEST','VP-1','B','USD','2027-01-01',0,0,'current','[["widgeta",1000001,1]]');
 INSERT INTO deliveries VALUES('A','GA','{"widgeta":1}'),('B','GB','{"widgeta":1}');`); err != nil {
		t.Fatal(err)
	}
	for i, test := range []struct {
		dollars string
		status  string
		vp      bool
	}{{"10000.00", "approved", false}, {"10000.01", "needs_review", true}} {
		path := filepath.Join(t.TempDir(), "boundary.json")
		raw := fmt.Sprintf(`{"invoice_number":"VP-%d","vendor":"Synthetic supplier","due_date":"2027-01-01",
			"currency":"USD","total":%s,"line_items":[{"item":"WidgetA","quantity":1,"unit_price":%s}]}`,
			i, test.dollars, test.dollars)
		if err := os.WriteFile(path, []byte(raw), 0600); err != nil {
			t.Fatal(err)
		}
		runs, err := db.process([]string{path}, nil, rulesReviewer{}, true)
		if err != nil || len(runs) != 1 {
			t.Fatalf("could not review the %s boundary: %v", test.dollars, err)
		}
		result := runs[0]
		vp := len(result.Findings) == 1 && result.Findings[0].Code == "vp_review"
		if result.Status != test.status || vp != test.vp || (!test.vp && len(result.Findings) != 0) || result.Receipt != nil {
			t.Fatalf("unexpected disposition for %s: %s, findings %#v, receipt %v", test.dollars, result.Status, result.Findings, result.Receipt)
		}
	}
	if got := countRows(t, db, "SELECT count(*) FROM payments"); got != 0 {
		t.Fatalf("review-only boundary test recorded %d mock payments", got)
	}
}

func TestParallelLiveFiles(t *testing.T) {
	db := testStore(t)
	fixtures, err := fixtureManifest()
	if err != nil {
		t.Fatal(err)
	}
	app := &reviewServer{db: db, model: "grok-test", fixtures: fixtures,
		paths: slices.Sorted(maps.Keys(fixtures)), slots: make(chan struct{}, 3)}
	arrived, release := make(chan string, 3), make(chan struct{})
	app.post = func(_ context.Context, body map[string]any) (grokResponse, error) {
		arrived <- body["reasoning"].(map[string]string)["effort"]
		select {
		case <-release:
		case <-time.After(8 * time.Second):
		}
		return grokResponse{}, errors.New("controlled provider interruption")
	}
	submit := func(file string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(http.MethodPost, "/api/runs/grok", strings.NewReader(fmt.Sprintf("{\"fixture\":%q}", file)))
		r.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		app.create(w, r)
		return w
	}
	results := make(chan *httptest.ResponseRecorder, 2)
	files := []string{"invoice_1001.txt", "invoice_1002.txt"}
	for _, file := range files {
		go func(name string) { results <- submit(name) }(file)
	}
	defer func() {
		close(release)
		want := map[string]string{files[0]: "needs_review", files[1]: "rejected"}
		for range files {
			got := <-results
			var row tracedOutcome
			if got.Code != 201 || json.Unmarshal(got.Body.Bytes(), &row) != nil || row.Receipt != nil || row.Status != want[row.Source] {
				t.Errorf("interruption got %d for %s, status %q", got.Code, row.Source, row.Status)
			}
			delete(want, row.Source)
		}
	}()
	for range files {
		select {
		case effort := <-arrived:
			if effort != "low" {
				t.Errorf("extraction effort %q", effort)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("two independent requests never overlapped")
		}
	}
	if got := submit(files[0]); got.Code != http.StatusConflict {
		t.Errorf("duplicate got %d", got.Code)
	}
	for _, name := range []string{files[0], files[1], ""} {
		w := httptest.NewRecorder()
		app.progress(w, httptest.NewRequest(http.MethodGet, "/api/progress?fixture="+name, nil))
		var events []string
		if json.Unmarshal(w.Body.Bytes(), &events) != nil || slices.Contains(events, "document_registered") != (name != "") {
			t.Errorf("progress for %q was %s", name, w.Body.String())
		}
	}
}
