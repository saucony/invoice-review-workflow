package main

import (
	"bytes"
	"context"
	"encoding/csv"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

func documentBytes(path string) ([]byte, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("could not read the local source")
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, maxDocumentBytes+1))
	if err != nil || len(raw) == 0 || len(raw) > maxDocumentBytes {
		return nil, errors.New("empty source, read error or document above the size limit")
	}
	return raw, nil
}

// A child parser receives document bytes, never provider credentials or a document path.
func extractSource(path string, raw []byte) ([]byte, bool, error) {
	if !strings.EqualFold(filepath.Ext(path), ".pdf") {
		return raw, false, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	extract := func(input []byte, limit int64, cmd string, args ...string) ([]byte, error) {
		command := exec.CommandContext(ctx, cmd, args...)
		command.Env = []string{"PATH=" + os.Getenv("PATH"), "LC_ALL=C"}
		if data := os.Getenv("TESSDATA_PREFIX"); data != "" {
			command.Env = append(command.Env, "TESSDATA_PREFIX="+data)
		}
		command.Stdin = bytes.NewReader(input)
		out, err := command.StdoutPipe()
		if err != nil || command.Start() != nil {
			return nil, fmt.Errorf("could not start %s", cmd)
		}
		b, err := io.ReadAll(io.LimitReader(out, limit+1))
		if err != nil || int64(len(b)) > limit {
			cancel()
			_ = command.Wait()
			return nil, errors.New("PDF extraction exceeded bounds")
		}
		if command.Wait() != nil {
			return nil, fmt.Errorf("%s extraction failed", cmd)
		}
		return b, nil
	}
	text, err := extract(raw, maxDocumentBytes, "pdftotext", "-layout", "-", "-")
	if err != nil {
		return nil, false, err
	}
	pages := bytes.Split(bytes.TrimSuffix(text, []byte("\f")), []byte("\f"))
	if len(pages) > 4 {
		return nil, false, errors.New("PDF exceeds four-page review limit")
	}
	var merged bytes.Buffer
	scanned := false
	for index, page := range pages {
		if len(bytes.TrimSpace(page)) == 0 {
			if len(pages) > 4 {
				return nil, false, errors.New("scan exceeds four-page review limit")
			}
			scanned = true
			n := strconv.Itoa(index + 1)
			png, err := extract(raw, 16<<20, "pdftoppm", "-f", n, "-l", n, "-scale-to", "2400", "-singlefile", "-png", "-")
			if err != nil {
				return nil, true, err
			}
			page, err = extract(png, maxDocumentBytes, "tesseract", "stdin", "stdout", "-l", "eng", "--psm", "4", "-c", "preserve_interword_spaces=1")
			if err != nil {
				return nil, true, err
			}
		}
		merged.Write(page)
		merged.WriteByte('\n')
		if merged.Len() > maxDocumentBytes {
			return nil, scanned, errors.New("too much extracted text")
		}
	}
	if !scanned {
		list, err := extract(raw, maxDocumentBytes, "pdfimages", "-list", "-")
		if err != nil {
			return nil, false, err
		}
		scanned = bytes.Count(bytes.TrimSpace(list), []byte("\n")) >= 2
	}
	return merged.Bytes(), scanned, nil
}

func parseDocument(path string, raw []byte) (invoice, error) {
	text, scanned, err := extractSource(path, raw)
	if err != nil {
		return invoice{}, err
	}
	return parseSource(path, text, scanned)
}

func parseSource(path string, raw []byte, scanned bool) (invoice, error) {
	suffix := strings.ToLower(filepath.Ext(path))
	if !utf8.Valid(raw) {
		return invoice{}, errors.New("document text is not valid UTF-8")
	}
	text := strings.TrimPrefix(string(raw), "\uFEFF")
	switch suffix {
	case ".json":
		return parseJSON(text)
	case ".txt", ".pdf":
		in, err := parseText(text)
		if scanned {
			in.Warnings = append(in.Warnings, "Image content requires comparison with the original page")
		}
		return in, err
	case ".csv":
		return parseCSV(text)
	case ".xml":
		return parseXML(text)
	default:
		return invoice{}, fmt.Errorf("unsupported document format %q", suffix)
	}
}

func makeLine(name, count, price, reported string) (line, error) {
	qty, err := quantity(count)
	if err != nil {
		return line{}, err
	}
	unit, err := cents(price)
	if err != nil {
		return line{}, err
	}
	item := line{Name: strings.TrimSpace(name), Quantity: qty, Unit: unit}
	if reported != "" {
		total, err := cents(reported)
		if err != nil {
			return line{}, err
		}
		item.Reported = &total
	}
	return item, nil
}

func moneyFields(in invoice, total, subtotal, tax, shipping string) (invoice, error) {
	var err error
	if in.Total, err = cents(total); err != nil {
		return invoice{}, err
	}
	if subtotal != "" {
		reported, err := cents(subtotal)
		if err != nil {
			return invoice{}, err
		}
		in.Subtotal = &reported
	}
	if tax != "" {
		if in.Tax, err = cents(tax); err != nil {
			return invoice{}, err
		}
	}
	if shipping != "" {
		if in.Shipping, err = cents(shipping); err != nil {
			return invoice{}, err
		}
	}
	return in, nil
}

func parseJSON(text string) (invoice, error) {
	source, err := checkJSON(text)
	if err != nil {
		return invoice{}, err
	}
	var fields struct {
		Date     string          `json:"date"`
		Rate     json.Number     `json:"tax_rate"`
		Terms    string          `json:"payment_terms"`
		OrderRef string          `json:"purchase_order"`
		Notes    string          `json:"notes"`
		Number   string          `json:"invoice_number"`
		Vendor   json.RawMessage `json:"vendor"`
		DueDate  string          `json:"due_date"`
		Currency string          `json:"currency"`
		Total    json.Number     `json:"total"`
		Subtotal json.Number     `json:"subtotal"`
		Tax      json.Number     `json:"tax_amount"`
		Shipping json.Number     `json:"shipping"`
		Revision string          `json:"revision"`
		Items    []struct {
			Note     string      `json:"note"`
			Name     string      `json:"item"`
			Quantity json.Number `json:"quantity"`
			Price    json.Number `json:"unit_price"`
			Amount   json.Number `json:"amount"`
		} `json:"line_items"`
	}
	decoder := json.NewDecoder(strings.NewReader(text))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&fields); err != nil {
		return invoice{}, errors.New("could not extract the JSON invoice")
	}
	var vendor, address string
	if len(fields.Vendor) > 0 {
		if err := json.Unmarshal(fields.Vendor, &vendor); err != nil {
			var object struct{ Name, Address string }
			vd := json.NewDecoder(bytes.NewReader(fields.Vendor))
			vd.DisallowUnknownFields()
			if err := vd.Decode(&object); err != nil {
				return invoice{}, errors.New("unknown JSON vendor format")
			}
			vendor, address = object.Name, object.Address
		}
	}
	in := invoice{Number: invoiceNumber(fields.Number), Vendor: strings.TrimSpace(vendor),
		DueDate: dueDate(fields.DueDate), Currency: strings.ToUpper(fields.Currency), Revision: fields.Revision, PurchaseOrder: fields.OrderRef}
	for _, raw := range fields.Items {
		item, err := makeLine(raw.Name, raw.Quantity.String(), raw.Price.String(), raw.Amount.String())
		if err != nil {
			return invoice{}, err
		}
		in.Lines = append(in.Lines, item)
	}
	result, err := moneyFields(in, fields.Total.String(), fields.Subtotal.String(), fields.Tax.String(), fields.Shipping.String())
	if err != nil {
		return invoice{}, err
	}
	return guard(result, source, fields.Date, fields.Rate.String(), address, false)
}

