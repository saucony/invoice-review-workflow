package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run() error {
	path := flag.String("invoice_path", "", "Process one invoice")
	batch := flag.String("batch", "", "Test the rules baseline over a directory")
	drain := flag.Bool("drain", false, "Process pending folder and SQLite invoices once")
	serve := flag.Bool("serve", false, "Serve the local review queue and invoice API")
	port := flag.Int("port", 8765, "Loopback port for the review queue")
	dbPath := flag.String("db", "", "Override the default live or test SQLite ledger")
	reviewOnly := flag.Bool("review-only", false, "Evaluate without invoking the mock payment")
	grokModel := flag.String("grok-model", "", "Override Grok 4.7 for a live review")
	rules := flag.Bool("rules", false, "Run only local rules without the agent graph")
	simulate := flag.Bool("simulate-agents", false, "Test only. Substitute scripted provider replies in LangGraph")
	useJev := flag.Bool("jev", false, "Require a configured project Jev credential")
	flag.Parse()
	inputs := 0
	for _, active := range []bool{*path != "", *batch != "", *serve, *drain} {
		if active {
			inputs++
		}
	}
	if inputs != 1 || flag.NArg() != 0 {
		return errors.New("use exactly one of --invoice_path, --batch, --drain or --serve")
	}
	if *rules && (*simulate || *grokModel != "" || *serve || *drain) {
		return errors.New("--rules is a CLI test mode")
	}
	if *simulate && *batch != "" {
		return errors.New("use --invoice_path for agent simulation tests")
	}
	live := !*rules && !*simulate && *batch == ""
	if !live && (*useJev || *grokModel != "") {
		return errors.New("test and provider options cannot be combined")
	}
	// Scripted payments share a test ledger across hosts, separate from live runs.
	if *dbPath == "" {
		*dbPath = "../var/test-reviews.sqlite3"
		if live {
			*dbPath = "../var/reviews.sqlite3"
		}
	}
	if live {
		if *grokModel == "" {
			*grokModel = defaultGrokModel
		}
		home, err := os.UserHomeDir()
		if err == nil {
			_, err = os.Lstat(filepath.Join(home, ".config", "invoice-review-workflow", "jev.key"))
			if err == nil || !os.IsNotExist(err) {
				*useJev = true
			}
		}
		if os.Getenv("INVOICE_JEV_KEY_FILE") != "" {
			*useJev = true
		}
	}
	var post grokPost
	var jev jevPost
	if *grokModel != "" {
		key, err := credential("XAI_API_KEY")
		if err != nil {
			return err
		}
		interval := 0
		if setting := os.Getenv("GROK_MIN_INTERVAL_SECONDS"); setting != "" {
			interval, err = strconv.Atoi(setting)
			if err != nil || interval < 0 || interval > 60 {
				return errors.New("GROK_MIN_INTERVAL_SECONDS must be an integer from 0 to 60")
			}
		}
		post = newGrokClient(key, time.Duration(interval)*time.Second)
		if *useJev {
			k, err := credential("INVOICE_JEV_KEY")
			if err != nil {
				return err
			}
			jev = newJevClient(k)
		}
	}
	if *drain {
		if *reviewOnly {
			return errors.New("intake processes the complete workflow")
		}
		db, err := openDatabase(*dbPath)
		if err != nil {
			return err
		}
		defer db.close()
		app := reviewServer{db: db, model: *grokModel, post: post, jev: jev}
		return app.intake(context.Background(), *dbPath, true)
	}
	if *serve {
		if *reviewOnly {
			return errors.New("choose review-only per API request")
		}
		model := *grokModel
		if model == "" {
			model = defaultGrokModel
		}
		return serveReview(*dbPath, *port, model, post, jev)
	}
	requested, _ := filepath.Abs(*path)
	example, _ := filepath.Abs("../data/invoices/invoice1.txt")
	_, statErr := os.Stat(requested)
	alias := requested == example && os.IsNotExist(statErr)
	if alias {
		*path = filepath.Join(filepath.Dir(example), "invoice_1001.txt")
	}
	paths := []string{*path}
	if *batch != "" {
		files, err := os.ReadDir(*batch)
		if err != nil {
			return err
		}
		paths = nil
		for _, file := range files {
			switch strings.ToLower(filepath.Ext(file.Name())) {
			case ".txt", ".json", ".csv", ".pdf", ".xml":
				if file.Type().IsRegular() {
					paths = append(paths, filepath.Join(*batch, file.Name()))
				}
			}
		}
	}
	if len(paths) == 0 {
		return errors.New("no supported invoice files found")
	}

	db, err := openDatabase(*dbPath)
	if err != nil {
		return err
	}
	defer db.close()
	out := json.NewEncoder(os.Stdout)
	if *batch != "" || *rules {
		failed := false
		err := db.stream(paths, nil, rulesReviewer{}, *reviewOnly, func(r tracedOutcome) error {
			if r.Invoice == nil {
				failed = true
			}
			if alias {
				r.ExampleAlias = "invoice1.txt"
			}
			return out.Encode(r)
		})
		if err == nil && failed {
			return errors.New("one or more invoices failed intake. See trace")
		}
		return err
	}
	if live {
		extra := ""
		if jev != nil {
			extra = " + Jev"
		}
		fmt.Fprintln(os.Stderr, "Live LangGraph · "+*grokModel+extra+" · selected invoice sent for inference · mock payment only")
	}
	engine := &agentRun{db: db, mu: &sync.Mutex{}, post: post, model: *grokModel, jev: jev}
	if live {
		engine.progress = func(stage, event string) {
			fmt.Fprintln(os.Stderr, string(mustJSON(map[string]string{"stage": stage, "event": event})))
		}
	}
	result, runError := runInvoiceCLI(db, paths[0], engine, *reviewOnly)
	if alias {
		result.ExampleAlias = "invoice1.txt"
	}
	if result.RunID != "" {
		if err := out.Encode(result); err != nil {
			return err
		}
	}
	if result.RunID != "" && result.Invoice == nil && runError == nil {
		return errors.New("invoice failed intake. See trace")
	}
	return runError
}

