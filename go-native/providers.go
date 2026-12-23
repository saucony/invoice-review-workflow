package main

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"
)

// Load once when the operator explicitly enables a provider. Never include values,
// HTTP bodies, file paths or OS errors in operator-visible failures.
func credential(name string) (string, error) {
	value, path := os.Getenv(name), os.Getenv(name+"_FILE")
	if name == "INVOICE_JEV_KEY" {
		value = ""
		if path == "" {
			home, err := os.UserHomeDir()
			if err != nil {
				return "", errors.New("set INVOICE_JEV_KEY_FILE")
			}
			path = filepath.Join(home, ".config", "invoice-review-workflow", "jev.key")
		}
	}
	if path != "" {
		invalid := fmt.Errorf("check the private %s_FILE (mode 0600) and configure only one source", name)
		before, err := os.Lstat(path)
		if value != "" || err != nil || !before.Mode().IsRegular() {
			return "", invalid
		}
		file, err := os.Open(path)
		if err != nil {
			return "", invalid
		}
		defer file.Close()
		current, err := file.Stat()
		if err != nil || !os.SameFile(before, current) || current.Mode().Perm()&0077 != 0 {
			return "", invalid
		}
		b, err := io.ReadAll(io.LimitReader(file, 4097))
		if err != nil || len(b) > 4096 || !utf8.Valid(b) {
			return "", invalid
		}
		value = string(b)
	}
	value = strings.TrimSpace(value)
	if value == "" || len(value) > 4096 || strings.ContainsAny(value, " \r\n\t") {
		if name == "XAI_API_KEY" {
			return "", errors.New("set XAI_API_KEY or XAI_API_KEY_FILE for live review. See the one-time setup in README.md")
		}
		return "", fmt.Errorf("set %s_FILE for live mode", name)
	}
	if name == "XAI_API_KEY" || name == "INVOICE_JEV_KEY" {
		for _, ch := range value {
			if ch < '!' || ch > '~' {
				return "", fmt.Errorf("invalid %s format", name)
			}
		}
	}
	return value, nil
}

const jevEndpoint = "https://api.typesafe.ai/v1/systemone"

type signals struct {
	Unambiguous, Identified *float64 `json:"-"`
	Cancelled               *float64 `json:"cancelled,omitempty"`
	Redirect                *float64 `json:"redirect,omitempty"`
	Model                   string   `json:"model"`
	Supported               float64  `json:"total_supported"`
	Pressure                float64  `json:"payment_pressure"`
	Correction              *float64 `json:"correction_supported,omitempty"`
	Input                   int64    `json:"input_tokens"`
	Output                  int64    `json:"output_tokens"`
	Elapsed                 int64    `json:"elapsed_ms"`
}

type jevPost func(context.Context, map[string]any) (signals, error)

func newJevClient(key string) jevPost {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return func(ctx context.Context, payload map[string]any) (signals, error) {
		start := time.Now()
		var s signals
		request, err := http.NewRequestWithContext(ctx, http.MethodPost, jevEndpoint, bytes.NewReader(mustJSON(payload)))
		if err != nil {
			return s, errors.New("Jev request setup failed")
		}
		request.Header.Set("Authorization", "Bearer "+key)
		request.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(request)
		if err != nil {
			return s, errors.New("Jev unavailable")
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return s, fmt.Errorf("Jev returned HTTP %d", resp.StatusCode)
		}
		var result struct {
			Model   string
			Answers map[string]struct {
				Type string
				Noul *float64
			}
			Usage struct {
				Input  int64 `json:"input_tokens"`
				Output int64 `json:"output_tokens"`
			}
		}
		raw, err := io.ReadAll(io.LimitReader(resp.Body, 65537))
		if err != nil || len(raw) > 65536 || json.Unmarshal(raw, &result) != nil || !strings.HasPrefix(result.Model, "jev-") {
			return s, errors.New("invalid Jev response")
		}
		for k := range payload["questions"].(map[string]any) {
			v := result.Answers[k]
			if v.Type != "noul" || v.Noul == nil || *v.Noul < 0 || *v.Noul > 1 {
				return s, errors.New("invalid Jev judgment")
			}
		}
		s = signals{Model: result.Model, Unambiguous: result.Answers["unambiguous"].Noul, Identified: result.Answers["identified"].Noul, Correction: result.Answers["correction"].Noul, Cancelled: result.Answers["cancelled"].Noul, Redirect: result.Answers["redirect"].Noul,
			Input: result.Usage.Input, Output: result.Usage.Output, Elapsed: time.Since(start).Milliseconds()}
		if result.Answers["total"].Noul != nil {
			s.Supported, s.Pressure = *result.Answers["total"].Noul, *result.Answers["pressure"].Noul
		}
		return s, nil
	}
}

//go:embed questions.json
var questionData []byte
var questions map[string]string

func init() {
	if json.Unmarshal(questionData, &questions) != nil {
		panic("invalid source questions")
	}
}

func (a *agentRun) judge(ctx context.Context, state map[string]any, keys ...string) (signals, error) {
	batch := map[string]any{}
	for _, k := range keys {
		batch[k] = map[string]string{"type": "noul", "instructions": questions[k]}
	}
	return a.jev(ctx, map[string]any{"model": "jev-latest", "state": state, "questions": batch})
}

func (a *agentRun) screen(ctx context.Context, fix *patch) error {
	if a.jev == nil || (fix == nil && a.recovered == nil && len(a.doc.value.Warnings) == 0 && !semantic.MatchString(a.original)) {
		return nil
	}
	state := map[string]any{"source": a.original, "candidate": fmt.Sprintf("%s %.2f", a.doc.value.Currency, float64(a.doc.value.Total)/100)}
	keys := []string{"total", "pressure"}
	if fix != nil {
		state["proposed_change"] = fix
		keys = append(keys, "correction")
	}
	s, err := a.judge(ctx, state, keys...)
	if err != nil {
		return err
	}
	a.signals = &s
	return a.audit("screening", "semantic_checks", s)
}

// The VP and Jev form opinions independently. Reuse this source-only evidence
// on a refresh, never a prior recommendation, chain of thought or model score.
func (a *agentRun) countercheck(ctx context.Context) error {
	if a.jev == nil || a.post == nil || a.counter != nil || (!semantic.MatchString(a.original) && a.extraction.Status != "hold") {
		return nil
	}
	s, err := a.judge(ctx, map[string]any{"source": a.original, "invoice": a.doc.value.Number}, "cancelled", "redirect")
	if err != nil {
		return err
	}
	if s.Cancelled == nil || s.Redirect == nil {
		return errors.New("incomplete source challenge")
	}
	a.counter = &s
	return a.audit("approval", "source_challenge", map[string]any{"model": s.Model, "version": a.extraction.Version, "input_tokens": s.Input, "output_tokens": s.Output, "elapsed_ms": s.Elapsed, "cancelled": *s.Cancelled, "redirect": *s.Redirect})
}
