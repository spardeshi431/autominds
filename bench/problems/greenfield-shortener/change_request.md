# Change request (from the organizers)

Reject non-http(s) URLs: `POST /shorten` with a `url` whose scheme is not `http` or `https`
(e.g. `ftp://x`, `javascript:alert(1)`, `not a url`) must respond 400 and create no code.
