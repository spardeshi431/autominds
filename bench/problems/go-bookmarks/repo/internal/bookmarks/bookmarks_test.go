package bookmarks_test

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"example.com/bookmarks/internal/bookmarks"
)

func do(t *testing.T, h http.Handler, method, path, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestCreateAndGet(t *testing.T) {
	h := bookmarks.NewRouter(bookmarks.NewStore())
	rec := do(t, h, "POST", "/bookmarks", `{"url":"https://go.dev","title":"Go"}`)
	if rec.Code != http.StatusCreated {
		t.Fatalf("create: got %d", rec.Code)
	}
	var b bookmarks.Bookmark
	if err := json.Unmarshal(rec.Body.Bytes(), &b); err != nil || b.ID != 1 || b.Title != "Go" {
		t.Fatalf("unexpected body %s", rec.Body.String())
	}
	if rec := do(t, h, "GET", "/bookmarks/1", ""); rec.Code != http.StatusOK {
		t.Fatalf("get: got %d", rec.Code)
	}
}

func TestCreateValidation(t *testing.T) {
	h := bookmarks.NewRouter(bookmarks.NewStore())
	for _, body := range []string{`{"url":"https://go.dev"}`, `{"title":"x"}`, `not json`} {
		if rec := do(t, h, "POST", "/bookmarks", body); rec.Code != http.StatusBadRequest {
			t.Errorf("%s: got %d, want 400", body, rec.Code)
		}
	}
}

func TestListAndDelete(t *testing.T) {
	h := bookmarks.NewRouter(bookmarks.NewStore())
	do(t, h, "POST", "/bookmarks", `{"url":"https://a.example","title":"A"}`)
	do(t, h, "POST", "/bookmarks", `{"url":"https://b.example","title":"B"}`)
	var list []bookmarks.Bookmark
	rec := do(t, h, "GET", "/bookmarks", "")
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil || len(list) != 2 {
		t.Fatalf("list: %s", rec.Body.String())
	}
	if rec := do(t, h, "DELETE", "/bookmarks/1", ""); rec.Code != http.StatusNoContent {
		t.Fatalf("delete: got %d", rec.Code)
	}
	if rec := do(t, h, "GET", "/bookmarks/1", ""); rec.Code != http.StatusNotFound {
		t.Fatalf("get deleted: got %d", rec.Code)
	}
	if rec := do(t, h, "DELETE", "/bookmarks/99", ""); rec.Code != http.StatusNotFound {
		t.Fatalf("delete missing: got %d", rec.Code)
	}
}
