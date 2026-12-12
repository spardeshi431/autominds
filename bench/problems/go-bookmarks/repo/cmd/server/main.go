package main

import (
	"log"
	"net/http"
	"os"

	"example.com/bookmarks/internal/bookmarks"
)

func main() {
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	store := bookmarks.NewStore()
	log.Printf("listening on :%s", port)
	log.Fatal(http.ListenAndServe(":"+port, bookmarks.NewRouter(store)))
}
