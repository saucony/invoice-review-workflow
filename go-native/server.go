package main

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"maps"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed review.html
var reviewPage string

//go:embed review.css
var reviewStyle string

//go:embed review.js
var reviewScript string

var localRunID = regexp.MustCompile(`^[0-9a-f]{32}$`)

var statusLabels = map[string]string{
	"paid": "Mock paid", "already_paid": "Receipt reused", "approved": "Approved",
	"needs_review": "Needs review", "rejected": "Rejected",
}

var eventLabels = map[string]string{
	"extract_invoice": "Document extraction", "read_source": "Original source", "read_receipts": "Receipt history",
	"read_purchase_order": "Purchase order", "critique_decision": "Independent critique",
	"layout_check": "Source completeness", "map_layout": "Field mapping", "total_rechecked": "Total rechecked", "challenge_resolved": "Disagreement resolved", "vp_scrutiny": "Additional VP review", "analyst_requested": "Analyst follow-up", "rate_limited": "Scheduled retry", "recovery_interrupted": "Mapping interrupted",
	"source_challenge": "Independent source check", "challenge_routed": "Disagreement", "select_fields": "Extraction and source lines", "semantic_checks": "Jev screening", "read_inventory": "Scoped inventory lookup", "report_findings": "Analyst findings", "get_validation_snapshot": "VP lookup", "stopped": "Workflow stopped",
	"document_registered": "Invoice extracted", "parse_failed": "Initial parse failed",
	"lookup_inventory": "Inventory and amounts checked", "proposal": "Initial recommendation",
	"critique": "Approval policy checked", "grok_reconsideration": "Grok reconsidered the approval",
	"revised_proposal": "Policy withheld mock payment", "commit_result": "Mock payment result",
}

type comparison struct {
	Source string  `json:"source"`
	Digest string  `json:"source_sha256"`
	Value  invoice `json:"invoice"`
	Delta  *int64  `json:"total_change_cents,omitempty"`
}

type caseReview struct {
	tracking
	Steps  []stepView  `json:"-"`
	Change *patch      `json:"-"`
	Stock  []stockLine `json:"-"`
	tracedOutcome
	Alternatives    []comparison         `json:"competing_versions"`
	Proposal        *draft               `json:"proposal,omitempty"`
	Reconsideration *grokReconsideration `json:"grok_reconsideration,omitempty"`
}

type reviewServer struct {
	host     string
	db       *database
	mu       sync.Mutex
	slots    chan struct{}
	active   map[string]string // fixture -> run ID, empty key for automatic intake
	model    string
	post     grokPost
	jev      jevPost
	fixtures map[string]string
	paths    []string
	page     *template.Template
}

