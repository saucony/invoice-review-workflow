package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"reflect"
	"sync"
	"time"
)

// Each invocation owns a single run and the local capabilities for that run.
// LangGraph chooses conditional transitions. No child ever receives API keys.
type agentRun struct {
	original       string
	recovered      *extraction
	referral       map[string]any
	db             *database
	mu             *sync.Mutex
	doc            document
	post           grokPost
	jev            jevPost
	model          string
	extraction     extraction
	validation     assessment
	proposal       draft
	signals        *signals
	counter        *signals
	challenge      []finding
	findings       []finding
	policy         []finding
	calls          map[string]bool
	totalRechecked bool
	refreshed      bool
	progress       func(string, string)
}

func (a *agentRun) audit(role, event string, details any) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	err := a.db.audit(a.doc.runID, role, event, details)
	if err == nil && a.progress != nil {
		a.progress(role, event)
	}
	return err
}

// Retry only a rejected request, never an ambiguous timeout.
func (a *agentRun) withBackoff(post grokPost) grokPost {
	return func(ctx context.Context, payload map[string]any) (grokResponse, error) {
		for attempt := 0; ; attempt++ {
			start := time.Now()
			result, err := post(ctx, payload)
			if result.httpStatus != 0 || err != nil {
				info := map[string]any{"effort": payload["reasoning"].(map[string]string)["effort"], "http_status": result.httpStatus,
					"wait_ms": result.wait.Milliseconds(), "request_ms": (time.Since(start) - result.wait).Milliseconds()}
				if auditErr := a.audit("workflow", "grok_request", info); auditErr != nil {
					return result, auditErr
				}
			}
			if !errors.Is(err, errRateLimited) || attempt != 0 {
				return result, err
			}
			wait := max(61*time.Second, result.retryAfter)
			if err := a.audit("workflow", "rate_limited", map[string]int{"wait_seconds": int(wait.Seconds())}); err != nil {
				return result, err
			}
			// The shared HTTP pacer applies this delay to every concurrent review.
			if result.httpStatus == 0 {
				select {
				case <-ctx.Done():
					return result, ctx.Err()
				case <-time.After(wait):
				}
			}
		}
	}
}

func (a *agentRun) run(parent context.Context, reviewOnly bool) (tracedOutcome, error, error) {
	ctx, cancel := context.WithTimeout(parent, 15*time.Minute)
	defer cancel()
	reviewer := "langgraph_simulation"
	if a.post != nil {
		reviewer = "grok_agents"
		a.post = a.withBackoff(a.post)
	}
	a.calls = make(map[string]bool)
	a.original = string(a.doc.text)
	var failure error
	if a.post != nil && a.doc.err != nil && len(a.doc.text) > 0 && len(a.doc.text) <= 16000 {
		if err := a.recoverLayout(ctx); err != nil {
			failure = err
			if auditErr := a.audit("extraction", "recovery_interrupted", map[string]string{"reason": "Layout check interrupted"}); auditErr != nil {
				return tracedOutcome{}, failure, auditErr
			}
			a.findings = []finding{{"parse_failed", a.doc.err.Error(), "review"}, {"reasoner_unavailable", "Layout check interrupted", "review"}}
		}
	}
	if a.doc.value != nil {
		var skip int64
		if reviewOnly {
			skip = 1
		}
		a.mu.Lock()
		err := a.db.exec("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", a.doc.runID, a.doc.source, a.doc.digest, reviewer, skip, "intake", time.Now().UTC().Format(time.RFC3339))
		a.mu.Unlock()
		if err != nil {
			return tracedOutcome{}, nil, err
		}
		failure = a.graph(ctx)
		if failure == nil {
			failure = ctx.Err()
		}
		if failure != nil {
			a.proposal = draft{Failed: true, Recommendation: "hold", Reason: failure.Error()}
			if err := a.audit("workflow", "stopped", map[string]string{"reason": failure.Error()}); err != nil {
				return tracedOutcome{}, failure, err
			}
		}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.findings == nil {
		findings, _, err := a.db.checkReview(a.doc)
		if err != nil {
			return tracedOutcome{}, failure, err
		}
		a.findings = findings
	}
	result, err := a.db.finishReview(a.doc, reviewer, a.findings, a.proposal, reviewOnly)
	if err != nil {
		return tracedOutcome{}, failure, err
	}
	out, err := a.db.withTrace(result)
	return out, failure, err
}

func (a *agentRun) graph(parent context.Context) error {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	python := os.Getenv("INVOICE_PYTHON")
	if python == "" {
		python = "../.venv/bin/python"
		if _, err := os.Stat(python); err != nil {
			python = "python3"
		}
	}
	cmd := exec.CommandContext(ctx, python, "-I", "-B", "../agents/graph.py")
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "LANGSMITH_TRACING=false", "LANGCHAIN_TRACING_V2=false"}
	input, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	output, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	if cmd.Start() != nil {
		return errors.New("cannot start LangGraph. Check INVOICE_PYTHON")
	}
	defer func() {
		input.Close()
		cancel()
		if cmd.ProcessState == nil {
			_ = cmd.Wait()
		}
	}()
	lines := bufio.NewScanner(output)
	lines.Buffer(make([]byte, 65536), 1024*1024)
	enc := json.NewEncoder(input)
	expected := "extract"
	var handoff any = map[string]any{}
	for step := 0; step < 11 && lines.Scan(); step++ {
		var request struct {
			Op    string
			Input any
		}
		if json.Unmarshal(lines.Bytes(), &request) != nil || request.Op != expected || !reflect.DeepEqual(request.Input, handoff) {
			return errors.New("unexpected graph transition or altered handoff")
		}
		var next any
		switch request.Op {
		case "extract", "repair":
			a.extraction, err = a.extract(ctx, request.Op == "repair")
			next = a.extraction
			expected = "validate"
			if a.extraction.Status == "repair" {
				expected = "repair"
			}
		case "validate", "recheck", "refresh":
			a.refreshed = request.Op != "validate"
			a.validation, err = a.validate(ctx, a.refreshed)
			next = a.validation
			expected = "approve"
			if a.validation.Status == "recheck" {
				expected = "recheck"
			}
		case "approve":
			a.proposal, err = a.approve(ctx)
			next = a.proposal
			expected = "critique"
		case "critique":
			a.proposal, err = a.critique(ctx)
			next = a.proposal
			expected = "finish"
			if a.proposal.Recommendation == "recheck" {
				expected = "refresh"
			}
		case "finish":
			input.Close()
			if lines.Scan() || lines.Err() != nil || cmd.Wait() != nil {
				return errors.New("graph did not finish cleanly")
			}
			return nil
		}
		if err != nil {
			return fmt.Errorf("%s: %w", request.Op, err)
		}
		handoff = nil
		if json.Unmarshal(mustJSON(next), &handoff) != nil || enc.Encode(next) != nil {
			return errors.New("graph handoff failed")
		}
	}
	return fmt.Errorf("LangGraph stopped before %s. Check the locked Python environment", expected)
}
