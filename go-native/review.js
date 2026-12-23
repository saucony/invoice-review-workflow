// Progressive enhancement. The same forms work without JavaScript.
document.documentElement.classList.add('interactive')
// These are questions about the pinned files. Only a completed run supplies a decision.
const examples = {
  'invoice_1012.txt': {
    title: 'Follow the evidence.', hint: 'Can 7 × $500 resolve the letter O on line 17?',
    prompt: 'One character changes how the line amount is read.', vendor: 'QuickShip Distributers', line: ['WidgetB', '7 × $500', '$3,500.O0'], label: 'Line 17',
    inspect: 'Open the highlighted line and compare it with the computed amount.',
    tryNext: 'Try the PDF to check whether both formats share a receipt.'
  },
  'invoice_1001.txt': {
    title: 'One order, one receipt.', hint: 'Trace a $5,000 order through approval and replay it.',
    prompt: 'Two line items total $5,000. What happens when a copy arrives?', vendor: 'Widgets Inc.', line: ['Two items', '$2,500 + $2,500', '$5,000.00'], label: 'Total',
    inspect: 'Match the ten WidgetA and five WidgetB units to the stock lookup.',
    tryNext: 'Repeat the review and compare the two receipt IDs.'
  },
  'invoice_1002.txt': {
    title: 'Is there enough stock?', hint: 'Check 20 requested units against stock and the $10,000 rule.',
    prompt: 'A shortage and a high invoice total call for different checks.', vendor: 'Gadgets Co.', line: ['GadgetX', '20 × $750', '$15,000.00'], label: 'Total',
    inspect: 'Compare the stock finding with the separate VP review flag.',
    tryNext: 'Test 20 units on hand. Which check still prevents payment?'
  },
  'invoice_1004.json': {
    title: 'Which version is payable?', hint: 'Compare two totals filed under the same invoice number.',
    prompt: 'The new version adds five units and changes the tax.', vendor: 'Precision Parts Ltd.', line: ['Original', '$1,750 + $140', '$1,890.00'], label: 'Total',
    inspect: 'Compare the original with the extra GadgetX line and tax on revision R1.',
    tryNext: 'Check the decision trail to see why stock alone cannot settle a dispute.'
  }
}
examples['invoice_1004_revised.json'] = {
  ...examples['invoice_1004.json'], line: ['Revision R1', '$5,500 + $440', '$5,940.00']
}
examples['invoice_1012.pdf'] = {
  ...examples['invoice_1012.txt'], title: 'Same invoice, new format.',
  prompt: 'Two source files can refer to one obligation.', hint: 'Does this PDF describe the same purchase as the text copy?',
  line: ['Total', '$9,500 + $475', '$9,975.00'], label: 'PDF',
  inspect: 'Compare the extracted total and the available stock with the text copy.',
  tryNext: 'Open related runs to compare the financial version and receipt.'
}

function add(parent, tag, value = '') {
  const element = document.createElement(tag)
  element.textContent = value
  parent.append(element)
  return element
}

function guideSample(file, sample) {
  const guide = document.querySelector('.guide')
  if (!guide) return
  guide.querySelector('h2').textContent = sample?.title || 'Follow the evidence.'
  guide.querySelector('.prompt').textContent = sample?.prompt || 'Trace the decision for ' + file + '.'
  const card = guide.querySelector('.sample')
  card.replaceChildren()
  card.hidden = !sample
  const steps = guide.querySelector('.guide-list').children
  steps[1].textContent = sample?.inspect || 'Open the decision trail to inspect the evidence.'
  steps[2].textContent = sample?.tryNext || 'Check the mock receipt or the reason payment stopped.'
  if (!sample) return
  const header = add(card, 'div')
  header.className = 'row'
  add(header, 'b', sample.vendor)
  add(header, 'small', 'INV-' + file.slice(8, 12))
  const line = add(card, 'div')
  line.className = 'math'
  const [item, breakdown, amount] = sample.line
  add(line, 'span', item)
  add(line, 'span', breakdown)
  const total = add(line, 'strong')
  const parts = amount.split('O')
  total.append(parts[0])
  if (parts.length > 1) {
    add(total, 'mark', 'O')
    total.append(parts[1])
  }
  const details = add(card, 'div')
  details.className = 'row'
  add(details, 'small', sample.label)
  add(details, 'code', file)
}

