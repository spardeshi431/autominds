# Change request (from the organizers)

Product update: a member may hold **at most 3 active loans** at the same time.
`POST /api/loans/` for a member who already has 3 active (not returned) loans responds
**409** with `{"detail": "<message>"}` and creates no loan. Returning a loan frees a slot, so the
member can borrow again. The limit is per member: other members are unaffected. Everything else
in the loans contract is unchanged.