func runInvoiceCLI(db *database, path string, engine *agentRun, reviewOnly bool) (tracedOutcome, error) {
	fixtures, err := fixtureManifest()
	if err != nil {
		return tracedOutcome{}, err
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return tracedOutcome{}, err
	}
	var doc document
	var related []document
	if fixtures[abs] == "" {
		doc, err = readInvoice(abs, "")
		if engine.post != nil {
			doc.requireSourceFields()
		}
	} else {
		doc, related, err = pinnedInvoice(abs, fixtures)
	}
	if err != nil {
		return tracedOutcome{}, err
	}
	if err := db.registerIntake(doc, related); err != nil {
		return tracedOutcome{}, err
	}
	engine.doc = doc
	out, failure, err := engine.run(context.Background(), reviewOnly)
	if err != nil {
		return tracedOutcome{}, err
	}
	return out, failure
}

func fixtureManifest() (map[string]string, error) {
	manifest, err := os.ReadFile("../issuer/manifest.json")
	if err != nil {
		return nil, errors.New("run from go-native/ with the pinned fixture manifest available")
	}
	if hash(manifest) != "de7d23971f2fbe226420afcd9c394b965ed9a7cce4a54175ad3e31376db24462" {
		return nil, errors.New("unexpected fixture manifest")
	}
	var data struct {
		Files []struct {
			Path string `json:"saved_path"`
			Hash string `json:"sha256"`
		} `json:"files"`
	}
	if err := json.Unmarshal(manifest, &data); err != nil {
		return nil, err
	}
	known := make(map[string]string)
	for _, file := range data.Files {
		expected, err := filepath.Abs(filepath.Join("..", file.Path))
		if err == nil && filepath.ToSlash(filepath.Dir(file.Path)) == "data/invoices" && len(file.Hash) == 64 {
			known[expected] = file.Hash
		}
	}
	return known, nil
}