const form = document.querySelector('#run')
if (form) {
  const file = form.elements.fixture
  const choices = [...document.querySelectorAll('[data-file]')]
  const reflect = () => {
    const sample = examples[file.value]
    choices.forEach(b => b.setAttribute('aria-pressed', b.dataset.file === file.value))
    document.querySelector('#hint').textContent = sample?.hint ||
      'Check the source, stock and approval decision. Any unresolved issue blocks payment.'
    guideSample(file.value, sample)
  }
  for (const button of choices) button.addEventListener('click', () => {
    file.value = button.dataset.file
    reflect()
  })
  file.addEventListener('change', reflect)
  reflect()
  const checkpoints = {
    document_registered: 'Source verified. Checking the extracted fields…',
    layout_check: 'Checking completeness of the source…',
    map_layout: 'Mapping the original labels…',
    vp_scrutiny: 'Rechecking the amount above $10,000…',
    challenge_routed: 'Rechecking a disagreement against the original…',
    semantic_checks: 'Jev checks received. Reviewing source lines…',
    select_fields: 'Extraction recorded. Checking evidence…',
    extract_invoice: 'Source fields extracted. Checking supporting evidence…',
    read_source: 'Analyst read the original document…',
    read_receipts: 'Analyst checked receipt history…',
    read_purchase_order: 'Analyst inspected purchasing records…',
    critique_decision: 'Independent critique received…',
    read_inventory: 'Inventory returned. Assessing exceptions…',
    report_findings: 'Findings recorded. Reviewing approval policy…',
    analyst_requested: 'Following up on the review question…',
    rate_limited: 'Provider rate limit. Waiting before one retry…',
    get_validation_snapshot: 'Checking the VP recommendation…'
  }
  async function progress() {
    if (!form.dataset.busy) return
    try {
      const response = await fetch('/api/progress?fixture=' + encodeURIComponent(file.value), {cache: 'no-store'})
      const events = await response.json()
      const message = checkpoints[events.findLast(event => event in checkpoints)]
      if (message && form.dataset.busy) document.querySelector('#progress').textContent = message
    } catch { /* The form response remains authoritative. */ }
    if (form.dataset.busy) setTimeout(progress, 1800)
  }
  form.addEventListener('submit', event => {
    if (form.dataset.busy) return event.preventDefault()
    form.dataset.busy = '1'
    const live = form.action.endsWith('/grok')
    if (live) setTimeout(progress, 900)
    document.querySelector('#progress').textContent = live ? 'Review in progress. Provider limits can take several minutes.' : 'Running the local graph…'
    form.setAttribute('aria-busy', 'true')
  })
  window.addEventListener('pageshow', () => {
    reflect()
    delete form.dataset.busy
    form.removeAttribute('aria-busy')
    document.querySelector('#progress').textContent = ''
  })
}
const localTime = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit',
  hourCycle: 'h23', timeZoneName: 'short'
})
// Summarize repeated categories only. The case still lists every affected item.
function summarize(labels) {
  const counts = new Map()
  for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1)
  return [...counts].map(([label, count]) => count === 1 ? label : label + ' × ' + count).join(' · ')
}
function formatRecords(root) {
  for (const stamp of root.querySelectorAll('time[datetime]')) {
    const date = new Date(stamp.dateTime)
    if (!Number.isNaN(date.getTime())) {
      stamp.title = stamp.dateTime
      stamp.textContent = localTime.format(date)
    }
  }
  for (const reason of root.querySelectorAll('.reasons')) {
    const message = reason.textContent.replaceAll('vp review', 'VP review')
      .replaceAll('reasoner unavailable', 'provider unavailable')
    reason.textContent = message.split('Previously ').map(part => summarize(part.split(' · '))).join('Previously ')
  }
}
formatRecords(document)

document.addEventListener('keydown', event => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing || event.defaultPrevented) return
  const search = document.querySelector('#search')
  if (!search) return
  const rows = [...document.querySelectorAll('.record')]
  const target = event.target
  if (target === search && event.key === 'Escape') {
    event.preventDefault()
    document.querySelector('#clear').click()
    return
  }
  if (target === search && event.key === 'ArrowDown') {
    event.preventDefault()
    rows[0]?.focus()
    return
  }
  if (target.matches('input,textarea,select,button,summary') || target.isContentEditable) return
  if (event.key === '/') {
    event.preventDefault()
    search.focus()
    search.select()
  } else if (['j', 'k'].includes(event.key) && (target === document.body || rows.includes(target))) {
    const shown = rows.filter(row => !row.hidden)
    const i = shown.indexOf(target)
    const step = event.key === 'j' ? 1 : -1
    shown[i < 0 ? (step > 0 ? 0 : shown.length - 1) : i + step]?.focus()
  }
})

