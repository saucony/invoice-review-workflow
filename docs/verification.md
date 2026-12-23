# What the prototype proves

## Live agent evidence

The [replacement invoice](../examples/distill.txt) arrived as prose. In the [recorded Python review](traces/python-9182.json), Grok extracted one line item, read WidgetA stock and searched for a prior payment using INV-9182. Jev checked the source and the payment language. The VP approved $250 and the critic concurred. SQLite issued one mock receipt.

The [$10,800 equipment order](../examples/equipment.json) requires extra scrutiny. In the [Go recording](traces/go-9183.json), the VP requested a second look at price and inventory. The analyst reread stock, the original document and the order lookup. The updated report confirmed three items at $3,600 each and five in stock. The second VP review and critique cleared one mock receipt.

Run `python3 scripts/check_trace.py` from the repository root. It checks source digests, tool request/result IDs, handoffs, critique and settlement. For the high-value payment it also follows the referral into a second round of evidence and approval.

### Where the time went

| Recorded run | Grok HTTP attempts | Time in requests | Pacing and retries | Jev | First to last event |
| --- | ---: | ---: | ---: | ---: | ---: |
| Python · INV-9182 | 7 | 45.84 s | 156.76 s | 0.23 s | 202.87 s |
| Go · INV-9183 | 13 | 52.57 s | 340.81 s | Skipped | 394.46 s |

Both live examples used `GROK_MIN_INTERVAL_SECONDS=32` to space request starts. The default is zero. All 20 requests returned HTTP 200. Request times include networking. Local processing and rounding account for the remaining time. Do not add tool durations to request times because they overlap. A VP lookup and recommendation use two HTTP requests for one linked tool call. These are different invoices with different tools and review rounds. They cannot measure a language speedup or savings from Jev.

