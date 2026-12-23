package main

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"sync"
	"time"
)

type document struct {
	text    []byte
	scanned bool
	runID   string
	source  string
	digest  string
	value   *invoice
	err     error
}

type outcome struct {
	Runtime       string         `json:"runtime,omitempty"`
	Recorded      string         `json:"recorded_at,omitempty"`
	Purchase      *orderEvidence `json:"purchase,omitempty"`
	RunID         string         `json:"run_id"`
	Source        string         `json:"source"`
	Digest        string         `json:"source_sha256"`
	Invoice       *invoice       `json:"invoice"`
	Status        string         `json:"status"`
	Receipt       *string        `json:"receipt"`
	Findings      []finding      `json:"findings"`
	Version       string         `json:"version,omitempty"`
	PaymentDetail string         `json:"payment_detail,omitempty"`
	Reviewer      string         `json:"reviewer,omitempty"`
}

type draft struct {
	Recommendation string               `json:"recommendation"`
	Reason         string               `json:"reason"`
	Tools          []string             `json:"tools_used,omitempty"`
	Model          string               `json:"model,omitempty"`
	Endpoint       string               `json:"endpoint,omitempty"`
	Lookup         *toolReadback        `json:"lookup,omitempty"`
	InputTokens    int64                `json:"input_tokens,omitempty"`
	OutputTokens   int64                `json:"output_tokens,omitempty"`
	Failed         bool                 `json:"failed,omitempty"`
	Reconsidered   *grokReconsideration `json:"-"`
}

type reviewer interface {
	name() string
	recommend(invoice, []finding, []finding) draft
}

type rulesReviewer struct{}

func (rulesReviewer) name() string { return "rules_baseline" }

func (rulesReviewer) recommend(_ invoice, findings, _ []finding) draft {
	if len(findings) > 0 {
		return draft{Recommendation: "hold", Reason: "Resolve the flagged evidence before releasing payment"}
	}
	return draft{Recommendation: "approve", Reason: "Invoice reconciles with the seeded inventory"}
}

func validate(in invoice, stock map[string]int64) []finding {
	result := []finding{}
	if in.Vendor == "" || in.Number == "" {
		result = append(result, finding{"missing_identity", "Vendor and invoice number are required", "block"})
	}
	if _, err := time.Parse(time.DateOnly, in.DueDate); err != nil {
		result = append(result, finding{"invalid_due_date", "Missing or ambiguous due date", "block"})
	}
	if in.Currency != "USD" {
		result = append(result, finding{"currency_review", "USD demo has no payment authority for this currency", "review"})
	}
	if len(in.Lines) == 0 || in.Total <= 0 {
		result = append(result, finding{"invalid_total", "A positive total and at least one line are required", "block"})
	}
	ordered := map[string]int64{}
	labels := map[string]string{}
	var subtotal int64
	for _, item := range in.Lines {
		key := sku(item.Name)
		amount, inBounds := item.amount()
		subtotal += amount
		if !inBounds || item.Quantity <= 0 || item.Unit < 0 || key == "" {
			result = append(result, finding{"invalid_line", "Invalid quantity, price or product on " + item.Name, "block"})
			continue
		}
		ordered[key] += item.Quantity
		labels[key] = item.Name
		if item.Reported != nil && *item.Reported != amount {
			result = append(result, finding{"line_amount_mismatch", "Quantity × unit price differs for " + item.Name, "block"})
		}
	}
	for _, key := range slices.Sorted(maps.Keys(ordered)) {
		requested := ordered[key]
		available, known := stock[key]
		switch {
		case !known:
			result = append(result, finding{"unknown_product", labels[key] + " is absent from the inventory snapshot", "block"})
		case requested > available:
			result = append(result, finding{"insufficient_stock", fmt.Sprintf("%s needs %d but the snapshot has %d", labels[key], requested, available), "block"})
		}
	}
	if in.Subtotal != nil && *in.Subtotal != subtotal {
		result = append(result, finding{"subtotal_mismatch", "Reported subtotal differs from the sum of the invoice lines", "block"})
	}
	expected := subtotal + in.Tax + in.Shipping
	if in.Total != expected || (in.Subtotal != nil && in.Total != *in.Subtotal+in.Tax+in.Shipping) {
		result = append(result, finding{"total_mismatch", fmt.Sprintf("Reported %d cents but lines, tax and shipping give %d cents", in.Total, expected), "block"})
	}
	for _, warning := range in.Warnings {
		if warning == rules.Voided {
			result = append(result, finding{"invoice_cancelled", warning, "block"})
		} else {
			result = append(result, finding{"source_uncertainty", warning, "review"})
		}
	}
	return result
}

