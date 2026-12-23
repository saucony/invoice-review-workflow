package main

import (
	_ "embed"
	"encoding/json"
	"encoding/xml"
	"errors"
	"io"
	"math/big"
	"regexp"
	"slices"
	"strings"
	"time"
)

//go:embed source_policy.json
var sourcePolicy []byte
var rules struct {
	Cancelled, Unchanged, Voided, Sensitive, Pressure, Branch, Dates, Tax, Charges, Mixed, Repeated, Partial string
	Reference, Ambiguous, Unclear, References                                                                string
	OrderLabel                                                                                               string `json:"order_label"`
	OrderValue                                                                                               string `json:"order_value"`
	MoneySummary                                                                                             string `json:"money_summary"`
	XML                                                                                                      map[string][]string
	Addresses                                                                                                map[string]string
}
var cancelled, unchanged, pressure, orderRef, orderLabel, orderValue, moneySummary, ambiguous *regexp.Regexp

func init() {
	if json.Unmarshal(sourcePolicy, &rules) != nil {
		panic("invalid source policy")
	}
	cancelled = regexp.MustCompile(rules.Cancelled)
	unchanged = regexp.MustCompile(rules.Unchanged)
	pressure = regexp.MustCompile(rules.Sensitive)
	orderRef = regexp.MustCompile(rules.Reference)
	orderLabel = regexp.MustCompile(rules.OrderLabel)
	orderValue = regexp.MustCompile(rules.OrderValue)
	moneySummary = regexp.MustCompile(rules.MoneySummary)
	ambiguous = regexp.MustCompile(rules.Ambiguous)
}

// The standard JSON decoder otherwise accepts duplicate keys and silent nulls.
func checkJSON(text string) (string, error) {
	d := json.NewDecoder(strings.NewReader(text))
	d.UseNumber()
	var source strings.Builder
	var walk func(int, string) error
	walk = func(depth int, key string) error {
		if depth > 12 {
			return errors.New("invoice nesting exceeds limit")
		}
		t, err := d.Token()
		if err != nil {
			return err
		}
		switch t {
		case json.Delim('{'):
			seen := map[string]bool{}
			for d.More() {
				k, err := d.Token()
				name, ok := k.(string)
				if err != nil || !ok || seen[name] || name != strings.ToLower(strings.TrimSpace(name)) {
					return errors.New("duplicate or noncanonical JSON field")
				}
				seen[name] = true
				if err := walk(depth+1, name); err != nil {
					return err
				}
			}
			_, err = d.Token()
		case json.Delim('['):
			for d.More() {
				if err := walk(depth+1, key); err != nil {
					return err
				}
			}
			_, err = d.Token()
		case nil:
			if key != "address" && key != "due_date" && key != "date" {
				return errors.New("missing or malformed JSON value")
			}
		default:
			if value, ok := t.(string); ok {
				source.WriteString(value)
				source.WriteByte('\n')
			}
		}
		return err
	}
	if err := walk(0, ""); err != nil {
		return "", errors.New("duplicate or malformed JSON field. Verify the original")
	}
	if _, err := d.Token(); err != io.EOF {
		return "", errors.New("extra JSON input")
	}
	return source.String(), nil
}

// Check the shape before decoding. The standard XML decoder ignores unknown
// fields, which would otherwise allow an unsupported fee to vanish silently.
func checkXML(text string) (string, error) {
	d := xml.NewDecoder(strings.NewReader(text))
	type level struct {
		name  string
		seen  map[string]bool
		value strings.Builder
	}
	path := []*level{{seen: map[string]bool{}}}
	var decoded strings.Builder
	invalid := errors.New("unsupported or incomplete XML invoice field")
	for {
		token, err := d.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", invalid
		}
		parent := path[len(path)-1]
		switch t := token.(type) {
		case xml.StartElement:
			name := t.Name.Local
			allowed := slices.Contains(rules.XML[parent.name], name) || (parent.name == "" && name == "invoice")
			if !allowed || len(t.Attr) > 0 || t.Name.Space != "" || (parent.seen[name] && parent.name != "line_items") {
				return "", invalid
			}
			parent.seen[name] = true
			path = append(path, &level{name: name, seen: map[string]bool{}})
		case xml.CharData:
			if parent.name == "" || len(rules.XML[parent.name]) > 0 {
				if strings.TrimSpace(string(t)) != "" {
					return "", invalid
				}
			} else {
				parent.value.Write(t)
			}
		case xml.EndElement:
			if len(rules.XML[parent.name]) == 0 {
				value := strings.TrimSpace(parent.value.String())
				if value == "" {
					return "", invalid
				}
				decoded.WriteString(value)
				decoded.WriteByte('\n')
			}
			path = path[:len(path)-1]
		}
	}
	return decoded.String(), nil
}

