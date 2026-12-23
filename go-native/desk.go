package main

import (
	"crypto/subtle"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"mime"
	"net/http"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

//go:embed history.sql
var historySQL string

//go:embed action.sql
var actionSQL string

//go:embed recover.sql
var recoverSQL string

var owners = []string{"Accounts payable", "Procurement", "Receiving", "Finance"}

func plain(s string) string { return strings.ReplaceAll(s, "_", " ") }
func secured() bool         { return os.Getenv("REVIEWER_KEY") != "" || os.Getenv("REVIEWER_KEY_FILE") != "" }

type tracking struct {
	Reasons  string `json:"reasons"`
	Prior    string `json:"prior_reasons"`
	Owner    string `json:"owner"`
	Action   string `json:"action"`
	Sequence int64  `json:"sequence"`
	Note     string `json:"note"`
	Latest   string `json:"latest"`
	Previous string `json:"previous"`
}
type record struct {
	outcome
	tracking
}
type pending struct{ Source, Stage, Updated string }

func track(row []any, o *outcome) tracking {
	o.Recorded = row[1].(string)
	return tracking{row[2].(string), row[3].(string), row[4].(string), row[5].(string), row[6].(int64), row[7].(string), row[8].(string), row[9].(string)}
}

func (db *database) history(status, view, q string, page, size int) ([]record, map[string]int, []pending, error) {
	if err := db.exec(recoverSQL); err != nil {
		return nil, nil, nil, err
	}
	words := string(mustJSON(strings.Fields(q)))
	rows, err := db.rows(historySQL, status, view, words, "", int64(size), int64((page-1)*size))
	if err != nil {
		return nil, nil, nil, err
	}
	runs := make([]record, 0, len(rows))
	for _, row := range rows {
		var v record
		if err := json.Unmarshal([]byte(row[0].(string)), &v.outcome); err != nil {
			return nil, nil, nil, err
		}
		v.tracking = track(row, &v.outcome)
		runs = append(runs, v)
	}
	totals := map[string]int{}
	clause := historySQL[strings.Index(historySQL, "FROM run_index i JOIN outcomes"):strings.Index(historySQL, "ORDER BY i.id DESC")]
	counts, err := db.rows("SELECT o.status,count(*) "+clause+" GROUP BY o.status", "", view, words, "")
	if err != nil {
		return nil, nil, nil, err
	}
	for _, r := range counts {
		n := int(r[1].(int64))
		totals[r[0].(string)] = n
		totals[""] += n
	}
	var jobs []pending
	active, err := db.rows("SELECT source,stage,updated FROM jobs ORDER BY updated DESC LIMIT 8")
	for _, r := range active {
		jobs = append(jobs, pending{r[0].(string), r[1].(string), r[2].(string)})
	}
	return runs, totals, jobs, err
}

func problem(w http.ResponseWriter, r *http.Request, msg string, status int) {
	if strings.HasPrefix(r.URL.Path, "/api/") {
		writeJSON(w, status, map[string]any{"status": status, "error": msg})
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(status)
	fmt.Fprintf(w, `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/review.css"><title>Review interrupted</title><main class="wrap"><section class="panel"><h1>Review interrupted</h1><p>%s</p><p>Check the latest saved result before retrying.</p><a class="link" href="/">Return to review desk →</a></section></main></html>`, html.EscapeString(msg))
}

var stale = errors.New("case changed or closed")

func (app *reviewServer) updateCase(w http.ResponseWriter, r *http.Request) {
	if r.Header.Get("Origin") != "http://"+r.Host {
		problem(w, r, "Submit from this review desk", 403)
		return
	}
	kind, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if kind != "application/x-www-form-urlencoded" {
		problem(w, r, "Submit the case form", 415)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 4096)
	if r.ParseForm() != nil {
		problem(w, r, "Invalid case details", 400)
		return
	}
	p := r.PostForm
	for key, v := range p {
		if len(v) != 1 || !slices.Contains([]string{"run_id", "sequence", "owner", "note", "action", "password"}, key) {
			problem(w, r, "Unexpected case field", 400)
			return
		}
	}
	id, owner, action, note := p.Get("run_id"), p.Get("owner"), p.Get("action"), strings.TrimSpace(p.Get("note"))
	seq, err := strconv.ParseInt(p.Get("sequence"), 10, 64)
	if err != nil || seq < 0 || !localRunID.MatchString(id) || !slices.Contains(owners, owner) || !slices.Contains([]string{"assigned", "returned", "signed"}, action) || !utf8.ValidString(note) || strings.ContainsRune(note, 0) || len([]rune(note)) < 5 || len([]rune(note)) > 300 {
		problem(w, r, "Check owner, action and reason", 400)
		return
	}
	actor := "Simulation"
	if secured() || action == "signed" {
		expected, err := credential("REVIEWER_KEY")
		if err != nil || subtle.ConstantTimeCompare([]byte(expected), []byte(p.Get("password"))) != 1 {
			problem(w, r, "Reviewer authentication required", 403)
			return
		}
		actor = "Local reviewer"
	}
	app.mu.Lock()
	err = app.db.transaction(func() error {
		if err := app.db.exec(actionSQL, id, seq, owner, action, note, time.Now().UTC().Format(time.RFC3339Nano), actor); err != nil {
			return err
		}
		changed, err := app.db.rows("SELECT changes()")
		if err != nil {
			return err
		}
		if changed[0][0].(int64) != 1 {
			return stale
		}
		return app.db.audit(id, "operator", action, map[string]string{"owner": owner, "note": note, "actor": actor})
	})
	app.mu.Unlock()
	if errors.Is(err, stale) {
		problem(w, r, "Case changed or closed. Open the latest decision.", 409)
		return
	}
	if err != nil {
		problem(w, r, "Unable to save the case", 500)
		return
	}
	http.Redirect(w, r, "/runs/"+id, http.StatusSeeOther)
}

//go:embed evidence.sql
var evidenceSQL string

//go:embed scenario.sql
var scenarioSQL string

func (app *reviewServer) evidence(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !localRunID.MatchString(id) {
		problem(w, r, "Invalid run", 400)
		return
	}
	app.mu.Lock()
	rows, err := app.db.rows(evidenceSQL, id)
	app.mu.Unlock()
	if err != nil {
		problem(w, r, "Evidence unavailable", 500)
		return
	}
	if len(rows) == 0 {
		problem(w, r, "Run unavailable", 404)
		return
	}
	docs := make([]json.RawMessage, 0, len(rows))
	for _, row := range rows {
		docs = append(docs, json.RawMessage(row[0].(string)))
	}
	if strings.HasSuffix(r.URL.Path, "/evidence") {
		writeJSON(w, 200, docs)
		return
	}
	q := r.URL.Query()
	units, err := strconv.ParseInt(q.Get("units"), 10, 64)
	if err != nil || len(q) != 2 || len(q["sku"]) != 1 || len(q["units"]) != 1 || len(q.Get("sku")) > 256 || q.Get("sku") == "" {
		problem(w, r, "Specify a product and whole units", 400)
		return
	}
	app.mu.Lock()
	preview, err := app.db.rows(scenarioSQL, string(docs[0]), q.Get("sku"), units)
	app.mu.Unlock()
	if err != nil || len(preview) != 1 {
		problem(w, r, "Choose a captured product and a valid quantity", 422)
		return
	}
	writeJSON(w, 200, json.RawMessage(preview[0][0].(string)))
}
