# Change request (from the organizers)

1. Bookmark URLs must be unique. `POST /bookmarks` with a `url` that exactly equals (string
   comparison, case-sensitive) the url of an existing bookmark responds 409 with
   `{"error": ...}` and creates nothing. Once a bookmark is deleted, its url may be used again.
2. A bookmark may have at most 5 tags. `POST /bookmarks` with more than 5 tags responds 400
   with `{"error": ...}` (exactly 5 is fine).