func serveReview(dbPath string, port int, model string, post grokPost, jev jevPost) error {
	fixtures, err := fixtureManifest()
	if err != nil {
		return err
	}
	if len(fixtures) == 0 {
		return errors.New("no pinned samples in the fixture manifest")
	}
	db, err := openDatabase(dbPath)
	if err != nil {
		return err
	}
	defer db.close()
	listener, err := net.Listen("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)))
	if err != nil {
		return err
	}
	defer listener.Close()
	app := &reviewServer{
		slots: make(chan struct{}, 3), host: listener.Addr().String(), db: db, model: model, post: post, jev: jev,
		fixtures: fixtures, paths: slices.Sorted(maps.Keys(fixtures)),
	}
	app.page = template.Must(template.New("review").Funcs(template.FuncMap{
		"splitO": func(s string) []string { return strings.Split(s, "") }, "plain": plain, "mode": describe, "action": nextAction,
		"status": func(value string) string { return statusLabels[value] },
		"event": func(value string) string {
			if label := eventLabels[value]; label != "" {
				return label
			}
			return plain(value)
		},
		"money": func(value int64, currency string) string {
			absolute := max(value, -value)
			prefix := currency + " "
			if currency == "USD" {
				prefix = "$"
			}
			if value < 0 {
				prefix = "-" + prefix
			}
			whole := strconv.FormatInt(absolute/100, 10)
			for offset := len(whole) - 3; offset > 0; offset -= 3 {
				whole = whole[:offset] + "," + whole[offset:]
			}
			return fmt.Sprintf("%s%s.%02d", prefix, whole, absolute%100)
		},
		"lineAmount": func(item line) int64 {
			if item.Reported != nil {
				return *item.Reported
			}
			amount, _ := item.amount()
			return amount
		},
		"shortHash": func(value string) string { return value[:min(12, len(value))] },
		"jsonDetail": func(value json.RawMessage) string {
			var formatted bytes.Buffer
			if json.Indent(&formatted, value, "", "  ") != nil {
				return ""
			}
			return formatted.String()
		},
	}).Parse(reviewPage))
	routes := http.NewServeMux()
	routes.HandleFunc("GET /{$}", app.queue)
	routes.HandleFunc("GET /runs/{id}", app.detail)
	routes.HandleFunc("POST /cases", app.updateCase)
	routes.HandleFunc("POST /runs", app.create)
	routes.HandleFunc("POST /runs/grok", app.create)
	routes.HandleFunc("POST /runs/simulate", app.create)
	routes.HandleFunc("POST /api/runs/simulate", app.create)
	routes.HandleFunc("GET /api/runs", app.queue)
	routes.HandleFunc("GET /api/progress", app.progress)
	routes.HandleFunc("GET /api/intake", func(w http.ResponseWriter, r *http.Request) {
		app.mu.Lock()
		rows, err := app.db.rows("SELECT i.filename,i.origin,i.state,COALESCE(i.run_id,''),COALESCE(i.note,''),COALESCE(o.status,'') FROM incoming_invoices i LEFT JOIN outcomes o ON o.run_id=i.run_id ORDER BY i.id DESC LIMIT 8")
		app.mu.Unlock()
		if err != nil {
			problem(w, r, "Inbox unavailable", 500)
			return
		}
		writeJSON(w, 200, rows)
	})
	routes.HandleFunc("GET /api/runs/{id}", app.detail)
	routes.HandleFunc("GET /api/runs/{id}/evidence", app.evidence)
	routes.HandleFunc("GET /api/runs/{id}/scenario", app.evidence)
	routes.HandleFunc("POST /api/runs", app.create)
	routes.HandleFunc("POST /api/runs/grok", app.create)
	routes.HandleFunc("GET /review.js", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
		_, _ = io.WriteString(w, reviewScript)
	})
	routes.HandleFunc("GET /review.css", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/css; charset=utf-8")
		_, _ = io.WriteString(w, reviewStyle)
	})
	server := &http.Server{
		ReadHeaderTimeout: 3 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      17 * time.Minute,
		IdleTimeout:       15 * time.Second,
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Host != app.host && r.Host != "localhost:"+strconv.Itoa(listener.Addr().(*net.TCPAddr).Port) {
				problem(w, r, "Use the direct loopback address", http.StatusBadRequest)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("X-Content-Type-Options", "nosniff")
			w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
			routes.ServeHTTP(w, r)
		}),
	}
	fmt.Printf("Invoice review at http://%s/\n", app.host)
	ctx, cancel := context.WithCancel(context.Background())
	var group sync.WaitGroup
	group.Add(1)
	go app.watch(ctx, dbPath, &group)
	defer func() { cancel(); group.Wait() }()
	return server.Serve(listener)
}

func (app *reviewServer) progress(w http.ResponseWriter, r *http.Request) {
	app.mu.Lock()
	var events []auditEvent
	var err error
	fixture := r.URL.Query().Get("fixture")
	id := app.active[fixture]
	if fixture == "" {
		id = ""
		if len(app.active) == 1 {
			for _, value := range app.active {
				id = value
			}
		}
	}
	if id != "" {
		events, err = app.db.trace(id)
	}
	app.mu.Unlock()
	if err != nil {
		problem(w, r, "Could not read workflow", 500)
		return
	}
	names := []string{}
	for _, e := range events {
		names = append(names, e.Event)
	}
	writeJSON(w, http.StatusOK, names)
}

func (app *reviewServer) queue(w http.ResponseWriter, r *http.Request) {
	params := r.URL.Query()
	status, view, query := params.Get("status"), params.Get("view"), strings.TrimSpace(params.Get("q"))
	if view == "" {
		view = "all"
	}
	page := 1
	var err error
	if params.Has("page") {
		page, err = strconv.Atoi(params.Get("page"))
	}
	if err != nil || page < 1 || page > 1000000 || (view != "all" && view != "current" && view != "inbox") || (status != "" && statusLabels[status] == "") || len([]rune(query)) > 128 || len(strings.Fields(query)) > 12 || strings.ContainsRune(query, 0) {
		problem(w, r, "Check the search terms, status and page number", 400)
		return
	}
	size := 25
	if r.URL.Path == "/api/runs" {
		size = 100
	}
	app.mu.Lock()
	runs, totals, jobs, err := app.db.history(status, view, query, page, size)
	app.mu.Unlock()
	if err != nil {
		problem(w, r, "Could not read the invoice queue", 500)
		return
	}
	total := totals[status]
	pages := max(1, (total+size-1)/size)
	w.Header().Set("X-Total-Count", strconv.Itoa(total))
	if r.URL.Path == "/api/runs" {
		writeJSON(w, 200, runs)
		return
	}
	fixtureNames := make([]string, 0, len(app.paths))
	for _, path := range app.paths {
		fixtureNames = append(fixtureNames, filepath.Base(path))
	}
	selected := r.URL.Query().Get("fixture")
	if !slices.Contains(fixtureNames, selected) {
		selected = "invoice_1012.txt"
	}
	app.render(w, map[string]any{
		"Selected": selected, "Runs": runs, "Status": status, "Totals": totals, "Total": totals[""], "View": view, "Query": query, "Page": page, "Pages": pages, "Next": page + 1, "Prev": page - 1, "Matches": total, "Jobs": jobs,
		"Filters": []string{"needs_review", "rejected", "paid", "already_paid", "approved"},
		"Inbox":   filepath.Base(os.Getenv("INVOICE_INBOX")), "Jev": app.jev != nil, "GrokAvailable": app.post != nil, "Counts": map[string]int{"attention": totals["needs_review"] + totals["rejected"], "receipts": totals["paid"], "reused": totals["already_paid"]}, "GrokModel": app.model, "Fixtures": fixtureNames,
	})
}