func parseCSV(text string) (invoice, error) {
	reader := csv.NewReader(strings.NewReader(text))
	rows, err := reader.ReadAll()
	if err != nil || len(rows) < 2 {
		return invoice{}, errors.New("empty or malformed CSV")
	}
	fields := map[string]string{}
	var in invoice
	if slices.Equal(rows[0], []string{"field", "value"}) {
		for _, row := range rows[1:] {
			name, value := row[0], row[1]
			if _, exists := fields[name]; exists || !slices.Contains([]string{"invoice_number", "vendor", "date", "due_date", "currency", "item", "quantity", "unit_price", "subtotal", "tax", "shipping", "total", "payment_terms", "purchase_order"}, name) {
				return invoice{}, errors.New("duplicate or invalid CSV field")
			}
			if name == "unit_price" {
				item, err := makeLine(fields["item"], fields["quantity"], value, "")
				if err != nil {
					return invoice{}, err
				}
				in.Lines = append(in.Lines, item)
				delete(fields, "item")
				delete(fields, "quantity")
			} else {
				fields[name] = value
			}
		}
		if fields["item"] != "" || fields["quantity"] != "" {
			return invoice{}, errors.New("unfinished CSV line item")
		}
	} else {
		columns := []string{"Invoice Number", "Vendor", "Date", "Due Date", "Item", "Qty", "Unit Price", "Line Total"}
		if !slices.Equal(rows[0], columns) {
			return invoice{}, errors.New("unrecognized CSV columns")
		}
		first := rows[1]
		fields["date"] = first[2]
		fields["invoice_number"], fields["vendor"], fields["due_date"] = first[0], first[1], first[3]
		for _, row := range rows[1:] {
			if row[0] == "" {
				name, _, _ := strings.Cut(row[6], " ")
				key := strings.ToLower(strings.TrimSuffix(name, ":"))
				if _, exists := fields[key]; exists || !slices.Contains([]string{"tax", "shipping", "subtotal", "total"}, key) || strings.Join(row[:6], "") != "" {
					return invoice{}, errors.New("duplicate or unknown CSV summary")
				}
				fields[key] = row[7]
				continue
			}
			if !slices.Equal(row[:4], first[:4]) {
				return invoice{}, errors.New("CSV contains multiple invoice headers")
			}
			item, err := makeLine(row[4], row[5], row[6], row[7])
			if err != nil {
				return invoice{}, err
			}
			in.Lines = append(in.Lines, item)
		}
	}
	in.PurchaseOrder = fields["purchase_order"]
	in.Number, in.Vendor, in.DueDate, in.Currency =
		invoiceNumber(fields["invoice_number"]), strings.TrimSpace(fields["vendor"]), dueDate(fields["due_date"]), "USD"
	if code, ok := fields["currency"]; ok {
		in.Currency = strings.ToUpper(code)
	}
	result, err := moneyFields(in, fields["total"], fields["subtotal"], fields["tax"], fields["shipping"])
	if err != nil {
		return invoice{}, err
	}
	return guard(result, text, fields["date"], "", "", false)
}