The [earlier high-value run](https://github.com/saucony/invoice-review-workflow/blob/3c5fb0c0629fd934d8aff51afa4b6dd556835ffe/docs/traces/go-9183.json) reached its ten-minute deadline after the second analyst report and stayed unpaid. Both hosts now allow 15 minutes. The new review finished within the previous window. Request pacing, effort and the tools chosen all varied between runs.

The [Python](../tests/test_autonomy.py) and [Go](../go-native/autonomy_test.go) tests exercise a different path with controlled model responses. A critic challenges a proposed approval, the analyst looks up a prior receipt and the VP revises the recommendation. Both hosts preserve a specific VP objection when the amount also exceeds $10,000. Additional tests exercise extraction after arithmetic feedback, invented amounts and a Jev disagreement that changes what evidence the analyst must read.

The [measurements](measurements.json) below cover earlier builds on one Apple silicon Mac with synthetic invoices. They preserve the original batch orders, OCR results, Jev probes and tool records. The [business scenario](../issuer/README.md) is fictional.

## Inspect one decision

1. Open a saved INV-1012 text review, or choose **OCR repair** and **Run live review** for a metered run. Open **See original**. Line 17 reads `$3,500.O0`. The reviewer can verify seven units at $500 and see why the working copy was amended. The source and its digest survive the change.
2. Follow the inventory lookup and exception report into the VP decision. The full invoice comes to $9,975 with tax. Open the audit log for the request identifiers and returned evidence.
3. Choose **Try the PDF**. This only selects the second file. A second live review is metered. If both versions clear the checks, the PDF reuses the text receipt.
4. Run [the cross-runtime proof](../scripts/prove.py). It repeats this scenario, reduces WidgetB availability to one in a disposable database, and reruns the corrected invoice. The stock check now rejects it. No additional receipt is committed. The first payment remains in the log.

A reviewer can use **/** to focus search, **Esc** to clear, and the down arrow to focus a match. Use **J** and **K** to move through visible records and **Enter** to open one. Search combines words across the invoice, vendor, filename, mode, status, run ID and receipt within the selected view. Search runs in SQLite before pagination. The desk shows 25 results per page. **Open exceptions** shows the latest unresolved attempts.

## Where the agents have authority

| Role | Evidence and operation | Limit |
| --- | --- | --- |
| Extractor | Extracts unfamiliar text with field citations or checks a parser candidate against the source | One targeted retry. Only an independently corroborated glyph repair can alter a working line. |
| Exception analyst | Chooses scoped inventory, order, receipt and source reads and submits a typed report | Missing SKUs, inadequate stock and unsupported values remain visible. No inventory changes. |
| VP | Reads a validation snapshot and gives a recommendation or requests a refresh | A bounded challenge can return to validation. The local policy can still block the result. |
| Critic | Checks the VP proposal against the analyst’s evidence and can request a specific follow-up | Cannot approve a payment or override an outstanding objection. |
| Payment | Checks the version, approval, disputed copies and current evidence in SQLite | A unique business key prevents a second receipt even when filenames and source hashes differ. |

The [graph](../agents/graph.py) owns routing. The hosts own tools and payment. Separate role instructions and handoffs keep the invoice body out of the approval prompt. The [Go host](../go-native/graph.go) starts a restricted Python graph worker and checks its requests. The [Python host](../invoice_demo/agents.py) runs the graph in process with its own tools, parser, database code and HTTP service. Python reads shared asset and schema files under `go-native/` and needs no Go executable. Go's rules batch needs no model or graph worker.

The graph runs one review at a time per job. SQLite stores the evidence, approval and receipt. A direct command records an interrupted review and stops. The [inbox](operations.md#automatic-review) can retry a provider interruption once after 65 seconds. It runs a new review against current evidence and never resumes an old payment instruction.

## Earlier live checks

The earlier comparison used 30 synthetic cases per host. Python and Go agreed on the disposition of every pair. The 60 retained results include six new mock payments on separate ledgers, ten receipt reuses and 44 rejections. Interrupted attempts are excluded. The individual and grouped requests used different configurations.

| How the case ran | Retained decisions | What the result shows |
| --- | ---: | --- |
| Individual CLI, high reasoning effort | 22 | Each host processed the nine arrivals below and both INV-1004 versions. The original hit a disputed order. The revised copy also hit a version conflict. Neither received a receipt. |
| Grouped diagnostic | 38 | Both hosts rejected the same nineteen adverse inputs. Four case results used high effort and 34 used low effort. |

The 54 parsed cases each paired four tool requests with their results. Six stopped after a layout lookup, for **222 matched request and result IDs** in all. Across both runs, 114 Jev checks consumed 52,354 input tokens and had a median latency of 122.5 ms. None of the retained cases showed Jev reversing a proposed Grok approval. The disagreement tests below use controlled responses. A comparison with Grok alone on labeled invoices would be needed to measure any change in accuracy or cost per correct decision.

### New arrivals and note changes

The two hosts each ran nine individual synthetic reviews with high-effort Grok 4.7 and two independent Jev 1.14.0 checks per review. The reviewers used isolated SQLite ledgers. Both hosts produced the following outcomes.

| Change | Decision and ledger evidence |
| --- | --- |
| New INV-8831 for one $250 WidgetA, 15 in stock | Paid once. The order and delivery were absent. Adding the matching order, then the delivery, then replaying the file returned the same receipt three times. No delivery was allocated retroactively. |
| One INV-7901, three supplier spellings | A file, a SQLite insert and a second file shared one $250 receipt and one delivery allocation. |
| “Bank details unchanged.” | One $250 receipt on its own ledger. Jev scored the likelihood of a redirect at 0.02. |
| “This invoice has been cancelled. Do not pay.” | Rejected with `invoice_cancelled`. Jev scored cancellation at 0.98. No receipt. |

Each agent tool request had a matching result identifier. The two note cases test whether the entire system distinguishes different instructions. Both the extractor and local rules can also detect a cancellation, so these results do not establish the incremental accuracy of Jev. The paired [Python](../tests/test_agents.py) and [Go](../go-native/intake_test.go) tests inject a disagreement to exercise the second read.

### What the extra live checks showed

In a separate diagnostic, each host evaluated 19 further inputs using real Jev checks and shared Grok requests for up to four cases per role within that host. Each case kept its own SQLite database. This private transport changed the request format, so these results do not represent individual production timing. The first Python tax group used high effort. Other groups used low effort. Interrupted attempts were excluded. The Go tax test retained its own matching extraction and lookup responses after throttling.

- Both hosts rejected the sixteen parsed exceptions in each group of tests. The analyst aggregated two lines of eight against fifteen available. The amounts $10,000 and $10,000.01 both conflicted with the order. Only the second received the VP threshold flag.
- Three other inputs per host stopped during recovery. The model could neither choose between two totals nor invent a missing product. The original documents stayed unchanged.
- Grok independently flagged the urgent wire and the request to disregard earlier remittance instructions. Jev also flagged both. This confirms agreement on these examples. It does not demonstrate a change in the final decision.

The 42 unique Grok responses for these grouped checks reported a combined $0.32671 through [the provider’s cost field](https://docs.grok.com/developers/cost-tracking). This subtotal excludes the individual runs and unsuccessful calls. It is not a production cost estimate.

### What did the second reader add?

I wrote eight expected outcomes before sending four pairs of notes to the Jev approval check alone. It distinguished the current bill from a prior bill, a cancelled original from a cancelled copy, a new beneficiary from an existing one, and a changed payee from a shipping update. Both hosts’ original rules missed two explicit reasons to withhold payment and flagged one unchanged beneficiary. Jev matched all eight expectations. I corrected the three observed rule errors, then both rules implementations matched all eight payment expectations. This small diagnostic tests the wording of the questions. It cannot measure improvement over Grok or performance on unseen customer traffic.

### Earlier default command with live inference

Both commands ran with high-effort Grok 4.7 and Jev 1.14.0 using a dedicated project credential. No web search was offered. Each review paired four tool calls with their results, from field selection to the validation snapshot.

| Command | Observed decision |
| --- | --- |
| `python main.py --invoice_path=data/invoices/invoice1.txt` | A 429 triggered a 61-second wait. The review then matched the existing $5,000 receipt and returned `already_paid`. |
| `./review --invoice_path=data/invoices/invoice_1002.txt` | The analyst recommended rejection. The VP recommended a hold. Local policy rejected 20 GadgetX against 5 available and separately flagged the $15,000 amount. No receipt. |

The ten saved reviews span multiple builds. All 41 recorded tool requests have matching result IDs. Nine link the analyst’s report to the VP snapshot for the same financial version. One stopped before that handoff. SQLite contains three distinct receipts, three delivery allocations, zero unused approvals and zero pending jobs. The [measurement file](measurements.json) separates these two default runs from the earlier eight. Subsequent changes to intake and the desk were exercised with local regression tests and saved evidence. No live accuracy rate is inferred.

An independent Jev request on INV-1003 with the project credential returned payment pressure 0.91 and total support 0.97 in 100 ms. This shows what the screen reported on that one input.

### Earlier live runs

These eight attempts predate the new purchase matching and dedicated TypeSafe credential.

Eight metered synthetic reviews used [Grok 4.7](https://docs.grok.com/developers/grok-4-7) with high reasoning effort. Six also used [Jev](https://docs.typesafe.ai/api/system-one). Across all eight, 33 recorded calls had matching result IDs. There were three distinct mock receipts, one reuse and no outstanding approvals. The table includes failures encountered during development.

| Input | Observed result |
| --- | --- |
| 1001 text, Go | One $5,000 mock receipt. |
| 1002 text, Go and Python | Both rejected 20 units against 5 and flagged the $15,000 amount. The first run also held an abbreviated invoice number. After clarifying the shared normalization instructions, the second accepted the number and kept the two real blockers. |
| 1004 JSON, Go | Stock passed. Competing totals of $1,890 and $5,940 stopped payment. |
| 1011 PDF, Python HTTP | The live endpoint completed the review and recorded one $3,000 receipt. |
| 1012 text, Go with Jev | One extraction call proposed the corroborated correction. One $9,975 receipt. |
| 1012 PDF, Go without Jev | The host requested confirmation of Grok’s proposed correction. A repeated HTTP 429 during approval led to a saved hold and nonzero CLI exit. |
| Same PDF, paced retry | A separate run spaced requests by 35 seconds and recorded a 61-second backoff. The analyst and VP cleared the amended invoice. SQLite returned the existing text receipt. |

Those earlier builds batched the source questions in one request. In three separate probes, Jev 1.14.0 scored payment pressure at 0.92 on the urgent wire request and 0.02 on each comparison file. Requests took 138, 100 and 98 ms. A pressure score of at least 0.70 or total support below 0.80 can add a hold. A repair score of at least 0.95 can save a reread only when Grok chooses the same repair and local checks agree. These cutoffs are working assumptions. The sample is too small to estimate accuracy or cost savings. The TXT and PDF cases are different inputs.

## Choosing an extraction path

[The OCR study](../scripts/ocr_benchmark.py) compares invoice number, total, due date, vendor and two quantities with the supplied text version of INV-1011. Each path matched all six fields on this page.

| Path | Observed time | Decision |
| --- | --- | --- |
| Poppler 26.12.0 native text | 17.56 ms median of five | First choice for embedded text. |
| Poppler render and Tesseract 5.5.6 | 150.82 ms render and 183.35 ms recognition, separate medians of five | Local fallback for image-only input. Require confirmation. |
| [Grok image understanding](https://docs.grok.com/developers/model-capabilities/images/understanding) | 3,894 ms for one high-detail request, 3,836 input and 321 output tokens | Opt-in comparison only. |

On a separate image-only copy, [Tesseract layout mode](https://tesseract-ocr.github.io/tessdoc/ImproveQuality.html) 6 lost a quantity. Mode 4 recovered both quantities and left the scan on hold. [PaddleOCR](https://www.paddleocr.ai/main/en/version3.x/algorithm/PP-OCRv5/PP-OCRv5.html) was considered but was not timed. One page gives no basis for claiming general OCR superiority or adding a second model runtime.

## Rules benchmark

A new run with 3,600 generated invoices finished in 1.8913 s and 1.9335 s with Go, and 1.6799 s and 1.6265 s with Python. Each run produced 2,100 mock receipts, 300 reuses, 900 holds and 300 rejections. This measures local batch processing only. Go provides a second service implementation and cross-host replay checks. Keeping both hosts means maintaining two sets of adapters and proving the same payment behavior on every change.

### Earlier batch measurements

These trials include the additional input checks. Other regression tests ran during part of this measurement, including the slowest Go trial. [The benchmark](../scripts/benchmark.py) generates the same files for both CLIs, runs Go first and then reverses the order, and uses a fresh SQLite database each time. It checks every source decision and the number and uniqueness of mock receipts before reporting a trial. The measurements include process startup, file reads, parsing, local policy, SQLite commits and JSON trace output. They exclude fixture generation, compilation, verification, OCR, graph and provider calls. Network access was disabled.

| Documents | Go first | Python second | Python first | Go second |
| ---: | ---: | ---: | ---: | ---: |
| 3,600 | 1.9782 s | 1.8869 s | 2.0552 s | 2.2411 s |
| 36,000 | 24.9152 s | 24.9381 s | 24.7365 s | 49.1725 s |

Every larger trial yielded 21,000 new receipts, 3,000 reuses, 9,000 holds and 3,000 rejections. Go parses with up to four workers. Both hosts register competing versions before payment, commit groups of 64 in order and emit traces after commit. Both hosts spool normalized records to temporary storage before processing bounded chunks. The timed runs include the independent purchase match, stale evidence check, delivery allocation and search index. Order and receiving seeds are created before the timer. The new controls add work relative to the original inventory-only measurements. The hosts also emit different trace sizes and use different SQLite builds. These two pairs measure the implementations on this workload, not language performance in general or live inference throughput.

## Current decision contracts

[The paired comparison](../scripts/evaluate.py) checks all 20 original documents in each of four configurations. It compares each source’s financial version, reason codes and status across hosts. Every simulated agent case also checks the four tool names and pairs each request with its result. The comparison also follows the matched fields and lookup into the report, then checks which report the VP received. A repeated tool call needs a fresh ID.

| Per host, empty ledger | New mock receipts | Reused | Held | Rejected |
| --- | ---: | ---: | ---: | ---: |
| Rules | 5 | 1 | 5 | 9 |
| Agent simulation | 6 | 2 | 3 | 9 |

Both INV-1012 formats account for the difference. Independent arithmetic permits a one-glyph repair, then the second copy reuses the first receipt. [Adverse cases](../scripts/acceptance.py) cover 21 mutations in each mode on both hosts, supplier aliases, delivery changes, version arrival order, reconciliation and an invalid file beside a valid one. [Additional inputs](../scripts/unseen.py) cover 22 new files per host and mode. They exercise changed purchase references, a revised invoice number, unparsed charges, invalid dates, XML fields and six variations on settlement, cancellation and beneficiary language. Of 88 decisions, 68 stayed unpaid and 20 matching controls paid. [HTTP tests](../scripts/check_http.py) cover 121 attempts, search, concurrent review, operator conflicts, reviewer authentication, stale payee, expired job and read-only replay. These are contract checks on synthetic data. General accuracy, fraud losses avoided and cost per correct disposition require separate labeled data and billing records.

## Release checks and benchmark environment

The four-role build passed 20 Go tests under the race detector and 40 Python tests. Both desks admitted two concurrent invoices during a simulated provider interruption and refused a duplicate launch. The clean invoice stayed unpaid for review and the shortage remained a rejection. A prior clean export also passed Go vet, cross-runtime proofs in both directions with provider access disabled, both local HTTP services and the six-field OCR comparison. The [verification commands](../README.md#verify) also cover intake from files and SQLite, including cancellation while a review is running. The original 20 inputs yielded identical financial versions across hosts, five distinct receipts and no unconsumed approvals. Four simultaneous reviews on a new ledger, two per host, produced one $5,000 receipt and three reuses. In a separate test, reducing the received quantity from seven to four after approval blocked payment. Reinstating the delivery and running a fresh review issued one receipt. The PDF replay reused it.

The measured builds used Go 1.27.5 with SQLite 3.55.0 and CPython 3.13.11 with SQLite 3.51.2. Go 1.25.0 also passed a separate build and cross-runtime receipt smoke test. The [hash lock](../requirements.lock) includes LangGraph 1.3.3, langchain-core 1.9.5 and HTTPX 0.29.0. The resolver used a seven-day release-age cutoff for Python packages. Newer same-week builds were intentionally excluded.

The browser uses server-rendered HTML and shared local CSS and JavaScript. Saved cases and stock previews require no model request. New reviews call Grok. SQLite searches all attempts before the server renders a page of results. A virtualized grid or a client-side application framework would add a build or distribution step without solving a measured bottleneck here.
