package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const maxMoney = int64(1_000_000_000_000)
const vpLimit = int64(1_000_000)
const maxDocumentBytes = 2_000_000

type line struct {
	Name     string `json:"name"`
	Quantity int64  `json:"quantity"`
	Unit     int64  `json:"unit_cents"`
	Reported *int64 `json:"reported_cents"`
}

type invoice struct {
	Number        string   `json:"number"`
	Vendor        string   `json:"vendor"`
	DueDate       string   `json:"due_date"`
	Currency      string   `json:"currency"`
	Lines         []line   `json:"lines"`
	Total         int64    `json:"total_cents"`
	Subtotal      *int64   `json:"subtotal_cents"`
	Tax           int64    `json:"tax_cents"`
	Shipping      int64    `json:"shipping_cents"`
	Revision      string   `json:"revision"`
	PurchaseOrder string   `json:"purchase_order,omitempty"`
	VendorAddress string   `json:"vendor_address,omitempty"`
	Warnings      []string `json:"source_warnings"`
}

type finding struct {
	Code   string `json:"code"`
	Detail string `json:"detail"`
	Level  string `json:"level"`
}

var moneyPattern = regexp.MustCompile(`^\$?-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?$`)
var quantityPattern = regexp.MustCompile(`^-?[0-9]{1,8}$`)
var invoicePattern = regexp.MustCompile(`^(?:INV[-\s]*)?([0-9]+)$`)
var skuAnnotation = regexp.MustCompile(`(?i)\s+\(rush order\)$`)

func cents(value string) (int64, error) {
	value = strings.TrimSpace(value)
	if !moneyPattern.MatchString(value) {
		return 0, fmt.Errorf("invalid money value %q", value)
	}
	raw := strings.ReplaceAll(strings.TrimPrefix(value, "$"), ",", "")
	dollars, fraction, _ := strings.Cut(strings.TrimPrefix(raw, "-"), ".")
	units, err := strconv.ParseInt(dollars, 10, 64)
	if err != nil || units > maxMoney/100 {
		return 0, fmt.Errorf("money exceeds demo bounds")
	}
	part, _ := strconv.ParseInt((fraction + "00")[:2], 10, 64)
	total := units*100 + part
	if total > maxMoney {
		return 0, fmt.Errorf("money exceeds demo bounds")
	}
	if strings.HasPrefix(raw, "-") {
		total = -total
	}
	return total, nil
}

func quantity(raw string) (int64, error) {
	raw = strings.TrimSpace(raw)
	if !quantityPattern.MatchString(raw) {
		return 0, fmt.Errorf("expected integer quantity %q", raw)
	}
	return strconv.ParseInt(raw, 10, 64)
}

func sku(value string) string {
	name := skuAnnotation.ReplaceAllString(strings.TrimSpace(value), "")
	return strings.Join(strings.Fields(strings.ToLower(name)), "")
}

func invoiceNumber(number string) string {
	text := strings.ToUpper(strings.TrimSpace(number))
	found := invoicePattern.FindStringSubmatch(text)
	if len(found) > 0 {
		return "INV-" + found[1]
	}
	return text
}

func dueDate(value string) string {
	value = strings.TrimSpace(value)
	for _, format := range []string{"2006-01-02", "1/2/2006", "2-Jan-2006", "Jan 2 2006", "January 2, 2006"} {
		parsed, err := time.Parse(format, value)
		if err == nil {
			return parsed.Format(time.DateOnly)
		}
	}
	return value
}

func hash(raw []byte) string {
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func mustJSON(value any) []byte {
	data, err := json.Marshal(value)
	if err != nil {
		panic(err) // Finite, typed values only.
	}
	return data
}

func (in invoice) key() string {
	vendor := strings.Join(strings.Fields(strings.ToLower(in.Vendor)), " ")
	if canonical, ok := aliases[vendor]; ok {
		vendor = canonical
	}
	return string(mustJSON([]string{vendor, in.Number}))
}

func (in invoice) version() string {
	var signatures []string
	var subtotal int64
	for _, item := range in.Lines {
		calculated, _ := item.amount()
		subtotal += calculated
		reported := calculated
		if item.Reported != nil {
			reported = *item.Reported
		}
		signatures = append(signatures, string(mustJSON([]any{sku(item.Name), item.Quantity, item.Unit, reported})))
	}
	slices.Sort(signatures)
	if in.Subtotal != nil {
		subtotal = *in.Subtotal
	}
	return hash(mustJSON([]any{in.DueDate, in.Currency, subtotal, in.Tax, in.Shipping, in.Total, in.Revision, signatures}))
}

func (item line) amount() (int64, bool) {
	absoluteQuantity := max(item.Quantity, -item.Quantity)
	absoluteUnit := max(item.Unit, -item.Unit)
	if absoluteUnit != 0 && absoluteQuantity > maxMoney/absoluteUnit {
		return 0, false
	}
	return item.Quantity * item.Unit, true
}
