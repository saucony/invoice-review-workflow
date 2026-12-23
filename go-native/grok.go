package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

const snapshotTool = "get_validation_snapshot"
const grokEndpoint = "https://api.grok.com/v1/responses"
const defaultGrokModel = "grok-4.7"

var callIDPattern = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,160}$`)

type grokResponse struct {
	retryAfter time.Duration
	wait       time.Duration
	httpStatus int
	Status     string     `json:"status"`
	Model      string     `json:"model"`
	Output     []grokItem `json:"output"`
	Usage      struct {
		Input           int64 `json:"input_tokens"`
		Output          int64 `json:"output_tokens"`
		ServerSideTools int64 `json:"num_server_side_tools_used"`
	} `json:"usage"`
}

type grokItem struct {
	Type      string `json:"type"`
	Name      string `json:"name"`
	CallID    string `json:"call_id"`
	Arguments string `json:"arguments"`
	Content   []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	} `json:"content"`
}

type grokPost func(context.Context, map[string]any) (grokResponse, error)

type findingIndicator struct {
	Code  string `json:"code"`
	Level string `json:"level"`
}

type revisionEvidence struct {
	Version  string `json:"version"`
	Total    int64  `json:"total_cents"`
	Currency string `json:"currency"`
}

type validationSnapshot struct {
	Prior        map[string]any     `json:"prior_challenge,omitempty"`
	Alternatives []revisionEvidence `json:"other_versions,omitempty"`
	Refreshed    bool               `json:"refreshed,omitempty"`
	Report       *assessment        `json:"report,omitempty"`
	Limit        int64              `json:"vp_limit_cents,omitempty"`
	Policy       []findingIndicator `json:"policy,omitempty"`
	Amount       int64              `json:"amount_cents"`
	Currency     string             `json:"currency"`
	Findings     []findingIndicator `json:"findings"`
}

type toolReadback struct {
	RequestedCallID string             `json:"requested_call_id"`
	ReturnedCallID  string             `json:"returned_call_id"`
	Snapshot        validationSnapshot `json:"local_snapshot"`
}

type grokRecommendation struct {
	Recommendation string `json:"recommendation"`
	Reason         string `json:"reason"`
}

type grokReconsideration struct {
	grokRecommendation
	Error string `json:"error,omitempty"`
}

type grokReviewer struct {
	snapshot *validationSnapshot
	context  context.Context
	model    string
	post     grokPost
	err      error
}

func (*grokReviewer) name() string { return "grok_approval_reviewer" }

type requestPacer struct {
	mu   sync.Mutex
	next time.Time
}

func (p *requestPacer) deferUntil(t time.Time) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if t.After(p.next) {
		p.next = t
	}
}

func (p *requestPacer) acquire(ctx context.Context, gap time.Duration) error {
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		p.mu.Lock()
		now := time.Now()
		delay := p.next.Sub(now)
		if delay <= 0 {
			p.next = now.Add(gap)
			p.mu.Unlock()
			return nil
		}
		p.mu.Unlock()
		if end, ok := ctx.Deadline(); ok && now.Add(delay).After(end) {
			return errors.New("review deadline cannot accommodate the next request")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(delay):
		}
	}
}

func newGrokClient(key string, interval time.Duration) grokPost {
	// Only request starts share a clock. Never hold the mutex across I/O or sleep.
	var pacing requestPacer
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	client := &http.Client{
		Transport: transport,
		Timeout:   90 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	post := func(ctx context.Context, payload map[string]any) (grokResponse, error) {
		var result grokResponse
		queued := time.Now()
		err := pacing.acquire(ctx, interval)
		result.wait = time.Since(queued)
		if err != nil {
			return result, err
		}
		request, err := http.NewRequestWithContext(ctx, http.MethodPost, grokEndpoint, bytes.NewReader(mustJSON(payload)))
		if err != nil {
			return result, err
		}
		request.Header.Set("Authorization", "Bearer "+key)
		request.Header.Set("Content-Type", "application/json")
		reply, err := client.Do(request)
		if err != nil {
			return result, errors.New("Grok transport failed or reached its time limit")
		}
		defer reply.Body.Close()
		result.httpStatus = reply.StatusCode
		if reply.StatusCode == http.StatusTooManyRequests {
			if seconds, e := strconv.Atoi(reply.Header.Get("Retry-After")); e == nil && seconds > 0 {
				result.retryAfter = time.Duration(min(seconds, 421)) * time.Second
			} else if at, e := http.ParseTime(reply.Header.Get("Retry-After")); e == nil {
				result.retryAfter = time.Until(at)
			}
			pacing.deferUntil(time.Now().Add(max(time.Second*61, result.retryAfter)))
			return result, errRateLimited
		}
		if reply.StatusCode != http.StatusOK {
			return result, fmt.Errorf("Grok returned HTTP %d", reply.StatusCode)
		}
		const limit = 64 * 1024
		raw, err := io.ReadAll(io.LimitReader(reply.Body, limit+1))
		if err != nil || len(raw) > limit || json.Unmarshal(raw, &result) != nil {
			return result, errors.New("Grok returned an unreadable response")
		}
		if result.Status != "completed" {
			return result, errors.New("Grok did not complete the request")
		}
		return result, nil
	}
	return post
}

var errRateLimited = errors.New("Grok rejected the request (HTTP 429)")

func (r *grokReviewer) recommend(in invoice, findings, policy []finding) draft {
	parent := r.context
	if parent == nil {
		parent = context.Background()
	}
	ctx := parent
	if _, bounded := parent.Deadline(); !bounded {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(parent, 4*time.Minute)
		defer cancel()
	}
	result := draft{Recommendation: "hold", Endpoint: grokEndpoint}
	saveFailure := func(err error) draft {
		r.err = err
		result.Reason = err.Error()
		result.Failed = true
		return result
	}
	system := instructions["approve"]
	decisions := []string{"approve", "hold"}
	if r.snapshot != nil && !r.snapshot.Refreshed {
		decisions = append(decisions, "recheck")
		system += " If the analyst evidence is incomplete or internally inconsistent, request recheck with a precise question for the analyst. Confirmed shortages and unresolved policy violations require hold. The first vp_review flag alone requests extra scrutiny."
	}
	user := map[string]any{"role": "user", "content": "Check the validation snapshot for this synthetic invoice."}
	tool := map[string]any{
		"type": "function", "name": snapshotTool, "description": "Read the bounded validation snapshot for this invoice.",
		"parameters": map[string]any{"type": "object", "properties": map[string]any{}, "additionalProperties": false},
	}
	payload := map[string]any{
		"model": r.model, "instructions": system, "input": []any{user},
		"tools": []any{tool}, "tool_choice": map[string]string{"type": "function", "name": snapshotTool},
		"store": false, "parallel_tool_calls": false, "max_output_tokens": 1100,
		"reasoning": map[string]string{"effort": kit.Effort[snapshotTool]},
	}
	first, err := r.post(ctx, payload)
	if err != nil {
		return saveFailure(err)
	}
	result.Model, result.InputTokens, result.OutputTokens = first.Model, first.Usage.Input, first.Usage.Output
	if first.Usage.ServerSideTools != 0 {
		return saveFailure(errors.New("Grok reported a hosted tool"))
	}
	var call grokItem
	for _, item := range first.Output {
		if item.Type == "message" || item.Type == "reasoning" {
			continue
		}
		if item.Type != "function_call" || call.CallID != "" || item.Name != snapshotTool || !callIDPattern.MatchString(item.CallID) || exactFields(item.Arguments, nil, &struct{}{}) != nil {
			return saveFailure(errors.New("Grok requested an unexpected lookup"))
		}
		call = item
	}
	if call.CallID == "" {
		return saveFailure(errors.New("Grok did not request the validation snapshot"))
	}
	facts := validationSnapshot{Amount: in.Total, Currency: in.Currency, Findings: findingCodes(findings)}
	if r.snapshot != nil {
		facts = *r.snapshot
	}
	payload["input"] = []any{
		user,
		map[string]string{"type": call.Type, "call_id": call.CallID, "name": call.Name, "arguments": "{}"},
		map[string]string{"type": "function_call_output", "call_id": call.CallID, "output": string(mustJSON(facts))},
	}
	payload["tool_choice"] = "none"
	payload["reasoning"] = map[string]string{"effort": kit.Effort["recommend"]}
	payload["text"] = map[string]any{"format": map[string]any{
		"type": "json_schema", "name": "approval_recommendation", "strict": true,
		"schema": map[string]any{
			"type": "object", "required": []string{"recommendation", "reason"}, "additionalProperties": false,
			"properties": map[string]any{
				"recommendation": map[string]any{"type": "string", "enum": decisions},
				"reason":         map[string]string{"type": "string"},
			},
		},
	}}
	result.Tools = []string{snapshotTool}
	result.Lookup = &toolReadback{RequestedCallID: call.CallID, ReturnedCallID: call.CallID, Snapshot: facts}
	second, err := r.post(ctx, payload)
	if err != nil {
		return saveFailure(err)
	}
	result.InputTokens += second.Usage.Input
	result.OutputTokens += second.Usage.Output
	decision, err := readGrokRecommendation(second)
	if err != nil {
		return saveFailure(err)
	}
	if !slices.Contains(decisions, decision.Recommendation) {
		return saveFailure(errors.New("unavailable VP action"))
	}
	result.Recommendation, result.Reason = decision.Recommendation, decision.Reason
	if decision.Recommendation != "approve" || len(findings)+len(policy) == 0 {
		return result
	}

	// Reconsider contradictory advice once, within the original deadline and with tools disabled.
	critique := struct {
		Initial  string             `json:"initial_recommendation"`
		Findings []findingIndicator `json:"policy_findings"`
	}{decision.Recommendation, findingCodes(slices.Concat(findings, policy))}
	payload["instructions"] = "Choose only hold or approve. Reconsider the initial approval against the supplied local findings. A finding requires a hold. Give a short reason grounded in those findings. You have no payment authority."
	payload["input"] = []any{map[string]string{"role": "user", "content": string(mustJSON(critique))}}
	third, err := r.post(ctx, payload)
	result.Reconsidered = &grokReconsideration{}
	if err == nil {
		result.InputTokens += third.Usage.Input
		result.OutputTokens += third.Usage.Output
		result.Reconsidered.grokRecommendation, err = readGrokRecommendation(third)
	}
	if err != nil {
		result.Reconsidered.Error = err.Error()
	}
	return result
}

func findingCodes(findings []finding) []findingIndicator {
	codes := make([]findingIndicator, 0, len(findings))
	for _, item := range findings {
		codes = append(codes, findingIndicator{item.Code, item.Level})
	}
	return codes
}

func readGrokRecommendation(reply grokResponse) (grokRecommendation, error) {
	var decision grokRecommendation
	if reply.Usage.ServerSideTools != 0 {
		return decision, errors.New("Grok reported a hosted tool")
	}
	var answer string
	for _, item := range reply.Output {
		if item.Type == "reasoning" {
			continue
		}
		if item.Type != "message" {
			return decision, errors.New("Grok returned an additional tool or unexpected output")
		}
		for _, part := range item.Content {
			if part.Type != "output_text" || answer != "" {
				return decision, errors.New("Grok returned an unexpected answer shape")
			}
			answer = part.Text
		}
	}
	if exactFields(answer, []string{"recommendation", "reason"}, &decision) != nil ||
		(decision.Recommendation != "approve" && decision.Recommendation != "hold" && decision.Recommendation != "recheck") ||
		strings.TrimSpace(decision.Reason) == "" || len(decision.Reason) > 500 {
		return grokRecommendation{}, errors.New("Grok did not return a valid structured recommendation")
	}
	return decision, nil
}