func readInvoice(path, expectedHash string) (document, error) {
	var id [16]byte
	rand.Read(id[:])
	doc := document{runID: hex.EncodeToString(id[:]), source: filepath.Base(path)}
	raw, err := documentBytes(path)
	if err == nil {
		doc.digest = hash(raw)
		if expectedHash != "" && doc.digest != expectedHash {
			return doc, fmt.Errorf("source differs from the pinned synthetic fixture")
		}
		var value invoice
		doc.text, doc.scanned, err = extractSource(path, raw)
		if err == nil {
			value, err = parseSource(path, doc.text, doc.scanned)
		}
		if err == nil {
			doc.value = &value
		}
	}
	doc.err = err
	return doc, nil
}

func (db *database) ingest(path, expectedHash string) (document, error) {
	doc, err := readInvoice(path, expectedHash)
	if err != nil {
		return doc, err
	}
	return doc, db.registerIntake(doc, nil)
}

// Find all issued versions of this invoice before permitting a live review.
func pinnedInvoice(path string, fixtures map[string]string) (document, []document, error) {
	expectedHash := fixtures[path]
	if expectedHash == "" {
		return document{}, nil, fmt.Errorf("unknown sample in the fixture manifest")
	}
	doc, err := readInvoice(path, expectedHash)
	if err != nil || doc.value == nil {
		return doc, nil, err
	}
	related := []document{}
	names, ok := relatedFiles[filepath.Base(path)]
	if !ok {
		return doc, nil, errors.New("missing revision index")
	}
	for _, name := range names {
		other := filepath.Join(filepath.Dir(path), name)
		if fixtures[other] == "" {
			return doc, nil, errors.New("unknown revision source")
		}
		candidate, err := readInvoice(other, fixtures[other])
		if err != nil {
			return doc, nil, err
		}
		if candidate.value == nil {
			return doc, nil, errors.New("cannot exclude competing versions, check fixture parsers")
		}
		if candidate.value.key() != doc.value.key() {
			return doc, nil, errors.New("inconsistent revision index")
		}
		related = append(related, candidate)
	}
	return doc, related, nil
}

func (db *database) registerIntake(doc document, related []document) error {
	return db.transaction(func() error { return db.writeIntake(doc, related) })
}
func (db *database) writeIntake(doc document, related []document) error {
	if doc.err != nil {
		return db.audit(doc.runID, "ingestion", "parse_failed", map[string]string{
			"source": doc.source, "reason": doc.err.Error(),
		})
	}
	in := *doc.value
	if err := db.registerDocument(doc); err != nil {
		return err
	}
	for _, candidate := range related {
		if err := db.registerDocument(candidate); err != nil {
			return err
		}
	}
	return db.audit(doc.runID, "ingestion", "document_registered", map[string]string{
		"source": doc.source, "sha256": doc.digest, "invoice": in.Number, "version": in.version(),
		"format": filepath.Ext(doc.source),
	})
}

func (db *database) registerDocument(doc document) error {
	in := *doc.value
	key, version := in.key(), in.version()
	if err := db.exec("INSERT OR IGNORE INTO invoice_keys(business_key, first_version) VALUES (?, ?)", key, version); err != nil {
		return err
	}
	if err := db.exec("UPDATE invoice_keys SET disputed = 1 WHERE business_key = ? AND first_version <> ?", key, version); err != nil {
		return err
	}
	return db.exec("INSERT OR IGNORE INTO documents VALUES (?, ?, ?, ?, ?)", doc.digest, doc.source, key, version, string(mustJSON(in)))
}

