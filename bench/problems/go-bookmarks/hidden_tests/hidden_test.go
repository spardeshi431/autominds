package bookmarks_test

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"example.com/bookmarks/internal/bookmarks"
)

func hxRouter() http.Handler { return bookmarks.NewRouter(bookmarks.NewStore()) }

func hxDo(h http.Handler, method, path, body string) (int, map[string]any) {
	req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	var out map[string]any
	_ = json.Unmarshal(rec.Body.Bytes(), &out)
	return rec.Code, out
}

func hxCreate(t *testing.T, h http.Handler, url, title string, tags ...string) map[string]any {
	t.Helper()
	body := map[string]any{"url": url, "title": title}
	if tags != nil {
		body["tags"] = tags
	}
	raw, _ := json.Marshal(body)
	code, out := hxDo(h, "POST", "/bookmarks", string(raw))
	if code != http.StatusCreated {
		t.Fatalf("create %s: got %d %v", url, code, out)
	}
	return out
}

type hxPage struct {
	Items []map[string]any `json:"items"`
	Total int              `json:"total"`
	Page  int              `json:"page"`
	Size  int              `json:"size"`
}

func hxList(t *testing.T, h http.Handler, query string) hxPage {
	t.Helper()
	req := httptest.NewRequest("GET", "/bookmarks"+query, nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /bookmarks%s: got %d %s", query, rec.Code, rec.Body.String())
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(rec.Body.Bytes(), &raw); err != nil {
		t.Fatalf("GET /bookmarks%s: body is not an object: %s", query, rec.Body.String())
	}
	if string(raw["items"]) == "null" {
		t.Fatalf("GET /bookmarks%s: items is null", query)
	}
	var p hxPage
	if err := json.Unmarshal(rec.Body.Bytes(), &p); err != nil {
		t.Fatalf("GET /bookmarks%s: %v", query, err)
	}
	return p
}

func hxIDs(p hxPage) []int {
	ids := []int{}
	for _, it := range p.Items {
		ids = append(ids, int(it["id"].(float64)))
	}
	return ids
}

func hxEqual(a, b []int) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func hxSeed(t *testing.T, h http.Handler, n int) {
	t.Helper()
	for i := 1; i <= n; i++ {
		hxCreate(t, h, fmt.Sprintf("https://site%d.example", i), fmt.Sprintf("Site %d", i))
	}
}

func TestHiddenTagsStoredAndReturned(t *testing.T) {
	h := hxRouter()
	b := hxCreate(t, h, "https://go.dev", "Go", "lang", "Docs")
	tags, ok := b["tags"].([]any)
	if !ok || len(tags) != 2 || tags[0] != "lang" || tags[1] != "Docs" {
		t.Fatalf("create tags: %v", b["tags"])
	}
	code, got := hxDo(h, "GET", "/bookmarks/1", "")
	tags, ok = got["tags"].([]any)
	if code != 200 || !ok || len(tags) != 2 || tags[0] != "lang" {
		t.Fatalf("get tags: %d %v", code, got)
	}
}

func TestHiddenNoTagsIsEmptyArray(t *testing.T) {
	h := hxRouter()
	b := hxCreate(t, h, "https://a.example", "A")
	tags, ok := b["tags"].([]any)
	if !ok || len(tags) != 0 {
		t.Fatalf("create without tags: %v", b["tags"])
	}
	p := hxList(t, h, "")
	tags, ok = p.Items[0]["tags"].([]any)
	if !ok || len(tags) != 0 {
		t.Fatalf("list item tags: %v", p.Items[0]["tags"])
	}
}

func TestHiddenInvalidTagsRejected(t *testing.T) {
	h := hxRouter()
	for _, body := range []string{
		`{"url":"https://a.example","title":"A","tags":5}`,
		`{"url":"https://a.example","title":"A","tags":"x"}`,
		`{"url":"https://a.example","title":"A","tags":["ok",3]}`,
	} {
		code, out := hxDo(h, "POST", "/bookmarks", body)
		if code != 400 || out["error"] == nil {
			t.Errorf("%s: got %d %v", body, code, out)
		}
	}
	if p := hxList(t, h, ""); p.Total != 0 {
		t.Errorf("rejected bookmarks were stored, total=%d", p.Total)
	}
}

func TestHiddenListDefaultsAndShape(t *testing.T) {
	h := hxRouter()
	p := hxList(t, h, "")
	if p.Total != 0 || p.Page != 1 || p.Size != 10 || len(p.Items) != 0 {
		t.Fatalf("empty list: %+v", p)
	}
	hxSeed(t, h, 12)
	p = hxList(t, h, "")
	if p.Total != 12 || p.Page != 1 || p.Size != 10 || len(p.Items) != 10 {
		t.Fatalf("default page: total=%d page=%d size=%d items=%d", p.Total, p.Page, p.Size, len(p.Items))
	}
	if ids := hxIDs(p); ids[0] != 1 || ids[9] != 10 {
		t.Fatalf("order: %v", ids)
	}
}

func TestHiddenPagination(t *testing.T) {
	h := hxRouter()
	hxSeed(t, h, 12)
	p := hxList(t, h, "?page=2&size=5")
	if p.Total != 12 || p.Page != 2 || p.Size != 5 || !hxEqual(hxIDs(p), []int{6, 7, 8, 9, 10}) {
		t.Fatalf("page 2 size 5: %+v", p)
	}
	p = hxList(t, h, "?page=3&size=5")
	if !hxEqual(hxIDs(p), []int{11, 12}) {
		t.Fatalf("last page: %v", hxIDs(p))
	}
	p = hxList(t, h, "?page=9&size=5")
	if p.Total != 12 || p.Page != 9 || len(p.Items) != 0 {
		t.Fatalf("beyond last: %+v", p)
	}
}

func TestHiddenSizeClamped(t *testing.T) {
	h := hxRouter()
	hxSeed(t, h, 55)
	p := hxList(t, h, "?size=500")
	if p.Size != 50 || len(p.Items) != 50 || p.Total != 55 {
		t.Fatalf("clamp: size=%d items=%d total=%d", p.Size, len(p.Items), p.Total)
	}
	p = hxList(t, h, "?size=50&page=2")
	if len(p.Items) != 5 {
		t.Fatalf("page 2 of 50: %d items", len(p.Items))
	}
}

func TestHiddenInvalidPagingRejected(t *testing.T) {
	h := hxRouter()
	hxSeed(t, h, 3)
	for _, q := range []string{"?page=0", "?page=-1", "?page=abc", "?page=1.5", "?size=0", "?size=-3", "?size=abc"} {
		code, out := hxDo(h, "GET", "/bookmarks"+q, "")
		if code != 400 || out["error"] == nil {
			t.Errorf("%s: got %d %v", q, code, out)
		}
	}
}

func TestHiddenTagFilter(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://a.example", "A", "go", "web")
	hxCreate(t, h, "https://b.example", "B", "rust")
	hxCreate(t, h, "https://c.example", "C", "web")
	hxCreate(t, h, "https://d.example", "D")
	p := hxList(t, h, "?tag=web")
	if p.Total != 2 || !hxEqual(hxIDs(p), []int{1, 3}) {
		t.Fatalf("tag=web: %+v", p)
	}
	if p := hxList(t, h, "?tag=WEB"); p.Total != 0 {
		t.Fatalf("tag is case-sensitive, got total=%d", p.Total)
	}
	if p := hxList(t, h, "?tag=none"); p.Total != 0 || len(p.Items) != 0 {
		t.Fatalf("tag=none: %+v", p)
	}
}

func TestHiddenSearchQ(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://golang.org", "The Language")
	hxCreate(t, h, "https://example.com/page", "Learn GOPHERS")
	hxCreate(t, h, "https://rust-lang.org", "Rust")
	p := hxList(t, h, "?q=go")
	if p.Total != 2 || !hxEqual(hxIDs(p), []int{1, 2}) {
		t.Fatalf("q=go (url and title, case-insensitive): %+v", p)
	}
	p = hxList(t, h, "?q=LANGUAGE")
	if !hxEqual(hxIDs(p), []int{1}) {
		t.Fatalf("q=LANGUAGE: %v", hxIDs(p))
	}
	if p := hxList(t, h, "?q=zzz"); p.Total != 0 {
		t.Fatalf("q=zzz: %+v", p)
	}
}

func TestHiddenFiltersCombineWithPaging(t *testing.T) {
	h := hxRouter()
	for i := 1; i <= 7; i++ {
		tag := "odd"
		if i%2 == 0 {
			tag = "even"
		}
		hxCreate(t, h, fmt.Sprintf("https://n%d.example", i), fmt.Sprintf("Note %d", i), tag)
	}
	hxCreate(t, h, "https://other.example", "Other", "odd")
	p := hxList(t, h, "?tag=odd&q=note&size=2&page=2")
	if p.Total != 4 || p.Page != 2 || p.Size != 2 || !hxEqual(hxIDs(p), []int{5, 7}) {
		t.Fatalf("tag+q+paging: %+v ids=%v", p, hxIDs(p))
	}
}

func TestHiddenExistingEndpointsStillWork(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://a.example", "A")
	if code, _ := hxDo(h, "POST", "/bookmarks", `{"url":"https://b.example"}`); code != 400 {
		t.Errorf("missing title: got %d", code)
	}
	if code, _ := hxDo(h, "DELETE", "/bookmarks/1", ""); code != 204 {
		t.Errorf("delete: got %d", code)
	}
	if code, out := hxDo(h, "GET", "/bookmarks/1", ""); code != 404 || out["error"] == nil {
		t.Errorf("get deleted: got %d %v", code, out)
	}
}

// ---- change request ----

func TestHiddenDuplicateURLConflict(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://dup.example", "First")
	code, out := hxDo(h, "POST", "/bookmarks", `{"url":"https://dup.example","title":"Second"}`)
	if code != 409 || out["error"] == nil {
		t.Fatalf("duplicate: got %d %v", code, out)
	}
	if p := hxList(t, h, ""); p.Total != 1 {
		t.Fatalf("duplicate was stored, total=%d", p.Total)
	}
}

func TestHiddenDuplicateURLIsExactMatch(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://dup.example", "First")
	hxCreate(t, h, "https://DUP.example", "Different case")
	hxCreate(t, h, "https://dup.example/", "Trailing slash")
	if p := hxList(t, h, ""); p.Total != 3 {
		t.Fatalf("exact-match uniqueness: total=%d", p.Total)
	}
}

func TestHiddenURLReusableAfterDelete(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://dup.example", "First")
	if code, _ := hxDo(h, "POST", "/bookmarks", `{"url":"https://dup.example","title":"X"}`); code != 409 {
		t.Fatalf("duplicate before delete: got %d", code)
	}
	if code, _ := hxDo(h, "DELETE", "/bookmarks/1", ""); code != 204 {
		t.Fatalf("delete: got %d", code)
	}
	b := hxCreate(t, h, "https://dup.example", "Again")
	if b["id"].(float64) == 1 {
		t.Fatalf("ids must not be reused")
	}
}

func TestHiddenMaxFiveTags(t *testing.T) {
	h := hxRouter()
	hxCreate(t, h, "https://five.example", "Five", "a", "b", "c", "d", "e")
	six := `{"url":"https://six.example","title":"Six","tags":["a","b","c","d","e","f"]}`
	code, out := hxDo(h, "POST", "/bookmarks", six)
	if code != 400 || out["error"] == nil {
		t.Fatalf("six tags: got %d %v", code, out)
	}
	if p := hxList(t, h, ""); p.Total != 1 {
		t.Fatalf("six-tag bookmark was stored, total=%d", p.Total)
	}
	// a rejected request must not burn the url
	hxCreate(t, h, "https://six.example", "Six", "a")
}
