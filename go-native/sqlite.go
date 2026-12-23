package main

/*
#cgo LDFLAGS: -lsqlite3
#include <sqlite3.h>
#include <stdlib.h>

static int bind_copy(sqlite3_stmt *stmt, int index, const char *value, int len) {
    return sqlite3_bind_text(stmt, index, value, len, SQLITE_TRANSIENT);
}
*/
import "C"

import (
	_ "embed"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"unsafe"
)

//go:embed ledger.sql
var schema string

//go:embed demo.sql
var demoData string

type database struct{ conn *C.sqlite3 }

func openDatabase(path string) (*database, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return nil, err
	}
	file := C.CString(path)
	defer C.free(unsafe.Pointer(file))
	db := new(database)
	result := C.sqlite3_open_v2(file, &db.conn, C.SQLITE_OPEN_READWRITE|C.SQLITE_OPEN_CREATE, nil)
	if result != C.SQLITE_OK {
		err := db.error()
		db.close()
		return nil, err
	}
	C.sqlite3_busy_timeout(db.conn, 10000)
	if err := db.script(schema + "\n" + demoData); err != nil {
		db.close()
		return nil, err
	}
	return db, nil
}

func (db *database) error() error {
	return errors.New(C.GoString(C.sqlite3_errmsg(db.conn)))
}

func (db *database) close() {
	if db.conn != nil {
		C.sqlite3_close(db.conn)
	}
}

func (db *database) script(query string) error {
	command := C.CString(query)
	defer C.free(unsafe.Pointer(command))
	if C.sqlite3_exec(db.conn, command, nil, nil, nil) != C.SQLITE_OK {
		return db.error()
	}
	return nil
}

func (db *database) run(query string, values []any, scan func(*C.sqlite3_stmt)) error {
	command := C.CString(query)
	defer C.free(unsafe.Pointer(command))
	var stmt *C.sqlite3_stmt
	if C.sqlite3_prepare_v2(db.conn, command, -1, &stmt, nil) != C.SQLITE_OK {
		return db.error()
	}
	defer C.sqlite3_finalize(stmt)
	if int(C.sqlite3_bind_parameter_count(stmt)) != len(values) {
		return errors.New("SQLite parameter count does not match")
	}
	for i, value := range values {
		position := C.int(i + 1)
		var result C.int
		switch value := value.(type) {
		case string:
			raw := C.CString(value)
			result = C.bind_copy(stmt, position, raw, C.int(len(value)))
			C.free(unsafe.Pointer(raw))
		case int64:
			result = C.sqlite3_bind_int64(stmt, position, C.sqlite3_int64(value))
		default:
			return fmt.Errorf("unsupported SQLite parameter type %T", value)
		}
		if result != C.SQLITE_OK {
			return db.error()
		}
	}
	for {
		switch C.sqlite3_step(stmt) {
		case C.SQLITE_ROW:
			if scan != nil {
				scan(stmt)
			}
		case C.SQLITE_DONE:
			return nil
		default:
			return db.error()
		}
	}
}

func (db *database) exec(query string, values ...any) error {
	return db.run(query, values, nil)
}

func (db *database) rows(query string, values ...any) ([][]any, error) {
	results := [][]any{}
	err := db.run(query, values, func(stmt *C.sqlite3_stmt) {
		count := int(C.sqlite3_column_count(stmt))
		row := make([]any, count)
		for i := range row {
			c := C.int(i)
			switch C.sqlite3_column_type(stmt, c) {
			case C.SQLITE_INTEGER:
				row[i] = int64(C.sqlite3_column_int64(stmt, c))
			case C.SQLITE_TEXT:
				row[i] = C.GoStringN((*C.char)(unsafe.Pointer(C.sqlite3_column_text(stmt, c))), C.sqlite3_column_bytes(stmt, c))
			}
		}
		results = append(results, row)
	})
	return results, err
}

func (db *database) inTransaction() bool { return C.sqlite3_get_autocommit(db.conn) == 0 }

func (db *database) transaction(work func() error) error {
	if err := db.exec("BEGIN IMMEDIATE"); err != nil {
		return err
	}
	defer func() { _ = db.exec("ROLLBACK") }()
	if err := work(); err != nil {
		return err
	}
	return db.exec("COMMIT")
}