func (db *database) audit(runID, stage, event string, detail any) error {
	return db.exec("INSERT INTO audit(run_id, stage, event, at, detail) VALUES (?, ?, ?, ?, ?)",
		runID, stage, event, time.Now().UTC().Format(time.RFC3339Nano), string(mustJSON(detail)))
}

type auditEvent struct {
	Stage  string          `json:"stage"`
	Event  string          `json:"event"`
	At     string          `json:"at"`
	Detail json.RawMessage `json:"detail"`
}

type tracedOutcome struct {
	ExampleAlias string `json:"example_alias,omitempty"`
	outcome
	Trace []auditEvent `json:"trace"`
}

func (db *database) process(paths []string, digests map[string]string, reasoner rulesReviewer, reviewOnly bool) ([]tracedOutcome, error) {
	var results []tracedOutcome
	err := db.stream(paths, digests, reasoner, reviewOnly, func(r tracedOutcome) error {
		results = append(results, r)
		return nil
	})
	return results, err
}

// Keep parser memory bounded. Private, unlinked staging preserves the exact
// normalized facts until the last potential revision has been registered.
type staged struct {
	ID, Source, Digest, Failure string
	Value                       *invoice
}

func parseChunk(paths []string, digests map[string]string) []document {
	docs := make([]document, len(paths))
	jobs := make(chan int)
	var wg sync.WaitGroup
	for range min(len(paths), runtime.GOMAXPROCS(0), 4) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range jobs {
				doc, err := readInvoice(paths[i], digests[paths[i]])
				if err != nil {
					doc.err = err
				}
				doc.text = nil
				docs[i] = doc
			}
		}()
	}
	for i := range paths {
		jobs <- i
	}
	close(jobs)
	wg.Wait()
	return docs
}

