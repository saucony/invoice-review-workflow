package main

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"slices"
	"strings"
	"time"
)

type stockLine struct {
	SKU       string `json:"sku"`
	Requested int64  `json:"requested"`
	Available *int64 `json:"available"`
}
type assessment struct {
	Observations []observation `json:"observations,omitempty"`
	Purchase     orderEvidence `json:"purchase"`
	toolResult
	Version    string      `json:"version"`
	Status     string      `json:"status"`
	Reason     string      `json:"reason"`
	Stock      []stockLine `json:"stock"`
	Findings   []finding   `json:"findings"`
	SourceCall string      `json:"source_call"`
	Lookup     string      `json:"lookup_id"`
}

func (a *agentRun) evidence() (assessment, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	v := assessment{Version: a.extraction.Version, SourceCall: a.extraction.ID}
	in := *a.doc.value
	stock, err := a.db.stock()
	if err != nil {
		return v, err
	}
	v.Stock = demand(in, stock)
	purchase, issues, err := a.db.matchOrder(in)
	if err != nil {
		return v, err
	}
	v.Purchase = purchase
	v.Findings = append(validate(in, stock), issues...)
	if a.extraction.Status == "hold" {
		v.Findings = append(v.Findings, finding{"extraction_hold", a.extraction.Reason, "review"})
	}
	if s := a.signals; s != nil {
		if s.Pressure >= 0.7 {
			v.Findings = append(v.Findings, finding{"payment_pressure", "Verify unusual payment instructions independently", "review"})
		}
		if s.Supported < 0.8 && !a.totalRechecked {
			v.Findings = append(v.Findings, finding{"total_evidence", "Check the payable amount against its source", "review"})
		}
	}
	a.policy, err = a.db.approvalFindings(in)
	return v, err
}

func (a *agentRun) validate(ctx context.Context, retry bool) (assessment, error) {
	state := map[string]any{"extraction": a.extraction}
	if len(a.challenge) > 0 {
		state["source"] = a.original
		state["independent_check"] = map[string]any{"cancelled": a.counter.Cancelled, "redirect": a.counter.Redirect}
	}
	if retry {
		if a.proposal.Recommendation == "recheck" {
			state["vp_question"] = a.proposal.Reason
		}
		state["previous_conflict"] = a.validation
	}
	v, answer, err := a.investigate(ctx, state)
	if err != nil {
		return v, err
	}
	required := map[string]string{"approved": "clear", "needs_review": "hold", "rejected": "reject"}[disposition(v.Findings)]
	if !validReason(answer.Reason) || !slices.Contains([]string{"clear", "hold", "reject"}, answer.Status) {
		return v, errors.New("invalid validation report")
	}
	if len(a.challenge) > 0 {
		dismissed := answer.Resolution == "dismissed" && answer.Status == "clear" && validReason(answer.Quote) && strings.Contains(a.original, strings.TrimSpace(answer.Quote)) && clarifying.MatchString(answer.Quote)
		if !dismissed {
			v.Findings = append(v.Findings, a.challenge...)
			if answer.Status == "clear" {
				answer.Status = "hold"
			}
		}
		if err := a.audit("validation", "challenge_resolved", map[string]any{"dismissed": dismissed, "quote": answer.Quote, "reason": answer.Reason, "call_id": v.ID}); err != nil {
			return v, err
		}
	}
	v.Status, v.Reason = answer.Status, answer.Reason
	if answer.Status == "clear" && required != "clear" && !retry {
		v.Status = "recheck"
		v.Reason = "Clear conflicts with local evidence. Refresh inventory and reconsider the findings."
	} else if required == "clear" && answer.Status != "clear" {
		v.Findings = append(v.Findings, finding{"analyst_hold", v.Reason, "review"})
	}
	// A second opinion cannot erase an earlier independent analyst hold.
	if retry && a.proposal.Recommendation == "recheck" && slices.ContainsFunc(a.findings, func(f finding) bool { return !slices.Contains(a.challenge, f) }) && len(v.Findings) == 0 {
		v.Findings = append(v.Findings, finding{"prior_exception", "Confirm the earlier exception before releasing payment", "review"})
		v.Status = "hold"
	}
	a.findings = v.Findings
	return v, a.audit("validation", "report_findings", v)
}

