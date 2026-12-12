// Package bookmarks implements a small in-memory bookmark store and its HTTP API.
package bookmarks

import "sync"

// Bookmark is a saved link.
type Bookmark struct {
	ID    int    `json:"id"`
	URL   string `json:"url"`
	Title string `json:"title"`
}

// Store is a concurrency-safe in-memory collection of bookmarks.
type Store struct {
	mu     sync.RWMutex
	nextID int
	items  []Bookmark
}

// NewStore returns an empty store.
func NewStore() *Store {
	return &Store{nextID: 1}
}

// Add stores a new bookmark and returns it with its assigned id.
func (s *Store) Add(url, title string) Bookmark {
	s.mu.Lock()
	defer s.mu.Unlock()
	b := Bookmark{ID: s.nextID, URL: url, Title: title}
	s.nextID++
	s.items = append(s.items, b)
	return b
}

// All returns every bookmark in creation order.
func (s *Store) All() []Bookmark {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]Bookmark, len(s.items))
	copy(out, s.items)
	return out
}

// Get returns the bookmark with the given id.
func (s *Store) Get(id int) (Bookmark, bool) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	for _, b := range s.items {
		if b.ID == id {
			return b, true
		}
	}
	return Bookmark{}, false
}

// Delete removes the bookmark with the given id and reports whether it existed.
func (s *Store) Delete(id int) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, b := range s.items {
		if b.ID == id {
			s.items = append(s.items[:i], s.items[i+1:]...)
			return true
		}
	}
	return false
}
