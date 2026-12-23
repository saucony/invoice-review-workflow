# Acme Payables

A supplier sends a replacement copy of a bill. Has it already been paid? In this [six-line email](examples/distill.txt), the invoice number, quantities and total are embedded in prose. Grok extracted the fields, checked stock and chose to look up earlier receipts for this invoice number. The analyst found **15 units available for 2 requested** and **no prior payment**. The VP approved $250, the critic agreed, and SQLite committed one mock receipt.

[Inspect the Python review](docs/traces/python-9182.json) · [Follow the Go recheck](docs/traces/go-9183.json) · [Set up](#one-time-setup) · [Try the desk without keys](#try-the-desk-without-keys) · [Review the tests](docs/verification.md) · [Read the brief](issuer/README.md)

## Follow a decision

Run this from the repository root with Python 3.10+ to inspect the saved live evidence. It requires no keys or installed packages.

```sh
python3 scripts/check_trace.py
```

The checker verifies the original file digests and pairs each tool request with its result. The two live recordings show different paths.

| Source | What to look for |
| --- | --- |
| [Python · $250](docs/traces/python-9182.json) | Six paired tool calls. Grok checked for a previous payment before approving the replacement copy. Jev checked the source and payment instructions. One mock receipt. |
| [Go · $10,800](docs/traces/go-9183.json) | Eleven paired tool calls. The VP asked the analyst to verify price and stock again. Three fresh reads confirmed 3 × $3,600 and five units available. The VP approved, the critic concurred and SQLite recorded one mock receipt. |

The $10,000 rule requires extra scrutiny. The VP chooses the question and the analyst chooses how to investigate it. Every payment in this demo is simulated. The [timing breakdown](docs/verification.md#where-the-time-went) separates time in Grok requests from local pacing and retry delays.

To run the examples with **live inference** after setup, use either host. The first tests extraction from prose. The second puts a $10,800 purchase through the additional VP review.

```sh
python main.py --invoice_path=examples/distill.txt
./review --invoice_path=examples/equipment.json
```

## Running the system

After [one-time setup](#one-time-setup), run the [exact command in the brief](issuer/README.md#running-the-system) from the repository root.

```sh
python main.py --invoice_path=data/invoices/invoice1.txt
```

This one command runs every stage. It finds the local environment, initializes SQLite and prints one JSON result on stdout. Progress goes to stderr.

**Offline means web and X search are disabled.** Inference is live and metered. Four roles use Grok 4.7 with high reasoning effort. A dedicated Jev key enables a second opinion on ambiguous amounts and payment instructions. A provider failure stops payment.

The sample set names the first file `invoice_1001.txt`. If the brief’s example path is absent, the launcher resolves `invoice1.txt` to that hash-checked original. The output records `example_alias`. A clean approval produces a $5,000 simulated receipt. Repeating it rechecks the evidence and reuses the receipt.

Python is the reference entry point. For the alternative Go service, run `./review --invoice_path=data/invoices/invoice1.txt`. Go handles concurrent intake, HTTP, evidence tools and settlement. It runs the same Python LangGraph workflow in a restricted worker. Both hosts share the SQLite ledger and tool contracts, so a repeat on either host can find the same receipt.

### Trace the [four stages](issuer/README.md#workflow)

| Stage | What runs | Where to look in the JSON |
| --- | --- | --- |
| Ingestion | The extractor cites source fields, reconstructs unfamiliar text and can revise its answer after arithmetic feedback. | `extract_invoice` contains the original field references. `select_fields` checks a parser candidate. |
| Validation | The analyst chooses [parameterized tools](go-native/toolkit.json) for stock, orders, receipt history and source passages. | Compare `offered`, `arguments` and `result` on each read. `report_findings` links the observations. |
| Approval | The VP proposes an outcome. A separately instructed Grok critic can concur, hold or request specific evidence. LangGraph returns the question to the analyst and the updated report to the VP. | Follow `get_validation_snapshot`, `critique_decision` and any `analyst_requested` event. The local policy check is recorded separately as `critique`. |
| Payment | [Python](invoice_demo/store.py) or [Go](go-native/workflow.go) commits a mock payment for the approved version. Rejections keep their reasons. | Check `status`, `receipt` and `findings`. A new or reused receipt has a `commit_result` event. |

A second example in the supplied data pairs a $9,975 text invoice with a PDF of the same bill. Seven units at $500 corroborate the printed `$3,500.O0`. Correcting the working copy preserves the original file and the financial identity, so the two formats share one receipt. [Inspect the OCR case](docs/verification.md#inspect-one-decision).

## One-time setup

Use Python 3.13 with SQLite JSON support. Run these commands from the repository root on macOS or Linux. The [lock file](requirements.lock) pins the packages and their hashes.

```sh
python3.13 -m venv .venv
. .venv/bin/activate
```

Install [requirements.lock](requirements.lock) into the activated environment using pip’s `install` subcommand with `--require-hashes --only-binary=:all: -r requirements.lock`. Then run the local diagnostic.

```sh
python main.py --check
```

The diagnostic checks the 20 original file digests, inventory seed, graph dependencies and PDF tools. It reports whether credentials are configured without reading API keys or contacting a provider. A text invoice needs neither Go nor PDF tools.

- **Live inference** uses `XAI_API_KEY` from a secret manager or `XAI_API_KEY_FILE` pointing to a private file. To enable Jev, add a dedicated TypeSafe key at `~/.config/invoice-review-workflow/jev.key` or set `INVOICE_JEV_KEY_FILE`. Keep key files outside the checkout with mode 0600. Never paste credentials into a command, invoice or commit.
- **PDFs** need Poppler’s `pdftotext` and `pdfimages`. Scans also need `pdftoppm`, Tesseract and English language data. Check `pdf_ready` and `scan_ready` before testing those paths.
- **Go** needs Go 1.25+, cgo, a C compiler and SQLite headers. The wrapper builds locally with Go downloads disabled. It uses the same Python environment for LangGraph. Set `INVOICE_PYTHON` to choose another interpreter.

### Try the desk without keys

After installing the locked packages, start an explicit simulation with scripted model replies. The graph, file readers, SQLite queries and mock payment code still run. No model calls are made.

```sh
python main.py --serve --simulate-agents
```

Open [the review desk](http://127.0.0.1:8765/), choose **OCR repair** and click **Run test simulation**. Inspect line 17 with **See original**. With Poppler installed, choose **Try the PDF** and run it to see **Receipt reused**. Open **Stock gap** to try a rejection and [test a change in stock](#challenge-a-stock-decision).

Both hosts use `var/test-reviews.sqlite3` for simulations, rules and batches. Live runs use `var/reviews.sqlite3`. The `--db` option overrides either default. Stop the test server with Ctrl+C before starting the live desk on the same port.

## Review desk

```sh
python main.py --serve
```

Open [the live desk](http://127.0.0.1:8765/). Go serves the same desk with `./review --serve`. Both servers watch the invoice folder and SQLite while running. **Use synthetic inputs only.** New arrivals are sent for metered inference automatically. The 20 unchanged examples stay idle until you select **Run live review**. **Skip mock payment** reviews a sample without issuing a receipt. Opening a saved case makes no new inference call.

| Try | What to inspect |
| --- | --- |
| Clean order · 1001 | $5,000. One mock receipt on a new ledger. Replay reuses it. |
| Stock gap · 1002 | 20 GadgetX requested and 5 available. Rejection and a separate threshold flag. |
| Revision · 1004 | Inventory passes. The $1,890 and $5,940 versions conflict. Both remain unpaid. |
| OCR repair · 1012 | Source and amended value, recomputed checks, and a $9,975 decision. |
| Unknown SKU · 1008 | Unmapped products are distinct from a known product with zero stock. |

## Automatic intake

With either server running, drop a TXT, PDF, JSON, CSV or XML file in `data/invoices/`. For an isolated folder, set `INVOICE_INBOX` before launching the server. The watcher waits for stable file contents. SQLite producers can submit the same formats directly to the running server’s ledger. Here is a new synthetic example.

```sql
INSERT INTO incoming_invoices(filename, content) VALUES (
  'north-8831.json',
  '{"invoice_number":"INV-8831","vendor":"North Wind Ltd.","currency":"USD","due_date":"2027-01-30","total":250,"line_items":[{"item":"WidgetA","quantity":1,"unit_price":250}]}'
);
```

Open the decision under **Automatic intake** or fetch `GET /api/intake`. The checkout includes 15 WidgetA units, so this one-unit invoice can clear without a purchase order. Change only the notes to “This invoice has been cancelled. Do not pay.” in a fresh ledger to see a rejection. In either case the simulated VP and the payment step run without an operator.

For a one-pass consumer, use `python main.py --drain` or `./review --drain`. A successful claim prints the completed run as JSON. The scanner registers parseable versions in the arrival set before reviewing the first file. A malformed input has an independent outcome. Replacing a pending SQLite row invalidates a decision still in progress. The next review uses the new content.

## CLI and API

The CLI accepts a single TXT, PDF, JSON, CSV or XML invoice. These examples use live inference. Each run emits one JSON object containing the decision and structured audit events. For a new example, pass a path to your own synthetic invoice. The CLI sends the source to Grok and, for selected checks, to Jev when configured. Only use data you can share with those services.

```sh
python main.py --invoice_path=data/invoices/invoice_1012.txt
./review --invoice_path=data/invoices/invoice_1012.pdf
```

Both servers accept the same sample names. The POST runs a metered review and skips payment here. The GET lists saved cases.

```sh
curl --json '{"fixture":"invoice_1004.json","review_only":true}' http://127.0.0.1:8765/api/runs/grok
curl 'http://127.0.0.1:8765/api/runs?status=needs_review'
```

`GET /api/runs/{id}` retrieves a saved case. `GET /api/progress?fixture=invoice_1001.txt` reports that file’s active steps. Up to three different samples can run concurrently per desk. Starting the same sample twice while it is active returns HTTP 409. The automatic inbox has a separate worker. Search the whole ledger using `q`, `status`, `view=all|current|inbox` and `page`. The desk displays 25 attempts per page and the API displays 100. Choose **Open exceptions** to see the latest unresolved holds and rejections.

### Challenge a stock decision

1. Open a saved **Stock gap** case or select it and click **Run live review**. INV-1002 needs 20 GadgetX. Five were on hand.
2. Under **Test the decision**, try 20 units. The shortage clears. The $15,000 invoice still requires VP review. Test 19 to see the shortage return. The preview only substitutes one stock observation and retains other recorded flags.
3. Save the evidence. On another machine with this repository, this command replays the stock check against that frozen evidence. Replace `case.json` with the download path. An unexpected set of blockers fails the check.

```sh
python scripts/replay.py case.json --sku gadgetx --units 20 --expect vp_review
```

`GET /api/runs/{id}/evidence` returns the current and previous observations, without source text, model prose or operator notes. `GET /api/runs/{id}/scenario?sku=gadgetx&units=20` runs the same read-only SQL. Neither endpoint starts an agent, changes stock or creates a receipt. The original decision stays intact. See the [operator and recovery guide](docs/operations.md) for evidence, assignments and reconciliation.

## Live reasoning

The agents can call local tools to inspect a source, read stock and exchange a validation report. Web and X search are disabled. Only the local transaction can write a receipt. The desk offers the 20 supplied samples and verifies them against the source manifest. The CLI also reads new invoices. An absent purchase order alone does not block payment. Conflicting purchasing evidence does.

The server listens on loopback. Both entry points use the configured Grok model and discover the project Jev credential automatically. Both ignore global TypeSafe credentials. Keys stay out of command lines and browser forms. A Mac can use an optional owner-managed [Keychain helper](docs/operations.md).

Unresolved evidence and VP holds stay unpaid as `needs_review`. Confirmed blockers such as a stock shortage produce `rejected`. A failed graph or provider leaves payment blocked and records the failure. The CLI returns a nonzero status on execution failure. A correctly handled business rejection is a completed run.

- [Grok 4.7](https://docs.grok.com/developers/grok-4-7) runs four [role instructions](go-native/roles.json). Only local functions are offered, with hosted tools and response storage disabled. The analyst chooses a read at each turn and can inspect additional evidence after seeing the result. Each investigation has up to five reads and a typed report. The release transaction independently verifies all invoiced units.
- [Reasoning effort](go-native/toolkit.json) is low for field selection, evidence reads, reporting and the VP lookup. Prose extraction, mapping, the VP recommendation and critique use medium effort. Each `grok_request` records the HTTP status, effort, `request_ms` including network time and `wait_ms` for pacing or backoff. The decision trail summarizes these times.
- [Jev](https://docs.typesafe.ai/models) gives focused judgments on recovered text, OCR corrections, source warnings and language about settlement or payment instructions. Straightforward inputs can skip both checks. The first Grok selection is blind to the scores. A disagreement about cancellation or a changed destination can send the analyst back to the original wording for a supporting quotation.
- No request is sent to an email, banking, search or social service. An explicit Grok HTTP 429 permits one delayed retry per rejected request. The client waits at least 61 seconds and honors a longer valid `Retry-After` within the retry budget. A failed provider attempt is visible in the trace. A running inbox can retry that document once after 65 seconds.

For a rate-limited account, prefix either live command with `GROK_MIN_INTERVAL_SECONDS=35`. The optional delay spaces the starts of requests to Grok. The default is 0 and the range is 0–60 seconds. Pacing cannot guarantee availability. Inspect the saved run after any failure before restarting the workflow. Replays still check the existing receipt.

## How it works

```mermaid
flowchart LR
    I[Hashed source] --> E[Grok extractor]
    E -->|citation or arithmetic feedback| E
    E --> A[Grok exception analyst]
    A -->|choose a read| T[Stock / order / receipts / source]
    T -->|scoped result| A
    A -->|typed report| V[Grok VP]
    V -->|proposal| K[Grok critic]
    I -->|selected cases| J[Jev]
    J -->|source check| E
    J -->|independent challenge| K
    K -->|one targeted follow-up| A
    K --> C[Local policy and SQLite version check]
    C -->|clear| M[Atomic mock receipt]
    C -->|unresolved| H[Reject and log the evidence]
```

[LangGraph](agents/graph.py) controls the handoffs and feedback. Each role has [separate instructions](go-native/roles.json). Go checks the sequence and exact returned handoffs over a private pipe. Python binds its own tools in process. Neither requires a remote workflow service.

The application retains the original digest. When the parser can read the layout, Grok checks the candidate against the original. For new TXT and PDF inputs with incomplete or unparseable fields, Grok can supply the actual fields and line citations. The [shared verifier](agents/document.py) checks those spans and reconciles the quantities, unit prices, tax, freight and total. A failed check returns a specific discrepancy for one correction. JSON [label recovery](agents/layout.py) preserves the original values. A standalone free-shipping threshold or conditional late fee can stay outside the payable amount. Unexplained charges, conflicting balances and unresolved scans stay unpaid.

A VP hold keeps its original reason, even above the threshold. The policy checks aggregate quantities per SKU, line totals, tax, shipping, due date, USD scope and revisions. At exactly $10,000 the standard review applies. Above that, an otherwise clear live case needs a second analyst lookup and an affirmative VP decision on the refreshed version. A stock discrepancy still blocks payment. The rules and scripted controls retain the policy flag without a live clearance.

### Additional purchasing assumptions

Acme has one buyer. Stock is required. Known supplier aliases share an identity. A purchase order, when available, adds evidence about price, quantities, currency, due date, tax and freight. An available goods receipt adds a delivery check. Contradictions are reported. An unfamiliar invoice can clear on stock alone. The prototype does not manufacture an order, delivery or vendor account.

The [shared ledger](go-native/ledger.sql) stores document versions, findings, decisions, consumed approvals and mock receipts. When a delivery is part of the payment evidence, the transaction links it to one obligation. The business key permits one receipt across formats, host processes and retries. Paying a supplier does not dispatch inventory. The transaction rereads stock and prevents a second invoice from claiming an allocated delivery. For a stock-only invoice there is no delivery to allocate. Separate obligations can pass against the same snapshot. A stock reservation system would require a different rule.

[Sample purchasing data](go-native/demo.sql) seeds empty demo ledgers. Supplier addresses, order terms and receiving records come from SQLite. Reopening a ledger preserves edits and deletions.

## Verify

These checks use disposable ledgers, local rules and scripted provider responses to make failures reproducible without spending credits. The normal CLI and desk use Grok. The test doubles are available only by explicit request.

```sh
python3 scripts/check_trace.py
.venv/bin/python -B -m unittest discover -s tests -v
./review --simulate-agents --invoice_path data/invoices/invoice_1001.txt --review-only --db var/smoke.sqlite3
(cd go-native && go vet ./... && go test -race ./...)
.venv/bin/python -B scripts/prove.py
.venv/bin/python -B scripts/evaluate.py
.venv/bin/python -B scripts/acceptance.py
.venv/bin/python -B scripts/unseen.py
.venv/bin/python -B scripts/check_http.py
.venv/bin/python -B scripts/check_intake.py
.venv/bin/python -B scripts/benchmark.py var/bin/invoice-review 3000
.venv/bin/python -B -m scripts.ocr_benchmark
```

For bare Go commands on macOS with an incompatible Command Line Tools SDK, set `export SDKROOT="$(xcrun --sdk macosx --show-sdk-path)"` in the current shell. The last command runs a local six-field comparison. Adding `--vision` explicitly sends the first rendered page of the pinned INV-1011 PDF to Grok for one metered comparison.

The proof changes stock and received quantities in disposable databases. It also starts two Go and two Python reviews of the same invoice together and checks that only one mock receipt exists. To repeat the smaller performance trial, use `300` in place of `3000` for the benchmark group count.

See [measured results and tradeoffs](docs/verification.md) and the [source brief](issuer/README.md). The [fixture manifest](issuer/manifest.json) preserves source provenance. All examples are synthetic. No business savings have been measured.