func parseXML(text string) (invoice, error) {
	if regexp.MustCompile(`(?i)<!\s*(DOCTYPE|ENTITY)\b`).MatchString(text) {
		return invoice{}, errors.New("custom XML definitions are unsupported")
	}
	var fields struct {
		Date     string   `xml:"header>date"`
		Rate     string   `xml:"totals>tax_rate"`
		Shipping string   `xml:"totals>shipping"`
		Revision string   `xml:"header>revision"`
		OrderRef string   `xml:"header>purchase_order"`
		XMLName  xml.Name `xml:"invoice"`
		Number   string   `xml:"header>invoice_number"`
		Vendor   string   `xml:"header>vendor"`
		DueDate  string   `xml:"header>due_date"`
		Currency string   `xml:"header>currency"`
		Total    string   `xml:"totals>total"`
		Subtotal string   `xml:"totals>subtotal"`
		Tax      string   `xml:"totals>tax_amount"`
		Items    []struct {
			Name     string `xml:"name"`
			Quantity string `xml:"quantity"`
			Price    string `xml:"unit_price"`
			Amount   string `xml:"amount"`
		} `xml:"line_items>item"`
	}
	content, err := checkXML(text)
	if err != nil {
		return invoice{}, err
	}
	if err := xml.Unmarshal([]byte(text), &fields); err != nil {
		return invoice{}, errors.New("could not extract the XML invoice")
	}
	in := invoice{Number: invoiceNumber(fields.Number), Vendor: strings.TrimSpace(fields.Vendor),
		DueDate: dueDate(fields.DueDate), Currency: strings.ToUpper(fields.Currency)}
	for _, raw := range fields.Items {
		item, err := makeLine(raw.Name, raw.Quantity, raw.Price, raw.Amount)
		if err != nil {
			return invoice{}, err
		}
		in.Lines = append(in.Lines, item)
	}
	in.Revision, in.PurchaseOrder = fields.Revision, fields.OrderRef
	result, err := moneyFields(in, fields.Total, fields.Subtotal, fields.Tax, fields.Shipping)
	if err != nil {
		return invoice{}, err
	}
	return guard(result, content, fields.Date, fields.Rate, "", false)
}

var currencyLabels = regexp.MustCompile(`(?im)^[ \t]*(?:currency(?: code)?|invoice currency)[ \t]*:[ \t]*([A-Z]{3})\b`)
var totalLabels = regexp.MustCompile(`(?im)^[ \t]*(?:(?:corrected|amended|revised) +)?(?:grand +total|total(?: +amount)?|amt|balance +payable|amount +due|amount +payable):[ \t]*(` + moneyText + `)`)

