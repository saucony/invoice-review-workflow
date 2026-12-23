package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"time"
)

// Python owns discovery and claims only. Native parsing, model calls and
// transaction checks stay in the Go host, on the same path as one CLI review.
func (app *reviewServer) processIncoming(path, digest, claim string, index bool) (tracedOutcome, error) {
	doc, err := readInvoice(path, digest)
	if err != nil {
		return tracedOutcome{}, err
	}
	if app.post != nil {
		doc.requireSourceFields()
	}
	if index {
		if doc.value == nil {
			return tracedOutcome{}, nil
		}
		app.mu.Lock()
		defer app.mu.Unlock()
		return tracedOutcome{}, app.db.transaction(func() error { return app.db.registerDocument(doc) })
	}
	if !localRunID.MatchString(claim) {
		return tracedOutcome{}, fmt.Errorf("missing intake claim")
	}
	doc.runID = claim
	app.mu.Lock()
	err = app.db.registerIntake(doc, nil)
	if app.active == nil {
		app.active = make(map[string]string)
	}
	app.active[""] = doc.runID
	app.mu.Unlock()
	defer func() { app.mu.Lock(); delete(app.active, ""); app.mu.Unlock() }()
	if err != nil {
		return tracedOutcome{}, err
	}
	engine := agentRun{doc: doc, db: app.db, mu: &app.mu, model: app.model, post: app.post, jev: app.jev}
	result, _, err := engine.run(context.Background(), false)
	return result, err
}

func (app *reviewServer) intake(ctx context.Context, dbPath string, once bool) error {
	python := os.Getenv("INVOICE_PYTHON")
	if python == "" {
		python = "../.venv/bin/python"
		if _, err := os.Stat(python); err != nil {
			python = "python3"
		}
	}
	mode := "watch"
	if once {
		mode = "once"
	}
	root := os.Getenv("INVOICE_INBOX")
	if root == "" {
		root = "../data/invoices"
	}
	worker := exec.CommandContext(ctx, python, "-I", "-B", "../invoice_demo/inbox.py", dbPath, root, mode)
	worker.Env = []string{"PATH=" + os.Getenv("PATH")}
	worker.Stderr = os.Stderr
	in, err := worker.StdinPipe()
	if err != nil {
		return err
	}
	out, err := worker.StdoutPipe()
	if err != nil {
		return err
	}
	if err = worker.Start(); err != nil {
		return err
	}
	defer in.Close()
	scan := bufio.NewScanner(out)
	encoder := json.NewEncoder(in)
	for scan.Scan() {
		var task struct {
			Path, Digest, Claim string
			Index               bool
		}
		if err = json.Unmarshal(scan.Bytes(), &task); err != nil || !filepath.IsAbs(task.Path) || len(task.Digest) != 64 {
			in.Close()
			_ = worker.Wait()
			return fmt.Errorf("invalid intake request")
		}
		row, runErr := app.processIncoming(task.Path, task.Digest, task.Claim, task.Index)
		if runErr != nil {
			fmt.Fprintln(os.Stderr, "Incoming invoice:", runErr)
		}
		if once && row.RunID != "" {
			_ = json.NewEncoder(os.Stdout).Encode(row)
		}
		if err = encoder.Encode(map[string]any{"run_id": row.RunID, "findings": row.Findings, "error": runErr != nil}); err != nil {
			in.Close()
			_ = worker.Wait()
			return err
		}
	}
	in.Close()
	if err = worker.Wait(); err != nil {
		return err
	}
	return scan.Err()
}

func (app *reviewServer) watch(ctx context.Context, dbPath string, group *sync.WaitGroup) {
	defer group.Done()
	for ctx.Err() == nil {
		err := app.intake(ctx, dbPath, false)
		if ctx.Err() != nil {
			return
		}
		fmt.Fprintln(os.Stderr, "Restarting inbox after reader exit:", err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(3 * time.Second):
		}
	}
}
