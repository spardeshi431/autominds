package bookmarks

import (
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
)

// NewRouter wires the bookmark routes onto a new http.Handler.
func NewRouter(store *Store) http.Handler {
	h := &handlers{store: store}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /bookmarks", h.create)
	mux.HandleFunc("GET /bookmarks", h.list)
	mux.HandleFunc("GET /bookmarks/{id}", h.get)
	mux.HandleFunc("DELETE /bookmarks/{id}", h.remove)
	return mux
}

type handlers struct {
	store *Store
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeError(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}

func (h *handlers) create(w http.ResponseWriter, r *http.Request) {
	var in struct {
		URL   string `json:"url"`
		Title string `json:"title"`
	}
	if err := json.NewDecoder(r.Body).Decode(&in); err != nil {
		writeError(w, http.StatusBadRequest, "invalid JSON body")
		return
	}
	if strings.TrimSpace(in.URL) == "" || strings.TrimSpace(in.Title) == "" {
		writeError(w, http.StatusBadRequest, "url and title are required")
		return
	}
	writeJSON(w, http.StatusCreated, h.store.Add(in.URL, in.Title))
}

func (h *handlers) list(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, h.store.All())
}

func (h *handlers) get(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.Atoi(r.PathValue("id"))
	if err != nil {
		writeError(w, http.StatusNotFound, "bookmark not found")
		return
	}
	b, ok := h.store.Get(id)
	if !ok {
		writeError(w, http.StatusNotFound, "bookmark not found")
		return
	}
	writeJSON(w, http.StatusOK, b)
}

func (h *handlers) remove(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.Atoi(r.PathValue("id"))
	if err != nil || !h.store.Delete(id) {
		writeError(w, http.StatusNotFound, "bookmark not found")
		return
	}
	w.WriteHeader(http.StatusNoContent)
}