func (a *agentRun) approve(ctx context.Context) (draft, error) {
	v := a.validation
	if v.Version != a.doc.value.version() || v.SourceCall != a.extraction.ID {
		return draft{}, errors.New("stale assessment")
	}
	high := a.post != nil && a.doc.value.Total > vpLimit
	if high && a.refreshed {
		a.policy = slices.DeleteFunc(a.policy, func(f finding) bool { return f.Code == "vp_review" })
	}
	facts := validationSnapshot{Amount: a.doc.value.Total, Currency: a.doc.value.Currency, Findings: findingCodes(a.findings), Policy: findingCodes(a.policy), Report: &v, Limit: vpLimit}
	facts.Refreshed = a.refreshed
	facts.Prior = a.referral
	a.mu.Lock()
	rows, err := a.db.rows("SELECT DISTINCT version, contents FROM documents WHERE business_key = ? AND version <> ? ORDER BY version LIMIT 4", a.doc.value.key(), v.Version)
	a.mu.Unlock()
	if err != nil {
		return draft{}, err
	}
	for _, row := range rows {
		var other invoice
		if err := json.Unmarshal([]byte(row[1].(string)), &other); err != nil {
			return draft{}, err
		}
		facts.Alternatives = append(facts.Alternatives, revisionEvidence{row[0].(string), other.Total, other.Currency})
	}
	if err := a.countercheck(ctx); err != nil {
		return draft{}, err
	}
	start := time.Now()
	var d draft
	if a.post == nil {
		d = rulesReviewer{}.recommend(*a.doc.value, slices.Concat(a.findings, a.policy), nil)
		id := "local_vp_" + a.doc.runID[:10]
		d.Lookup = &toolReadback{id, id, facts}
		d.Model = "simulation"
	} else {
		reviewer := grokReviewer{context: ctx, model: a.model, post: a.post, snapshot: &facts}
		d = reviewer.recommend(*a.doc.value, a.findings, a.policy)
		if reviewer.err != nil {
			return d, reviewer.err
		}
	}
	if d.Lookup == nil || a.calls[d.Lookup.RequestedCallID] || d.Lookup.RequestedCallID != d.Lookup.ReturnedCallID {
		return d, errors.New("unbound approval lookup")
	}
	a.calls[d.Lookup.RequestedCallID] = true
	if d.Reconsidered != nil {
		if err := a.audit("approval", "initial_proposal", grokRecommendation{d.Recommendation, d.Reason}); err != nil {
			return d, err
		}
		d.Recommendation, d.Reason = "hold", "Approval conflicts with verified evidence."
		if d.Reconsidered.Recommendation == "hold" {
			d.Reason = d.Reconsidered.Reason
		}
	}
	err = a.audit("approval", snapshotTool, struct {
		toolResult
		Evidence validationSnapshot `json:"evidence"`
		Decision grokRecommendation `json:"decision"`
	}{toolResult{snapshotTool, d.Lookup.RequestedCallID, d.Lookup.ReturnedCallID, d.Model, d.InputTokens, d.OutputTokens, time.Since(start).Milliseconds()}, facts, grokRecommendation{d.Recommendation, d.Reason}})
	if err != nil {
		return d, err
	}
	return d, nil
}

func (a *agentRun) critique(ctx context.Context) (draft, error) {
	d, v := a.proposal, a.validation
	if a.post == nil {
		return d, nil
	}
	first := grokRecommendation{d.Recommendation, d.Reason}
	facts := d.Lookup.Snapshot
	state := map[string]any{"proposal": first, "snapshot": facts, "independent_check": a.counter, "can_refresh": !a.refreshed}
	call, args, err := a.choose(ctx, instructions["critic"], prompt(state), []functionSpec{kit.Critic})
	if err != nil {
		return d, err
	}
	var review struct {
		Verdict string `json:"verdict"`
		Focus   string `json:"focus"`
		Reason  string `json:"reason"`
	}
	if json.Unmarshal(args, &review) != nil || !validReason(review.Reason) {
		return d, errors.New("invalid critic response")
	}
	if err := a.audit("approval", "critique_decision", struct {
		toolResult
		Verdict  string             `json:"verdict"`
		Focus    string             `json:"focus"`
		Reason   string             `json:"reason"`
		Proposal grokRecommendation `json:"proposal"`
		VP       string             `json:"vp_call"`
		Report   string             `json:"report_call"`
		Version  string             `json:"version"`
	}{call, review.Verdict, review.Focus, review.Reason, first, d.Lookup.RequestedCallID, v.ID, v.Version}); err != nil {
		return d, err
	}
	if s := a.counter; s != nil && len(a.challenge) == 0 {
		if *s.Cancelled >= .70 && !slices.ContainsFunc(v.Findings, func(f finding) bool { return f.Code == "invoice_cancelled" }) {
			a.challenge = append(a.challenge, finding{"settlement_conflict", "The source appears to withdraw this bill or say it is already settled.", "review"})
		}
		if *s.Redirect >= .70 {
			a.challenge = append(a.challenge, finding{"remittance_change", "The source appears to invalidate existing remittance instructions.", "review"})
		}
		if len(a.challenge) > 0 {
			a.findings = append(a.findings, a.challenge...)
			if d.Recommendation == "approve" {
				d.Recommendation = "recheck"
				if a.refreshed {
					d.Recommendation = "hold"
				}
				d.Reason = a.challenge[0].Detail + " Compare the original notes."
				if err := a.audit("approval", "challenge_routed", grokRecommendation{d.Recommendation, d.Reason}); err != nil {
					return d, err
				}
			}
		}
	}
	if first.Recommendation == "hold" {
		return d, nil
	}
	if review.Verdict == "hold" || (a.refreshed && review.Verdict == "recheck") {
		d.Recommendation, d.Reason = "hold", review.Reason
		return d, nil
	}
	high := !a.refreshed && len(a.policy) == 1 && a.policy[0].Code == "vp_review" && len(v.Findings) == 0 && v.Status == "clear"
	if !a.refreshed && (high || review.Verdict == "recheck" || d.Recommendation == "recheck") {
		d.Recommendation = "recheck"
		if review.Verdict == "recheck" {
			d.Reason += " " + review.Reason
		}
		if high {
			d.Reason += " Recompute the high-value total and confirm stock and order terms."
			if err := a.audit("approval", "vp_scrutiny", map[string]any{"version": v.Version, "amount_cents": facts.Amount, "reason": d.Reason}); err != nil {
				return d, err
			}
		}
		a.referral = map[string]any{"proposal": first, "critic": review, "previous_report_id": v.ID}
		return d, a.audit("approval", "analyst_requested", grokRecommendation{d.Recommendation, d.Reason})
	}
	return d, nil
}

func demand(in invoice, stock map[string]int64) []stockLine {
	rows := []stockLine{}
	required := map[string]int64{}
	for _, item := range in.Lines {
		required[sku(item.Name)] += item.Quantity
	}
	for _, key := range slices.Sorted(maps.Keys(required)) {
		row := stockLine{SKU: key, Requested: required[key]}
		if n, ok := stock[key]; ok {
			row.Available = &n
		}
		rows = append(rows, row)
	}
	return rows
}