func (db *database) stream(paths []string, digests map[string]string, reasoner rulesReviewer, reviewOnly bool, emit func(tracedOutcome) error) error {
	spool, err := os.CreateTemp("", "acme-intake-*")
	if err != nil {
		return err
	}
	defer spool.Close()
	if err := os.Remove(spool.Name()); err != nil {
		return err
	}
	writer := bufio.NewWriter(spool)
	enc := json.NewEncoder(writer)
	for chunk := range slices.Chunk(paths, 64) {
		docs := parseChunk(chunk, digests)
		if err := db.transaction(func() error {
			for i, d := range docs {
				if pin := digests[chunk[i]]; pin != "" && pin != d.digest {
					return errors.New("sample digest mismatch")
				}
				if err := db.writeIntake(d, nil); err != nil {
					return err
				}
				record := staged{ID: d.runID, Source: d.source, Digest: d.digest, Value: d.value}
				if d.err != nil {
					record.Failure = d.err.Error()
				}
				if err := enc.Encode(record); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			return err
		}
	}
	if err := writer.Flush(); err != nil {
		return err
	}
	if _, err := spool.Seek(0, 0); err != nil {
		return err
	}
	dec := json.NewDecoder(bufio.NewReader(spool))
	for chunk := range slices.Chunk(paths, 64) {
		results := make([]tracedOutcome, 0, len(chunk))
		if err := db.transaction(func() error {
			for range chunk {
				var saved staged
				if err := dec.Decode(&saved); err != nil {
					return err
				}
				d := document{runID: saved.ID, source: saved.Source, digest: saved.Digest, value: saved.Value}
				if saved.Failure != "" {
					d.err = errors.New(saved.Failure)
				}
				result, err := db.decide(d, reasoner, reviewOnly)
				if err != nil {
					return err
				}
				trace, err := db.withTrace(result)
				if err != nil {
					return err
				}
				results = append(results, trace)
			}
			return nil
		}); err != nil {
			return err
		}
		for _, r := range results {
			if err := emit(r); err != nil {
				return err
			}
		}
	}
	return nil
}

func (db *database) withTrace(result outcome) (tracedOutcome, error) {
	events, err := db.trace(result.RunID)
	return tracedOutcome{outcome: result, Trace: events}, err
}

func (db *database) trace(runID string) ([]auditEvent, error) {
	rows, err := db.rows("SELECT stage, event, at, detail FROM audit WHERE run_id = ? ORDER BY id", runID)
	events := make([]auditEvent, 0, len(rows))
	for _, row := range rows {
		events = append(events, auditEvent{row[0].(string), row[1].(string), row[2].(string), json.RawMessage(row[3].(string))})
	}
	return events, err
}

func (db *database) stock() (map[string]int64, error) {
	rows, err := db.rows("SELECT sku, quantity FROM inventory")
	stock := make(map[string]int64, len(rows))
	for _, row := range rows {
		stock[row[0].(string)] = row[1].(int64)
	}
	return stock, err
}

func (db *database) disputed(in invoice) (bool, error) {
	rows, err := db.rows(versionQuery, in.key(), in.version(), in.Revision)
	if err != nil {
		return false, err
	}
	if len(rows) != 1 {
		return false, fmt.Errorf("invoice is missing its registered business key")
	}
	return rows[0][0].(int64) != 0, nil
}

func (db *database) decide(doc document, reasoner reviewer, reviewOnly bool) (outcome, error) {
	findings, policy, err := db.checkReview(doc)
	if err != nil {
		return outcome{}, err
	}
	if doc.value == nil {
		return db.finishReview(doc, "", findings, draft{}, reviewOnly)
	}
	proposal := reasoner.recommend(*doc.value, findings, policy)
	return db.finishReview(doc, reasoner.name(), findings, proposal, reviewOnly)
}

func (db *database) checkReview(doc document) (validation, policy []finding, err error) {
	if doc.err != nil {
		return []finding{{"parse_failed", doc.err.Error(), "review"}}, nil, nil
	}
	stock, err := db.stock()
	if err != nil {
		return nil, nil, err
	}
	in := *doc.value
	purchase, issues, err := db.matchOrder(in)
	if err != nil {
		return nil, nil, err
	}
	validation = append(validate(in, stock), issues...)
	if err := db.audit(doc.runID, "validation", "lookup_inventory", map[string]any{"purchase": purchase, "stock": stock, "demand": demand(in, stock), "findings": validation}); err != nil {
		return nil, nil, err
	}
	policy, err = db.approvalFindings(in)
	return validation, policy, err
}

func (db *database) approvalFindings(in invoice) ([]finding, error) {
	dispute, err := db.disputed(in)
	if err != nil {
		return nil, err
	}
	var findings []finding
	if dispute {
		findings = append(findings, finding{"invoice_revision", "Multiple versions or an explicit revision require reconciliation", "review"})
	}
	if in.Total > vpLimit {
		findings = append(findings, finding{"vp_review", "Amounts above $10,000 require additional review", "review"})
	}
	return findings, nil
}

func (db *database) finishReview(doc document, reasoner string, findings []finding, proposal draft, reviewOnly bool) (outcome, error) {
	result := outcome{Runtime: "Go", Recorded: time.Now().UTC().Format(time.RFC3339), RunID: doc.runID, Source: doc.source, Digest: doc.digest, Invoice: doc.value}
	if doc.err != nil {
		result.Reviewer = reasoner
		result.Status = "needs_review"
		if reasoner == "grok_agents" && !reviewOnly {
			result.Status = "rejected"
		}
		result.Findings = findings
		return result, db.save(result)
	}
	in := *doc.value
	result.Version = in.version()
	result.Reviewer = reasoner
	// Recheck the policy after a remote recommendation. Another intake may have registered a competing version.
	policy, err := db.approvalFindings(in)
	if err != nil {
		return result, err
	}
	purchase, issues, err := db.matchOrder(in)
	if err != nil {
		return result, err
	}
	result.Purchase = &purchase
	result.Findings = append([]finding{}, findings...)
	for _, item := range issues {
		if !slices.Contains(result.Findings, item) {
			result.Findings = append(result.Findings, item)
		}
	}
	if in.Total > vpLimit && reasoner == "grok_agents" {
		cleared, e := db.vpCleared(result.RunID, result.Version)
		if e != nil {
			return result, e
		}
		if cleared {
			policy = slices.DeleteFunc(policy, func(f finding) bool { return f.Code == "vp_review" })
		}
	}
	result.Findings = append(result.Findings, policy...)
	if proposal.Failed {
		result.Findings = append(result.Findings, finding{"reasoner_unavailable", proposal.Reason, "review"})
	} else if proposal.Recommendation != "approve" && len(result.Findings) == 0 {
		result.Findings = append(result.Findings, finding{"reasoner_hold", proposal.Reason, "review"})
	}
	result.Status = disposition(result.Findings)
	err = db.recordDecision(&result, reasoner, proposal, reviewOnly)
	return result, err
}

func disposition(findings []finding) string {
	for _, item := range findings {
		if item.Level == "block" {
			return "rejected"
		}
	}
	if len(findings) > 0 {
		return "needs_review"
	}
	return "approved"
}

func (db *database) recordDecision(result *outcome, reasoner string, proposal draft, reviewOnly bool) error {
	// The rules batch has already opened a transaction.
	if db.inTransaction() {
		return db.writeDecision(result, reasoner, proposal, reviewOnly)
	}
	return db.transaction(func() error { return db.writeDecision(result, reasoner, proposal, reviewOnly) })
}

func (db *database) writeDecision(result *outcome, reasoner string, proposal draft, reviewOnly bool) error {
	if result.Status == "approved" {
		stale, err := db.rows("SELECT 1 FROM superseded_input WHERE run_id=?", result.RunID)
		if err != nil {
			return err
		}
		if len(stale) > 0 {
			result.Status = "needs_review"
			result.Findings = append(result.Findings, finding{"input_replaced", "The invoice changed during review. This decision applies only to the earlier copy.", "review"})
		}
		rows, err := db.rows("SELECT 1 FROM release_basis WHERE run_id=?", result.RunID)
		if err != nil {
			return err
		}
		if len(rows) != 1 {
			result.Status = "needs_review"
			result.Findings = append(result.Findings, finding{"stock_changed", "Inventory, payee or delivery changed. Revalidate the evidence.", "review"})
		}
	}
	if result.Status == "needs_review" && reasoner == "grok_agents" && !reviewOnly && !proposal.Failed {
		result.Status = "rejected"
	}
	if err := db.audit(result.RunID, "approval", "proposal", struct {
		Reasoner string `json:"reasoner"`
		draft
	}{reasoner, proposal}); err != nil {
		return err
	}
	if err := db.audit(result.RunID, "approval", "critique", map[string]any{
		"simulated_reviewer": "acme_approval_policy", "outcome": result.Status,
		"version": result.Version, "findings": result.Findings,
	}); err != nil {
		return err
	}
	if proposal.Reconsidered != nil {
		if err := db.audit(result.RunID, "approval", "grok_reconsideration", proposal.Reconsidered); err != nil {
			return err
		}
	}
	if proposal.Recommendation == "approve" && result.Status != "approved" {
		if err := db.audit(result.RunID, "approval", "revised_proposal", draft{
			Recommendation: "hold", Reason: "Local findings prevent releasing the mock payment",
		}); err != nil {
			return err
		}
	}
	if result.Status == "approved" && !reviewOnly {
		if err := db.exec("INSERT INTO approvals VALUES (?, ?, ?, 1)", result.RunID, result.Invoice.key(), result.Version); err != nil {
			return err
		}
		if err := db.commitMockPayment(result); err != nil {
			return err
		}
	} else if result.Status == "approved" {
		result.PaymentDetail = "Review-only mode. No mock payment requested."
		rows, err := db.rows("SELECT receipt FROM payments WHERE business_key=? AND version=?", result.Invoice.key(), result.Version)
		if err != nil {
			return err
		}
		if len(rows) > 0 {
			receipt := rows[0][0].(string)
			result.Receipt = &receipt
			result.Status = "already_paid"
			result.PaymentDetail = "Found committed mock receipt"
		}
	}
	return db.save(*result)
}

func (db *database) vpCleared(id, version string) (bool, error) {
	rows, err := db.rows("SELECT 1 FROM vp_clearance WHERE run_id=? AND version=?", id, version)
	return len(rows) == 1, err
}

// Called only inside the transaction that persists the approval and outcome.
func (db *database) commitMockPayment(result *outcome) error {
	in := *result.Invoice
	key, version := in.key(), result.Version
	approval, err := db.rows("SELECT available FROM approvals WHERE run_id = ? AND business_key = ? AND version = ?", result.RunID, key, version)
	if err != nil {
		return err
	}
	dispute, err := db.disputed(in)
	if err != nil {
		return err
	}
	lookup, err := db.stock()
	if err != nil {
		return err
	}
	purchase, issues, err := db.matchOrder(in)
	if err != nil {
		return err
	}
	current := append(validate(in, lookup), issues...)
	cleared := in.Total <= vpLimit
	if !cleared {
		cleared, err = db.vpCleared(result.RunID, version)
		if err != nil {
			return err
		}
	}
	switch {
	case len(approval) != 1 || approval[0][0] != int64(1) || version != in.version():
		result.Findings = append(result.Findings, finding{"stale_approval", "No current approval for this version", "review"})
	case dispute:
		result.Findings = append(result.Findings, finding{"invoice_revision", "Evidence changed before payment", "review"})
	case !cleared:
		result.Findings = append(result.Findings, finding{"vp_review", "Amount requires additional review", "review"})
	case len(current) != 0:
		result.Findings = append(result.Findings, finding{"stock_changed", "Validation changed before payment", "review"})
	}
	if err := db.exec("UPDATE approvals SET available = 0 WHERE run_id = ?", result.RunID); err != nil {
		return err
	}
	result.Status = disposition(result.Findings)
	if result.Status != "approved" {
		result.PaymentDetail = "Mock payment withheld after rechecking the evidence"
		return db.auditPayment(*result)
	}
	rows, err := db.rows("SELECT version, receipt FROM payments WHERE business_key = ?", key)
	if err != nil {
		return err
	}
	switch {
	case len(rows) > 0 && rows[0][0] == version:
		receipt := rows[0][1].(string)
		result.Status, result.Receipt, result.PaymentDetail = "already_paid", &receipt, "Reused the committed mock receipt"
	case len(rows) > 0:
		result.Status = "needs_review"
		result.Findings = append(result.Findings, finding{"previous_payment", "A different version already has a receipt", "review"})
		result.PaymentDetail = "Reconcile the existing mock receipt before proceeding"
	default:
		receipt := "mock-" + rand.Text()
		if err := db.exec("INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?)", key, version, in.Total, in.Currency, receipt, time.Now().UTC().Format(time.RFC3339Nano)); err != nil {
			return err
		}
		if purchase.Receiving != "" {
			if err := db.exec("INSERT INTO allocations VALUES (?,?,?)", purchase.Receiving, key, receipt); err != nil {
				return err
			}
		}
		result.Status, result.Receipt, result.PaymentDetail = "paid", &receipt, "Committed one mock payment"
	}
	return db.auditPayment(*result)
}

func (db *database) auditPayment(result outcome) error {
	return db.audit(result.RunID, "payment", "commit_result", map[string]any{
		"status": result.Status, "receipt": result.Receipt, "version": result.Version, "detail": result.PaymentDetail,
	})
}

func (db *database) save(result outcome) error {
	return db.exec("INSERT INTO outcomes(run_id, source, status, detail) VALUES (?, ?, ?, ?)",
		result.RunID, result.Source, result.Status, string(mustJSON(result)))
}