func (app *reviewServer) detail(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !localRunID.MatchString(id) {
		http.NotFound(w, r)
		return
	}
	app.mu.Lock()
	review, err := app.db.runReview(id)
	app.mu.Unlock()
	if errors.Is(err, errMissingRun) {
		http.NotFound(w, r)
		return
	}
	if err != nil {
		problem(w, r, "Could not read the invoice evidence", http.StatusInternalServerError)
		return
	}
	if r.Pattern == "GET /api/runs/{id}" {
		writeJSON(w, http.StatusOK, review)
		return
	}
	review.summarize()
	pinned := slices.ContainsFunc(app.paths, func(path string) bool {
		return filepath.Base(path) == review.Source && app.fixtures[path] == review.Digest
	})
	app.render(w, map[string]any{"Secured": secured(), "Owners": owners, "Case": review, "Source": app.source(review), "Pinned": pinned})
}

var errMissingRun = errors.New("run not found")

func (db *database) runReview(id string) (caseReview, error) {
	var view caseReview
	if err := db.exec(recoverSQL); err != nil {
		return view, err
	}
	rows, err := db.rows(historySQL, "", "all", "[]", id, int64(1), int64(0))
	if err != nil {
		return view, err
	}
	if len(rows) == 0 {
		return view, errMissingRun
	}
	if err := json.Unmarshal([]byte(rows[0][0].(string)), &view.outcome); err != nil {
		return view, err
	}
	view.tracking = track(rows[0], &view.outcome)
	view.Trace, err = db.trace(id)
	if err != nil || view.Invoice == nil {
		return view, err
	}
	for _, event := range view.Trace {
		switch event.Event {
		case "proposal":
			var recorded struct {
				Reviewer string `json:"reasoner"`
				draft
			}
			if err := json.Unmarshal(event.Detail, &recorded); err != nil {
				return view, err
			}
			view.Proposal = &recorded.draft
			view.Reviewer = recorded.Reviewer
		case "grok_reconsideration":
			var reconsideration grokReconsideration
			if err := json.Unmarshal(event.Detail, &reconsideration); err != nil {
				return view, err
			}
			view.Reconsideration = &reconsideration
		}
	}
	versions, err := db.rows(`
		SELECT other.source, other.sha256, other.contents
		  FROM documents current
		  JOIN documents other ON other.business_key = current.business_key AND other.version <> current.version
		 WHERE current.sha256 = ? AND current.source = ?
		 ORDER BY other.source
	`, view.Digest, view.Source)
	if err != nil {
		return view, err
	}
	for _, row := range versions {
		other := comparison{Source: row[0].(string), Digest: row[1].(string)}
		if err := json.Unmarshal([]byte(row[2].(string)), &other.Value); err != nil {
			return view, err
		}
		if other.Value.Currency == view.Invoice.Currency {
			delta := other.Value.Total - view.Invoice.Total
			other.Delta = &delta
		}
		view.Alternatives = append(view.Alternatives, other)
	}
	return view, nil
}

