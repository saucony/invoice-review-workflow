# Operating the local invoice desk

## Choosing a ledger

Python and Go share `var/reviews.sqlite3` for live work. Scripted and rules runs default to `var/test-reviews.sqlite3` so a practice receipt cannot mask a live decision. An explicit `--db` takes precedence. Changing the default does not move or modify earlier cases. Point each server at its own `INVOICE_INBOX` if the two modes should watch different files. Keep any custom inbox outside the repository. Git ignores new files in the default inbox.

## Automatic review

While either server is running, new invoices in its input folder and committed rows in `incoming_invoices` enter the same queue. Only use synthetic documents that can be sent to the configured providers. Select a dedicated directory with `INVOICE_INBOX`. New TXT, PDF, JSON, XML and CSV arrivals are reviewed automatically. Hidden files, symbolic links and untouched example files in the default directory are skipped. For a new file, write to a temporary name and rename it after closing. For a PDF in SQLite insert the actual file bytes as a BLOB.

Up to three distinct sample reviews can run alongside an inbox worker. The desk prevents an overlapping launch of the same sample. An unfiltered `/api/progress` returns events only when a single run is active. Add `?fixture=invoice_1001.txt` to follow an individual sample. Within a desk, live requests share a pacing clock and provider cooldown. Each process has its own clock.

The desk polls for arrivals every three seconds while visible. A completed arrival updates the history and totals. When a reviewer is typing a query or interacting with a result, the banner still displays incoming decisions and the history refresh waits until the reviewer finishes.

The two hosts share SQLite claims. They can consume the same queue. Original bytes remain with the incoming row. A replacement creates a new claim, and a superseded in-flight copy can no longer issue a receipt. Reposting identical content can reuse a completed receipt when stock, purchasing evidence and invoice identity still match. Submit the invoice again to check changed buyer records. An order or stock edit by itself does not enqueue an invoice.

A full live review can issue or reuse a receipt, reject a confirmed violation or leave uncertain evidence unpaid as `needs_review`. The live graph never waits for a person to approve a stage. A new attempt checks current evidence. `--review-only` skips payment. The original dossier and new outcome remain distinct in **All attempts**.

## Inspect a decision

Start with **Automatic intake** for arrivals or **Open exceptions** for the latest unpaid cases. **All attempts** keeps earlier decisions. An unreadable input has its own trace, including any attempt to map unfamiliar labels.

- **Inventory** compares requested quantities with stock. When a goods receipt exists, validation also compares delivered units. Paying a supplier does not reduce the stock snapshot.
- **Purchasing** compares available order terms and supplier evidence. A missing optional order or delivery alone does not prevent payment. A conflicting product, quantity, price, currency, tax, freight or due date remains visible.
- **Approval** sends otherwise clear amounts over $10,000 back for a new scoped lookup. An independent Jev challenge can trigger the same revalidation. A new read must identify the exact source evidence for dismissing a semantic challenge. No model can change the ledger’s stock or initiate a transfer.

### Optional controls on scripted and earlier cases

On eligible simulation records, **Assign** records a reason and owner. **Return unpaid** takes the case out of the open queue and retains the original decision. Neither sends a message. Every update checks the attempt ID and sequence inside a transaction. An older browser tab cannot overwrite a newer decision. Operators can start a new review when the evidence changes.

By default, actions are simulated on loopback. Configure an owner-only `REVIEWER_KEY_FILE` outside the checkout to require a local passphrase and enable **Sign review** on approved, unpaid decisions. A signature records a review acknowledgment. It cannot release funds, change a hold or substitute for fresh validation. A changed payee, stock count, delivery, order or superseding attempt invalidates stale sign-off. This shared local control provides no individual identity, enterprise authorization or separation of duties.

## Reconcile competing versions

The supplied INV-1004 purchasing record is deliberately disputed. Both files pass the quantity check against inventory. Both remain unpaid until an independent source confirms the order and delivery. Seeing the newest filename is insufficient evidence.

An administrator can record the external procurement reference with [the reconciliation command](../scripts/reconcile.py). Review the held run and every competing version in the ledger first. The buyer must independently release accurate order terms and delivery data. The command refuses to edit those facts. It requires a held run, an exact financial match, the complete known set of version digests and no existing payment.

```sh
python -m scripts.reconcile --db var/reviews.sqlite3 --run "$HELD_RUN" \
  --reference "$PROCUREMENT_REFERENCE" \
  --expect-version "$FIRST_VERSION" --expect-version "$SECOND_VERSION"
```

Only a subsequent review can pay. Another new financial version invalidates the selection. The [acceptance suite](../scripts/acceptance.py) exercises this process on disposable databases. Agents and the HTTP service have no reconciliation tool.

## Read and replay the evidence

The comparison shows the immediately preceding attempt on the same obligation. It distinguishes different source files from different financial versions. Review the matched quantities, agreed prices and original source before relying on a summary. Saved reviews from earlier builds may lack purchase data or a runtime label. Missing evidence stays missing.

**Test stock** changes a single number in the saved snapshot. Both servers and [the CLI](../scripts/replay.py) use the [same read-only query](../go-native/scenario.sql). It recalculates shortages, keeps unrelated findings, and never writes a receipt. The exported file includes identifiers and synthetic commercial facts. Keep it local. It can reproduce the stock test without contacting an LLM. It does not reproduce model sampling, establish authenticity or authorize payment.

## Recover safely

A live graph records progress in SQLite. Both hosts give it a 15-minute budget. The decision trail uses `grok_request` events to total elapsed HTTP time separately from client pacing and rate-limit waits. These events include attempts that receive HTTP 429. The extractor can reread once and the analyst can refresh once. HTTP 429 permits one timed retry. A direct command records other interruptions. The running inbox can claim an interrupted review a second time after 65 seconds. A stopped worker’s claim expires after eighteen minutes, leaving time for a fifteen-minute agent review and final storage. A one-pass consumer exits when no work is ready. Separate servers share the ledger and use separate provider rate limiters.

The next history or case read after ten minutes without progress converts an interrupted graph job into an unpaid review. An eventual late answer cannot commit a second decision. New attempts can incur inference charges. The mock receipt remains unique per obligation. The watcher runs only while the local server is open.

## Local credential handling

The portable configuration is `XAI_API_KEY_FILE` or a secret-manager-provided `XAI_API_KEY`, plus an optional project-only Jev file. Keep files outside version control. Rotate each independently. Run `python main.py --check` after rotation and inspect the next authorized live trace for the served models and paired tool IDs.

On macOS the two launchers also recognize a private `~/.config/invoice-review-workflow/keychain.json` in an owner-only directory. This optional local integration names a trusted Keychain helper, the exact checkout path and expected binary digest. The helper injects the Grok credential into the application process. No helper, private path or credential is distributed here. Use only a trusted checkout. The Go build and graph worker do not need provider credentials. For Python, tools and state stay local and credentials never enter the graph payload.

## Interpreting performance

Report wrong payments by currency, missing findings, unnecessary holds and elapsed time separately. A valid comparison needs matched invoices across rules, Grok and Grok with Jev, plus independently reviewed labels and provider billing data. Samples in this repository are synthetic regression cases. Do not turn their performance into a production accuracy, fraud or savings claim.