// Keep source text immutable. Only decorate the cited row.
for (const link of document.querySelectorAll('a[href="#audit"], a[href="#source"]')) {
  const panel = document.querySelector(link.hash)
  if (!panel) continue
  link.addEventListener('click', event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    panel.open = true
    const line = panel.querySelectorAll('ol.source > li')[Number(link.dataset.line) - 1]
    if (line) {
      line.classList.add('cited')
      line.tabIndex = -1
    }
    const target = line || panel.querySelector('summary')
    target.focus({preventScroll:true})
    target.scrollIntoView({block:'center'})
  })
}

// Pure preview. A saved receipt remains a historical fact even when the
// hypothetical validation fails. Never call a review or release route here.
const lab = document.querySelector('#evidence')
if (lab) {
  const base = '/api/runs/' + lab.dataset.run
  const compare = lab.querySelector('.comparison')
  const scenario = lab.querySelector('.hypothesis')
  const read = async path => {
    const response = await fetch(base + path, {cache: 'no-store'})
    if (!response.ok) throw new Error('Evidence unavailable')
    return response.json()
  }
  const labels = {
    vp_review: 'VP review over $10,000', extraction_hold: 'unconfirmed extraction',
    order_disputed: 'disputed purchase order', invoice_revision: 'competing versions',
    insufficient_stock: 'insufficient stock', reasoner_unavailable: 'review unavailable',
    already_paid: 'receipt reused', paid: 'mock paid'
  }
  const describe = code => Object.hasOwn(labels, code) ? labels[code] : code.replaceAll('_', ' ')
  const format = codes => summarize(codes.map(describe)) || 'No exceptions recorded'
  const diff = (a, b) => a.filter(x => !b.includes(x))
  function attempt(parent, title, record) {
    const card = add(parent, 'div')
    add(card, 'small', title + ' · ' + record.run_id.slice(0, 8))
    add(card, 'b', describe(record.status))
    add(card, 'p', format(record.reasons))
    if (record.delays) add(card, 'small', 'Provider delay · ' + record.delays + ' retry event(s)')
  }
  async function showEvidence() {
    const [saved, prior] = await read('/evidence')
    // Show only links recorded by the host. Older reviews can lack the VP link.
    const trail = document.querySelector('#trail')
    if (trail && saved.grok?.attempts) {
      const {attempts, wait_ms, request_ms} = saved.grok
      const seconds = ms => (ms / 1000).toFixed(1) + ' s'
      const timing = document.createElement('p')
      timing.className = 'timing'
      add(timing, 'b', attempts + (attempts === 1 ? ' Grok request' : ' Grok requests'))
      add(timing, 'small', seconds(request_ms) + ' in requests including network · ' +
        seconds(wait_ms) + ' waiting for pacing or retries')
      trail.querySelector('.steps')?.before(timing)
    }
    if (trail && saved.calls.length) {
      const ids = new Set()
      let fields, lookup, report, vp
      let verified = true
      let links = 0
      for (const call of saved.calls) {
        if (!call.id || call.id !== call.result || ids.has(call.id) ||
            !saved.version || call.version !== saved.version) verified = false
        ids.add(call.id)
        if (call.tool === 'select_fields' || call.tool === 'extract_invoice') fields = call.id
        if (call.tool === 'read_inventory') lookup = call.id
        if (call.tool === 'report_findings') {
          if (!fields || !lookup || call.extraction_id !== fields || call.inventory_id !== lookup) verified = false
          report = call.id
        }
        if (call.tool === 'get_validation_snapshot') {
          if (!report || call.report_id !== report) verified = false
          else links++
          vp = call.id
        }
        if (call.tool === 'critique_decision') {
          if (!vp || call.vp_id !== vp || call.report_id !== report) verified = false
        }
      }
      const box = document.createElement('details')
      box.className = 'lineage'
      add(box, 'summary', verified && links ? 'Evidence links verified' : 'Partial evidence trail')
      add(box, 'p', verified && links
        ? 'The analyst used the recorded extraction and stock lookup. The VP saw that report for the same invoice version.'
        : 'This record lacks a complete set of linked tool results. Inspect the saved audit log.')
      add(box, 'small', saved.calls.length + ' recorded tool calls · ' + links + ' linked VP ' + (links === 1 ? 'review' : 'reviews'))
      trail.querySelector('.steps')?.before(box)
    }
    if (prior) {
      const grid = add(compare, 'div')
      grid.className = 'compare-grid'
      attempt(grid, 'Prior attempt', prior)
      attempt(grid, 'This attempt', saved)
      const cleared = diff(prior.reasons, saved.reasons)
      const added = diff(saved.reasons, prior.reasons)
      if (cleared.length) add(compare, 'p', 'Cleared this time · ' + format(cleared))
      if (added.length) add(compare, 'p', 'New this time · ' + format(added))
      if (prior.version && saved.version) add(compare, 'small',
        (prior.version === saved.version ? 'Same financial version' : 'Financial version changed') +
        (prior.source_sha256 === saved.source_sha256 ? ' · Same file' : ' · Source file changed'))
    }
    const purchase = document.querySelector('#purchase')
    if (purchase && saved.ordered?.length && saved.stock.length) {
      const ordered = new Map()
      for (const [product, cents, count] of saved.ordered) {
        const name = product.split(':')[0]
        ordered.set(name, (ordered.get(name) || 0) + count)
      }
      const invoice = new Map(saved.stock.map(x => [x.sku, x.requested]))
      const names = new Set([...ordered.keys(), ...invoice.keys(), ...Object.keys(saved.received || {})])
      const box = add(purchase, 'div')
      box.className = 'table-wrap'
      const table = add(box, 'table')
      add(table, 'caption', 'Order, delivery and invoice quantities')
      const titles = add(add(table, 'thead'), 'tr')
      for (const col of ['Item', 'Ordered', 'Received', 'Invoiced']) add(titles, 'th', col).scope = 'col'
      const body = add(table, 'tbody')
      for (const sku of names) {
        const record = add(body, 'tr')
        add(record, 'th', sku).scope = 'row'
        const values = [ordered.get(sku), Object.hasOwn(saved.received || {}, sku) ? saved.received[sku] : null, invoice.get(sku)]
        for (const count of values) add(record, 'td', count ?? '—')
        if (new Set(values).size > 1) {
          record.className = 'discrepancy'
          const summary = document.querySelector('.summary .issue')
          if (summary && !summary.querySelector('a[href="#purchase"]')) {
            const link = add(summary, 'a', 'Compare order and delivery ↓')
            link.href = '#purchase'
            link.className = 'inspect'
          }
          add(record.querySelector('th'), 'small', 'Check quantity')
        }
      }
      const terms = add(purchase, 'details')
      add(terms, 'summary', 'Compare unit prices')
      const fmt = value => (value / 100).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})
      const orders = new Map(saved.ordered.map(([key, cents]) => [key, cents]))
      for (const [raw, cents, count] of saved.line_terms || []) {
        const key = raw.replace(/\(rushorder\)$/, ':rush')
        const agreed = orders.get(key)
        const name = key.replace(':rush', ' · rush')
        const outcome = agreed == null ? 'absent from order' : 'order ' + fmt(agreed)
        const price = add(terms, 'p', name + ' × ' + count + ' · ' + outcome + ' · invoice ' + fmt(cents))
        if (agreed !== cents) {
          terms.open = true
          price.className = 'discrepancy'
        }
      }
      if (saved.source_order) {
        add(purchase, 'p', 'Order cited on invoice · ' + saved.source_order)
      }
    }
    const known = saved.stock.filter(s => Number.isSafeInteger(s.available) && s.requested > 0)
    if (!known.length) {
      add(scenario, 'p', 'No confirmed stock snapshot for this attempt. Check the audit log.')
      return
    }
    const row = add(scenario, 'div')
    row.className = 'whatif'
    const label = add(row, 'label', 'Product')
    const product = add(label, 'select')
    known.forEach(item => add(product, 'option', item.sku))
    const qty = add(add(row, 'label', 'Test units on hand'), 'input')
    qty.type = 'number'
    qty.min = '0'
    qty.max = '1000000000'
    qty.required = true
    const test = add(row, 'button', 'Test stock')
    test.type = 'button'
    const info = add(scenario, 'p')
    const output = add(scenario, 'div')
    output.className = 'result'
    output.setAttribute('role', 'status')
    let seq = 0
    function clear() {
      seq++
      output.replaceChildren()
    }
    function reset() {
      clear()
      const item = known[product.selectedIndex]
      qty.value = item.requested > item.available ? item.requested : item.requested - 1
      info.textContent = item.requested + ' requested · ' + item.available + ' on hand at review'
    }
    async function preview() {
      clear()
      if (!qty.reportValidity()) return
      const serial = seq
      try {
        const data = await read('/scenario?' + new URLSearchParams({sku: product.value, units: String(qty.valueAsNumber)}))
        if (serial !== seq) return
        add(output, 'small', 'Preview only · ' + data.sku + ' · ' + data.observed + ' → ' + data.units + ' units on hand')
        add(output, 'b', data.short_by ? data.short_by + (data.short_by === 1 ? ' unit short' : ' units short') :
          (data.stock_pass ? 'Stock check passes' : 'Another stock issue remains'))
        add(output, 'p', data.remaining.length ? 'Payment would be blocked by ' + format(data.remaining) + '.' :
          'No recorded blockers remain. A new review would still be required.')
        add(output, 'small', 'Saved result unchanged · ' + describe(saved.status) +
          (saved.receipt ? ' · Existing receipt retained' : ' · No payment made'))
      } catch {
        if (serial === seq) add(output, 'p', 'Cannot replay this snapshot. Open the audit log to check the inputs.')
      }
    }
    product.addEventListener('change', reset)
    qty.addEventListener('input', clear)
    qty.addEventListener('keydown', event => { if (event.key === 'Enter') preview() })
    test.addEventListener('click', preview)
    reset()
    add(scenario, 'small', 'What if only stock changed? Uses the saved evidence. No provider calls, inventory changes or payments.')
  }
  showEvidence().catch(() => add(compare, 'p', 'Evidence unavailable. Check the recorded decision below.'))
}

