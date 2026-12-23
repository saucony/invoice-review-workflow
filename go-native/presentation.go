package main

import (
	"encoding/json"
	"fmt"
	"path/filepath"
	"strings"
)

type stepView struct {
	Title, Label, Text, CallID, ResultID, Tool, Model string
	Input, Output, Elapsed                            int64
}

func describe(name string) string {
	switch name {
	case "grok_agents":
		return "Grok · LangGraph"
	case "grok_approval_reviewer":
		return "Grok · VP only"
	case "portable_simulation":
		return "Portable simulation"
	case "langgraph_simulation":
		return "Graph simulation"
	case "rules_baseline", "offline_policy_simulation": // Older saved runs use the second identifier.
		return "Local rules"
	}
	return "Local intake"
}

func nextAction(v caseReview) string {
	o := v.outcome
	if o.Status == "rejected" && o.Reviewer == "grok_agents" {
		return "Automatic review ended without payment. The findings below explain why."
	}
	if o.Receipt != nil {
		return "The receipt belongs to this version. A new review rechecks the evidence and cannot pay it twice."
	}
	if len(o.Findings) == 0 {
		return "Review complete. Run again with mock payment enabled to issue a receipt."
	}
	switch o.Findings[0].Code {
	case "delivery_mismatch":
		return "Ask Receiving to confirm the delivered units. Compare the three quantities below, then review again."
	case "missing_delivery":
		return "Ask Receiving for the goods receipt before another review."
	case "order_reference":
		return "Confirm the purchase order with Procurement before reviewing again."
	case "order_disputed":
		return "Ask Procurement to confirm which version applies. Compare the source amounts below."
	case "order_lines":
		return "Compare quantities and unit prices with the purchase order. Ask Procurement to resolve the difference."
	case "insufficient_stock":
		return "Ask receiving to confirm stock and quantity. Revalidate before release."
	case "unknown_product":
		return "Match the unrecognized item to a verified inventory entry."
	case "invoice_revision", "previous_payment":
		return "Confirm the effective version with the issuer. Keep both copies on file."
	case "vp_review":
		return "Route the amount to an additional approver."
	case "reasoner_unavailable":
		return "Check provider or graph availability, then retry this invoice."
	case "currency_review":
		return "Confirm the settlement currency with accounts payable."
	case "invalid_due_date":
		return "Request a dated copy from the issuer."
	}
	return "Check the flagged source fields with the issuer. Revalidate after confirmation."
}

func (v caseReview) Corroboration() *line {
	if v.Change == nil || v.Invoice == nil {
		return nil
	}
	total, err := cents(v.Change.After)
	if err != nil {
		return nil
	}
	var match *line
	for i, item := range v.Invoice.Lines {
		if amount, ok := item.amount(); ok && amount == total {
			if match != nil {
				return nil
			}
			match = &v.Invoice.Lines[i]
		}
	}
	return match
}

func (v caseReview) Delayed() bool {
	for _, f := range v.Findings {
		if f.Code == "reasoner_unavailable" && strings.Contains(f.Detail, "429") {
			return true
		}
	}
	return false
}