const moneyText = `\$[0-9O][0-9O,]*(?:\.[0-9O]{1,2})?`

var textLines = []*regexp.Regexp{
	regexp.MustCompile(`(?i)^\s*(.+?)\s+qty:?\s*(-?\d+)\s+(?:unit price:\s*|@\s*)(` + moneyText + `)(?:\s+ea)?\s*$`),
	regexp.MustCompile(`(?i)^\s*-\s*(.+?)\s+x(-?\d+)\s+(` + moneyText + `)(?:\s+each)?\s*$`),
	regexp.MustCompile(`(?i)^\s*(.+?)\s{2,}(-?\d+)\s+(` + moneyText + `)\s+(` + moneyText + `)(?:\s+.*)?$`),
}

func parseText(text string) (invoice, error) {
	first := func(pattern string) string {
		match := regexp.MustCompile("(?im)" + pattern).FindStringSubmatch(text)
		if len(match) > 1 {
			return strings.TrimSpace(match[1])
		}
		return ""
	}
	vendor := first(`^\s*(?:vendor|vndr|supplier):[ \t]*(.+)$`)
	if vendor == "" {
		vendor = first(`^\s*from:[ \t]*(.+)$`)
	}
	vendor = regexp.MustCompile(`(?i)[ \t]{2,}due:`).Split(vendor, 2)[0]
	in := invoice{
		Number:   invoiceNumber(first(`^\s*(?:invoice(?: +number)?|inv +no|inv *#)\s*[:#]?[ \t]*(INV[ -]?\d+|\d+)(?:[ \t]{2,}Date:[^\r\n]+)?[ \t]*\r?$`)),
		Vendor:   strings.TrimSpace(vendor),
		DueDate:  dueDate(first(`\b(?:due +date|due +dt|due):[ \t]*([^\r\n]+)`)),
		Currency: "USD",
	}
	warnings := map[string]bool{}
	declarations := currencyLabels.FindAllStringSubmatch(text, -1)
	if len(declarations) > 0 {
		in.Currency = strings.ToUpper(declarations[0][1])
		for _, d := range declarations[1:] {
			if strings.ToUpper(d[1]) != in.Currency {
				warnings["Conflicting currency declarations"] = true
			}
		}
	}
	normalizeMoney := func(raw string) string {
		normalized := strings.ToUpper(raw)
		if strings.Contains(normalized, "O") {
			warnings[fmt.Sprintf("Possible OCR substitution in money field %q", raw)] = true
		}
		return strings.ReplaceAll(normalized, "O", "0")
	}
	summary := regexp.MustCompile(`(?i)^\s*(subtotal|tax|sales tax|shipping|total|grand total)\b`)
	for _, row := range strings.Split(text, "\n") {
		if summary.MatchString(row) {
			continue
		}
		for _, pattern := range textLines {
			m := pattern.FindStringSubmatch(row)
			if m == nil {
				continue
			}
			reported := ""
			if len(m) > 4 {
				reported = normalizeMoney(m[4])
			}
			item, err := makeLine(m[1], m[2], normalizeMoney(m[3]), reported)
			if err != nil {
				return invoice{}, err
			}
			in.Lines = append(in.Lines, item)
			break
		}
	}
	var total string
	for _, match := range totalLabels.FindAllStringSubmatch(text, -1) {
		value := normalizeMoney(match[1])
		if total == "" {
			total = value
			continue
		}
		a, x := cents(total)
		b, y := cents(value)
		if x != nil || y != nil || a != b {
			warnings["Conflicting totals. Verify the effective revision with the issuer"] = true
		}
	}
	subtotal := normalizeMoney(first(`^\s*subtotal:[ \t]*(` + moneyText + `)`))
	tax := normalizeMoney(first(`^\s*(?:sales +)?tax(?:\s*\([0-9.]+%\))?:[ \t]*(` + moneyText + `)`))
	shipping := normalizeMoney(first(`^\s*shipping:[ \t]*(` + moneyText + `)`))
	for warning := range warnings {
		in.Warnings = append(in.Warnings, warning)
	}
	slices.Sort(in.Warnings)
	result, err := moneyFields(in, total, subtotal, tax, shipping)
	if err != nil {
		return invoice{}, err
	}
	return guard(result, text, "", "", "", true)
}