const intake = document.querySelector('#intake')
if (intake) {
  const outcomes = {
    paid: 'Mock paid', already_paid: 'Receipt reused', approved: 'Approved',
    needs_review: 'Needs review', rejected: 'Rejected'
  }
  const ledger = document.querySelector('#ledger')
  let prior, knownRuns, refreshDue = false

  // Defer replacement while someone is working in the results. The run form
  // lives outside the refreshed region, so the selected file is preserved.
  function usingHistory() {
    const search = ledger.querySelector('#search')
    const focused = document.activeElement
    return (ledger.contains(focused) && focused.matches('input,button,a,summary,select')) ||
      ledger.querySelector('details[open]') ||
      (search && search.value !== search.defaultValue)
  }
  async function refreshHistory() {
    if (usingHistory()) return
    const response = await fetch(location.pathname + location.search, {cache: 'no-store'})
    if (!response.ok) throw new Error()
    const page = new DOMParser().parseFromString(await response.text(), 'text/html')
    const updated = page.querySelector('#ledger')
    if (!updated || usingHistory()) return
    formatRecords(updated)
    ledger.replaceChildren(...updated.childNodes)
    const shortcut = page.querySelector('.skip-queue')
    if (shortcut && !document.querySelector('.skip-queue')) document.querySelector('.home h1').after(shortcut)
    if (ledger.querySelector('.guide')) {
      const selected = form.elements.fixture.value
      guideSample(selected, examples[selected])
    }
    refreshDue = false
  }
  function showArrivals(rows) {
    intake.replaceChildren()
    if (!rows.length) intake.textContent = 'Watching for invoices'
    for (const [file, origin, state, id, note, status] of rows.slice(0, 3)) {
      const node = add(intake, id ? 'a' : 'span')
      const label = state === 'done' ? outcomes[status] || 'Open decision' : state
      node.textContent = file + ' · ' + (origin === 'sqlite' ? 'SQLite' : 'File') + ' · ' +
        label + (note ? ' · ' + note : '') + (id ? ' →' : '')
      if (id) node.href = '/runs/' + encodeURIComponent(id)
    }
  }
  async function arrivals() {
    try {
      if (document.hidden) return
      const response = await fetch('/api/intake', {cache: 'no-store'})
      if (!response.ok) throw new Error()
      const rows = await response.json()
      const next = JSON.stringify(rows)
      if (next !== prior) {
        const runs = new Set(rows.map(row => row[3]).filter(Boolean))
        const newRun = knownRuns && [...runs].some(id => !knownRuns.has(id))
        if (newRun || (runs.size && ledger.querySelector('.guide'))) refreshDue = true
        knownRuns = runs
        prior = next
        showArrivals(rows)
      }
      if (refreshDue) await refreshHistory()
    } catch {
      prior = null
      intake.textContent = 'Reconnecting to inbox…'
    } finally {
      setTimeout(arrivals, 3000)
    }
  }
  arrivals()
}