func (v *caseReview) summarize() {
	for _, event := range v.Trace {
		var t toolResult
		_ = json.Unmarshal(event.Detail, &t)
		item := stepView{CallID: t.ID, ResultID: t.ResultID, Tool: t.Tool, Model: t.Model, Input: t.Input, Output: t.Output, Elapsed: t.Elapsed}
		switch event.Event {
		case "layout_check":
			var s struct{ Unambiguous, Identified float64 }
			if json.Unmarshal(event.Detail, &s) != nil {
				continue
			}
			item.Title, item.Label = "Source completeness", "Jev estimates"
			item.Text = fmt.Sprintf("Single total %.0f%% · Identified items %.0f%%", s.Unambiguous*100, s.Identified*100)
		case "map_layout", "total_rechecked", "vp_scrutiny", "challenge_resolved", "recovery_interrupted":
			var r struct {
				Reason, Status, Quote, Labels string
				Dismissed                     bool
			}
			if json.Unmarshal(event.Detail, &r) != nil {
				continue
			}
			item.Title, item.Label, item.Text = eventLabels[event.Event], r.Status, r.Reason
			if r.Labels != "" && r.Labels != "{}" {
				item.Text += " " + r.Labels
			}
			if event.Event == "challenge_resolved" {
				item.Label = "Upheld"
				if r.Dismissed {
					item.Label = "Dismissed"
				}
				item.Text += " “" + r.Quote + "”"
			}
		case "source_challenge":
			var s signals
			if json.Unmarshal(event.Detail, &s) != nil || s.Cancelled == nil || s.Redirect == nil {
				continue
			}
			item.Title = "Independent source check"
			item.Label = "Jev estimates"
			item.Text = fmt.Sprintf("Cancellation or settlement %.0f%% · Destination change %.0f%%", *s.Cancelled*100, *s.Redirect*100)
		case "challenge_routed":
			var r grokRecommendation
			_ = json.Unmarshal(event.Detail, &r)
			item.Title, item.Label, item.Text = "Disagreement", r.Recommendation, r.Reason
		case "semantic_checks":
			var s signals
			if json.Unmarshal(event.Detail, &s) != nil {
				continue
			}
			item.Title = "Source screening"
			item.Text = fmt.Sprintf("Total supported %.0f%% · Payment pressure %.0f%%", s.Supported*100, s.Pressure*100)
			if s.Correction != nil {
				item.Text += fmt.Sprintf(" · Repair supported %.0f%%", *s.Correction*100)
			}
			item.Label = "Jev estimates"
		case "select_fields", "extract_invoice":
			var e extraction
			if json.Unmarshal(event.Detail, &e) != nil {
				continue
			}
			item.Title, item.Label, item.Text = "Field extraction", e.Status, e.Reason
			if e.Change != nil {
				v.Change = e.Change
			}
			if e.Evidence.Vendor > 0 {
				item.Text += fmt.Sprintf(" Vendor L%d · Total L%d · Due L%d", e.Evidence.Vendor, e.Evidence.Total, e.Evidence.Due)
			}
		case "critique_decision":
			var review struct{ Reason, Verdict string }
			if json.Unmarshal(event.Detail, &review) != nil {
				continue
			}
			item.Title, item.Label, item.Text = eventLabels[event.Event], review.Verdict, review.Reason
		case "analyst_requested":
			var follow grokRecommendation
			_ = json.Unmarshal(event.Detail, &follow)
			item.Title, item.Label, item.Text = "Analyst follow-up", "Recheck", follow.Reason
		case "read_inventory", "read_purchase_order", "read_receipts", "read_source":
			var read struct {
				Args struct {
					SKU, Scope string
					Number     string `json:"invoice_number"`
					First      int    `json:"start_line"`
					Last       int    `json:"end_line"`
				} `json:"arguments"`
				Result struct {
					Receipt, PO, Status string
					Versions            int
					Stock               []stockLine
				}
			}
			_ = json.Unmarshal(event.Detail, &read)
			item.Title, item.Label = eventLabels[event.Event], "SQLite"
			switch event.Event {
			case "read_source":
				item.Label = "Document"
				item.Text = fmt.Sprintf("Inspected original lines %d–%d.", read.Args.First, read.Args.Last)
			case "read_receipts":
				receipt := read.Result.Receipt
				if receipt == "" {
					receipt = "No earlier receipt"
				}
				item.Text = fmt.Sprintf("%s · %s · Versions on file %d", read.Args.Number, receipt, read.Result.Versions)
			case "read_purchase_order":
				item.Text = fmt.Sprintf("%s · %s %s", read.Args.Scope, read.Result.PO, read.Result.Status)
			default:
				item.Text = "Read the available units for the invoice items."
				if read.Args.SKU != "" {
					item.Text = fmt.Sprintf("%s · Products checked %d", read.Args.SKU, len(read.Result.Stock))
				}
			}
		case "report_findings":
			var report assessment
			if json.Unmarshal(event.Detail, &report) != nil {
				continue
			}
			item.Title, item.Label, item.Text = "Exception review", report.Status, report.Reason
			v.Stock = report.Stock
		case "rate_limited":
			item.Title, item.Label, item.Text = "Rate limit", "retry", "Waited before retrying a rejected provider request."
		case snapshotTool:
			var recorded struct{ Decision grokRecommendation }
			if json.Unmarshal(event.Detail, &recorded) == nil && recorded.Decision.Recommendation != "" {
				item.Title, item.Label, item.Text = "VP recommendation", recorded.Decision.Recommendation, recorded.Decision.Reason
				break
			}
			if v.Proposal == nil {
				continue
			}
			item.Title, item.Label, item.Text = "VP recommendation", v.Proposal.Recommendation, v.Proposal.Reason
		case "proposal":
			if v.Reviewer == "grok_agents" || v.Reviewer == "langgraph_simulation" || v.Proposal == nil {
				continue
			}
			item.Title, item.Label, item.Text = "Recommendation", v.Proposal.Recommendation, v.Proposal.Reason
			item.Input, item.Output = v.Proposal.InputTokens, v.Proposal.OutputTokens
			if v.Proposal.Lookup != nil {
				item.CallID = v.Proposal.Lookup.RequestedCallID
				item.ResultID = v.Proposal.Lookup.ReturnedCallID
			}
		case "grok_reconsideration":
			if v.Reconsideration == nil {
				continue
			}
			item.Title, item.Label, item.Text = "VP reconsideration", v.Reconsideration.Recommendation, v.Reconsideration.Reason+v.Reconsideration.Error
		case "stopped":
			item.Title, item.Label = "Workflow stopped", "hold"
			if v.Proposal != nil {
				item.Text = v.Proposal.Reason
			}
		case "critique":
			item.Title, item.Label = "Policy check", "local"
			item.Text = "Checked the version, validation findings and $10,000 approval limit."
		case "commit_result":
			item.Title, item.Label, item.Text = "Mock payment", statusLabels[v.Status], v.PaymentDetail
		default:
			continue
		}
		v.Steps = append(v.Steps, item)
	}
}

func (app *reviewServer) source(view caseReview) []string {
	for _, path := range app.paths {
		if app.fixtures[path] != view.Digest || filepath.Base(path) != view.Source {
			continue
		}
		d, err := readInvoice(path, view.Digest)
		if err == nil && len(d.text) > 0 {
			return strings.Split(strings.TrimRight(string(d.text), "\n"), "\n")
		}
	}
	app.mu.Lock()
	rows, err := app.db.rows("SELECT CAST(content AS TEXT) FROM incoming_invoices WHERE digest=? AND filename=? LIMIT 1", view.Digest, view.Source)
	app.mu.Unlock()
	if err == nil && len(rows) == 1 {
		raw := []byte(rows[0][0].(string))
		if hash(raw) == view.Digest {
			if text, _, e := extractSource(view.Source, raw); e == nil && len(text) > 0 {
				return strings.Split(strings.TrimRight(string(text), "\n"), "\n")
			}
		}
	}
	return nil
}
