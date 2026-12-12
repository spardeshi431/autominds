# Change request (from the organizers)

1. A note may have at most 10 tags: adding an 11th different tag rejects with an error whose
   message contains `too many tags` (re-adding a tag the note already has is still fine).
2. Add `tagCounts(): Promise<{ tag: string; count: number }[]>` to `src/tags.ts`: every tag in
   use with the number of notes that have it, most used first, ties by tag name ascending.
