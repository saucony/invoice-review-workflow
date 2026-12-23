package main

import (
	_ "embed"
	"encoding/json"
	"errors"
	"maps"
	"strings"
)

//go:embed version.sql
var versionQuery string

//go:embed commerce.sql
var orderQuery string

//go:embed aliases.json
var aliasData []byte

//go:embed controls.json
var controlData []byte
var aliases, controls map[string]string

func init() {
	if json.Unmarshal(aliasData, &aliases) != nil || json.Unmarshal(controlData, &controls) != nil {
		panic("invalid purchase policy")
	}
}

type orderEvidence struct {
	Key       string           `json:"business_key,omitempty"`
	Supplier  string           `json:"supplier_id"`
	Payee     string           `json:"payee_id"`
	PO        string           `json:"po"`
	Receiving string           `json:"receiving_id"`
	Ordered   json.RawMessage  `json:"ordered"`
	Received  map[string]int64 `json:"received"`
	Status    string           `json:"status"`
}
type priceBand struct {
	Product string
	Cents   int64
}

func (e orderEvidence) compare(in invoice) (string, error) {
	var terms [][3]json.RawMessage
	if json.Unmarshal(e.Ordered, &terms) != nil {
		return "", errors.New("invalid order terms")
	}
	prices := map[priceBand]int64{}
	units := map[string]int64{}
	for _, item := range in.Lines {
		product := sku(item.Name)
		units[product] += item.Quantity
		if strings.HasSuffix(strings.ToLower(strings.TrimSpace(item.Name)), " (rush order)") {
			product += ":rush"
		}
		prices[priceBand{product, item.Unit}] += item.Quantity
	}
	if len(terms) != len(prices) {
		return "order_lines", nil
	}
	for _, term := range terms {
		var band priceBand
		var q int64
		if json.Unmarshal(term[0], &band.Product) != nil || json.Unmarshal(term[1], &band.Cents) != nil || json.Unmarshal(term[2], &q) != nil || q <= 0 {
			return "", errors.New("invalid purchase line")
		}
		if prices[band] != q {
			return "order_lines", nil
		}
		delete(prices, band)
	}
	if e.Receiving != "" && !maps.Equal(units, e.Received) {
		return "delivery_mismatch", nil
	}
	return "", nil
}

func (db *database) matchOrder(in invoice) (orderEvidence, []finding, error) {
	rows, err := db.rows(orderQuery, in.key(), in.Currency, in.DueDate, in.Tax, in.Shipping, in.PurchaseOrder, in.VendorAddress)
	e := orderEvidence{Status: "unknown_supplier"}
	if err != nil {
		return e, nil, err
	}
	if len(rows) == 1 {
		r := rows[0]
		e.Supplier, e.Payee, e.PO, e.Receiving = r[0].(string), r[1].(string), r[2].(string), r[3].(string)
		e.Ordered = json.RawMessage(r[4].(string))
		if json.Unmarshal([]byte(r[5].(string)), &e.Received) != nil {
			return e, nil, errors.New("invalid goods receipt")
		}
		e.Status = r[6].(string)
		if e.Status == "inventory" {
			e.Key = in.key()
			return e, nil, nil
		}
		if e.Status == "" || e.Status == "ordered" {
			e.Status, err = e.compare(in)
			if err == nil && e.Status == "" && e.Receiving == "" {
				e.Status, e.Key = "ordered", in.key()
				return e, nil, nil
			}
			if err != nil {
				return e, nil, err
			}
		}
	}
	if e.Status != "" {
		return e, []finding{{e.Status, controls[e.Status], "review"}}, nil
	}
	e.Status = "matched"
	return e, nil, nil
}

//go:embed related.json
var relatedJSON []byte
var relatedFiles map[string][]string

func init() {
	if hash(relatedJSON) != "489d9830793ee95cf756482d1865952023a0e2ad32318dd7c626dcba841f27d2" || json.Unmarshal(relatedJSON, &relatedFiles) != nil {
		panic("invalid revision index")
	}
}