func (app *reviewServer) create(w http.ResponseWriter, r *http.Request) {
	origin := r.Header.Get("Origin")
	contentType, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	isAPI := r.URL.Path == "/api/runs" || r.URL.Path == "/api/runs/grok" || r.URL.Path == "/api/runs/simulate"
	simulate := r.URL.Path == "/runs/simulate" || r.URL.Path == "/api/runs/simulate"
	isLive := r.URL.Path == "/runs/grok" || r.URL.Path == "/api/runs/grok"
	if app.post != nil && !isLive {
		problem(w, r, "Test route disabled on the live desk", http.StatusNotFound)
		return
	}
	if (origin != "" && origin != "http://"+r.Host) || (!isAPI && origin == "") {
		problem(w, r, "Submit from this review queue", http.StatusForbidden)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 2048)
	type runRequest struct {
		Fixture    string `json:"fixture"`
		ReviewOnly bool   `json:"review_only"`
	}
	request := new(runRequest)
	if isAPI {
		if contentType != "application/json" {
			problem(w, r, "Send an application/json body", http.StatusUnsupportedMediaType)
			return
		}
		raw, readErr := io.ReadAll(r.Body)
		_, schemaErr := checkJSON(string(raw))
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		if readErr != nil || schemaErr != nil || decoder.Decode(&request) != nil || request == nil || decoder.Decode(new(any)) != io.EOF {
			problem(w, r, "Send a JSON run request with an optional review_only boolean and fixture filename for live review", http.StatusBadRequest)
			return
		}
	} else {
		if contentType != "application/x-www-form-urlencoded" || r.ParseForm() != nil {
			problem(w, r, "Could not read the review form", http.StatusBadRequest)
			return
		}
		for k, v := range r.PostForm {
			if len(v) != 1 || (k != "fixture" && k != "review_only") || (k == "review_only" && v[0] != "on") {
				problem(w, r, "Unexpected review field", 400)
				return
			}
		}
		request.Fixture = r.PostForm.Get("fixture")
		request.ReviewOnly = r.PostForm.Get("review_only") == "on"
	}
	if isLive || simulate {
		app.createLive(w, r, isAPI, request.Fixture, request.ReviewOnly, simulate)
		return
	}
	if request.Fixture != "" {
		problem(w, r, "The rules test uses all pinned samples", http.StatusBadRequest)
		return
	}
	app.mu.Lock()
	results, err := app.db.process(app.paths, app.fixtures, rulesReviewer{}, request.ReviewOnly)
	app.mu.Unlock()
	if err != nil {
		problem(w, r, "Could not complete the sample run. Inspect the stored runs before retrying.", http.StatusInternalServerError)
		return
	}
	if isAPI {
		writeJSON(w, http.StatusCreated, results)
		return
	}
	http.Redirect(w, r, "/", http.StatusSeeOther)
}

func (app *reviewServer) createLive(w http.ResponseWriter, r *http.Request, isAPI bool, fixture string, reviewOnly, simulate bool) {
	if !simulate && app.post == nil {
		problem(w, r, "Live review is disabled on this test desk", http.StatusServiceUnavailable)
		return
	}
	index := slices.IndexFunc(app.paths, func(path string) bool { return filepath.Base(path) == fixture })
	if index < 0 {
		problem(w, r, "Choose an issued synthetic invoice", http.StatusBadRequest)
		return
	}
	if app.slots != nil {
		select {
		case app.slots <- struct{}{}:
			defer func() { <-app.slots }()
		default:
			problem(w, r, "Three reviews are running. Try again shortly.", 409)
			return
		}
	}
	doc, related, err := pinnedInvoice(app.paths[index], app.fixtures)
	if err != nil {
		problem(w, r, "Could not verify the pinned invoice set", http.StatusUnprocessableEntity)
		return
	}
	app.mu.Lock()
	if !simulate {
		if app.active[fixture] != "" {
			app.mu.Unlock()
			problem(w, r, "This invoice is already under review.", http.StatusConflict)
			return
		}
		if app.active == nil {
			app.active = make(map[string]string)
		}
		app.active[fixture] = doc.runID
		defer func() { app.mu.Lock(); delete(app.active, fixture); app.mu.Unlock() }()
	}
	err = app.db.registerIntake(doc, related)
	app.mu.Unlock()
	if err != nil {
		problem(w, r, "Could not register this invoice", 500)
		return
	}
	engine := &agentRun{db: app.db, mu: &app.mu, doc: doc, model: app.model}
	if !simulate {
		engine.post = app.post
		engine.jev = app.jev
	}
	traced, _, err := engine.run(r.Context(), reviewOnly)
	if err != nil {
		problem(w, r, "Could not record this review", 500)
		return
	}
	if isAPI {
		writeJSON(w, http.StatusCreated, traced)
		return
	}
	http.Redirect(w, r, "/runs/"+traced.RunID, http.StatusSeeOther)
}

func (app *reviewServer) render(w http.ResponseWriter, data any) {
	var body bytes.Buffer
	if err := app.page.Execute(&body, data); err != nil {
		http.Error(w, "Could not render the invoice evidence", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = w.Write(body.Bytes())
}

func writeJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}