var issueLabel = regexp.MustCompile(`(?im)^[ \t]*(?:date|dt|issue date|invoice date):[ \t]*([^\n\r]+)`)
var percentLabel = regexp.MustCompile(`(?i)\btax\s*\(([0-9.]+)%\)`)
var summaryField = regexp.MustCompile(`(?i)^(?:subtotal|shipping|total|grand total|(?:sales )?tax|amt|amount due)\b`)
var exactCurrency = regexp.MustCompile(`(?i)^(?:currency(?: code)?|invoice currency)[ \t]*:[ \t]*[A-Z]{3}$`)
var numericYear = regexp.MustCompile(`-[0-9O]{4}$`)
var ratePattern = regexp.MustCompile(`^(0|1)(\.[0-9]{1,6})?$`)
var singleLabels = []*regexp.Regexp{}

func init() {
	for _, label := range []string{"vendor|supplier|vndr", "due|due date|due dt", "subtotal", "shipping", `(?:sales )?tax(?:\s*\([^)]*\))?`, "date|dt|issue date|invoice date", "invoice(?: number)?|inv no|inv #"} {
		singleLabels = append(singleLabels, regexp.MustCompile(`(?im)^[ \t]*(?:`+label+`)[ \t]*[:#]`))
	}
}
func guard(in invoice, source, issued, rate, address string, text bool) (invoice, error) {
	if len(in.Lines) > 1000 {
		return invoice{}, errors.New("too many invoice lines")
	}
	warn := func(msg string) {
		for _, old := range in.Warnings {
			if old == msg {
				return
			}
		}
		in.Warnings = append(in.Warnings, msg)
	}
	if cancelled.MatchString(source) {
		warn(rules.Voided)
	}
	if pressure.MatchString(unchanged.ReplaceAllString(strings.ReplaceAll(source, "_", " "), "")) {
		warn(rules.Pressure)
	}
	var refs []string
	for _, m := range orderRef.FindAllStringSubmatch(source, -1) {
		refs = append(refs, m[1])
	}
	addRef := func(value string) {
		if m := orderValue.FindStringSubmatch(strings.TrimSpace(value)); m != nil {
			refs = append(refs, m[1])
		} else {
			warn(rules.References)
		}
	}
	if in.PurchaseOrder != "" {
		addRef(in.PurchaseOrder)
	}
	if text {
		for _, row := range strings.Split(source, "\n") {
			if m := orderLabel.FindStringSubmatch(row); m != nil {
				addRef(m[1])
			}
		}
	}
	if len(refs) > 0 {
		slices.Sort(refs)
		if refs[0] != refs[len(refs)-1] {
			warn(rules.References)
		}
		in.PurchaseOrder = "PO-" + refs[0]
	}
	vendor := strings.Join(strings.Fields(strings.ToLower(in.Vendor)), " ")
	if canonical, ok := aliases[vendor]; ok {
		vendor = canonical
	}
	if address != "" && rules.Addresses[vendor] != address {
		warn(rules.Branch)
	}
	if text {
		if m := issueLabel.FindStringSubmatch(source); len(m) > 0 {
			issued = numericYear.ReplaceAllStringFunc(strings.TrimSpace(m[1]), func(s string) string { return strings.ReplaceAll(s, "O", "0") })
		}
		for _, label := range singleLabels {
			if len(label.FindAllString(source, 2)) > 1 {
				warn(rules.Repeated)
			}
		}
		for _, row := range strings.Split(source, "\n") {
			row = strings.TrimSpace(row)
			if ambiguous.MatchString(row) && !exactCurrency.MatchString(row) {
				warn(rules.Unclear)
			}
			if moneySummary.MatchString(row) {
				continue
			}
			if strings.Contains(row, "$") {
				if strings.Count(row, "$") > 2 || !slices.ContainsFunc(textLines, func(p *regexp.Regexp) bool { return p.MatchString(row) }) {
					warn(rules.Partial)
				}
			} else if summaryField.MatchString(row) && strings.Contains(row, ":") {
				warn(rules.Partial)
			}
		}
	}
	if issued != "" {
		iso := dueDate(issued)
		if _, err := time.Parse(time.DateOnly, iso); err != nil || iso > in.DueDate {
			warn(rules.Dates)
		}
	}
	if in.Tax < 0 || in.Shipping < 0 {
		warn(rules.Charges)
	}
	if rate == "" {
		if m := percentLabel.FindStringSubmatch(source); len(m) > 0 {
			r, ok := new(big.Rat).SetString(m[1])
			if !ok || len(m[1]) > 8 {
				return invoice{}, errors.New("invalid tax rate")
			}
			rate = r.Quo(r, big.NewRat(100, 1)).FloatString(6)
		}
	}
	if rate != "" {
		if !ratePattern.MatchString(rate) {
			return invoice{}, errors.New("invalid tax rate")
		}
		r, ok := new(big.Rat).SetString(rate)
		if !ok || r.Cmp(big.NewRat(1, 1)) > 0 {
			return invoice{}, errors.New("invalid tax rate")
		}
		var base int64
		for _, l := range in.Lines {
			v, ok := l.amount()
			if !ok {
				return invoice{}, errors.New("line exceeds bounds")
			}
			base += v
		}
		if base > maxMoney || base < -maxMoney {
			return invoice{}, errors.New("subtotal exceeds bounds")
		}
		expected := (base*r.Num().Int64() + r.Denom().Int64()/2) / r.Denom().Int64()
		if expected != in.Tax {
			warn(rules.Tax)
		}
	}
	return in, nil
}
