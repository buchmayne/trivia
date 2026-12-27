# AI Drafts — isolated worker pilot (v2)

AI Drafts is a separate staff inbox, not a new manual editor. Give Pi the
question, evidence and any image bytes you are authorized to use. Ask for one
ZIP following the contract below, and check the result before advancing it.
The pilot does not generate, look up, verify, or download any image or source.

## Local handoff and review

From the isolated worktree, with its existing local Django worker configured:

```sh
python3.13 tools/worker_env.py migrate draft_house
python3.13 tools/worker_env.py stage-ai-draft draft_house --reviewer USERNAME /absolute/path/to/bundle.zip
python3.13 tools/worker_env.py stage-ai-draft draft_house --reviewer USERNAME --variant-of 5 /absolute/path/to/variant.zip
```

The launcher invokes `manage.py stage_ai_draft --reviewer USERNAME BUNDLE.zip`
with worker-local settings and forwards optional `--variant-of DRAFT_ID`.
The command requires a named active Django staff
user with **Add Question** and **Add Answer**. Use the printed URL or **Questions
→ AI Drafts**. Reviewers, including superusers, see only drafts assigned to
them. The Questions list link requires access to that list; a reviewer with
only the two add permissions can use the printed URL or inbox directly.

1. **Player** shows the prompt, the player asset, and any unkeyed Matching clues
   and bank. **Reveal** shows the keyed answers and reveal asset (or the player
   asset if no reveal asset was declared). **Open full-size image** loads the
   exact same private preview in a new tab. No re-attachment is required.
2. In Reveal, read each source and locator, check the answers and the visual
   credit/rights, and edit question wording, clues, keys, and question/item
   difficulty as needed. Rate what a player sees: 1 is very easy and 5 is very
   hard. Difficulty is an editorial rating, not points. Changing Matching keys
   on an unlinked draft updates their corresponding bank choices without
   reordering the bank. **Save edits** changes only the private draft.
   To correct a citation, a visual, category, or scoring, stage a corrected ZIP.
3. **Approve and add to question bank** applies the edits on the page and creates
   an ordinary unassigned Question and its Answers. This is a single approval,
   not a claim that any individual link was verified. A declared but absent
   asset shows **Needs visual** and blocks approval even if the other asset is
   present. Stage a complete bundle instead. Malformed assets and bundles are
   rejected before staging. Older pending drafts that fail the house rules show
   **Needs format**, with the rules to fix. Save a corrected editable prompt
   if applicable, or stage a corrected ZIP for format fields not in the form.
   Approval rechecks the format; existing approved receipts are unchanged.
   A missing or duplicate question type, or an
   ambiguous category name, shows **Needs setup** and also blocks approval.
   Correct the setup and reload the review. **Discard pending draft** removes
   only that inbox item and its staged images; approved receipts cannot be
   discarded. If someone has saved newer edits, reload before discarding.
4. The same review URL becomes an owner-only receipt with a snapshot of the
   keys, citations, ratings and credits at approval. It does not follow later
   edits to bank content, store image bytes, or grant access to the bank.
5. Staff with **View or Change Question** and **View or Change Answer** can open
   **Saved evidence** from AI Drafts (or the Questions list for staff without
   inbox access). This separate read-only view uses the Question and Answer
   metadata on current bank or assigned content. It works after a force reload
   or fresh fixture import even when there is no linked receipt. Receipts from
   before snapshots were added do not show current bank answers as a fallback.

## Canonical house templates for Pi

- **Guess the Data**: category `Guess the Data`, type `Multiple Open Ended`,
  and exact question text `Identify the data being shown on the map (5 Points).`.
  Use exactly one scored answer with `points: 5`, `total_points: 5`, and no
  answer bank (omit it or use `[]`). Declare `visuals.player` and
  `visuals.reveal` with `kind: "chart"` and bundle an image for each side. A
  correctly declared map can be staged with missing bytes for review, but
  cannot be approved until both are present. The reveal shows the answer even
  without an item clue. Do not use `Standard` for this template, or reuse this
  `Multiple Open Ended` support for any other category.
- **Matching**: four clues, four shuffled bank choices, one keyed answer per
  clue. Each item is worth exactly 1 point; the total is the sum (4). Difficulty
  does not change scoring. **Ranking** is not supported by staging; if added
  later, use the same 1-point-per-item rule and sum the total.
- For an open-ended category without a certified template, use **2–5 points**
  as authoring guidance, not a validation rule. This does not change the
  scoring of existing questions or add support for more question types.

## Difficulty variants

Use `--variant-of DRAFT_ID` to stage a new ZIP against a pending draft already
in the named reviewer's inbox. The app does not generate or rewrite the
variant. Have Pi change the **question** difficulty (1–5), keeping the same
type, exact category, total and item points, answer count, clue fields, and
visual sides/kinds. Keep each exact answer key in its original item slot for
all formats; do not reorder items. Keys are visible but locked in linked
reviews. Clue wording, evidence, and image bytes can change within the same
format. For Matching, the same bank choices can be shuffled independently
of the fixed item slots, provided the bank still validates.

The inbox shows each draft's own rating, and the variant links to the origin
and shows the old → new rating. Save and approval enforce the comparison
against the staging-time snapshot; they never update the original. The same
package and origin reopen the same variant/receipt, separate from any
unlinked copy. Newly linking an already-approved source is not supported:
older approval receipts do not contain the source structure. If an origin is
later approved its link still works; if discarded the snapshot remains and
the link is marked unavailable. If an older pending variant has no ordered
key snapshot, discard that variant and restage it against the pending origin.
Existing approved receipts are unchanged.

## ZIP and JSON contract

- Use a single regular ZIP file, at most **8 MiB + 64 KiB**, with one to three
  regular, unencrypted entries (stored or deflated). The only names are
  `draft.json` and optionally `player.png`, `reveal.png` (either image can use
  `.jpg`, `.jpeg`, or `.webp` instead; one file per side). Use lowercase fixed
  filenames at the ZIP root. No directories, alternate filenames or paths.
- `draft.json` is one UTF-8 object of at most **16,384 bytes**. Unknown and
  duplicate keys, nulls, markup, and quoted/decimal/Boolean numbers where
  integers are expected are not accepted. Omit unused optional keys.
- Required root fields: `version: 2`, `type` (`Standard`, `Matching`, or `Multiple Open Ended` only
  for `Guess the Data`),
  `category` (exact name, ≤150 characters, no path syntax), `text` (≤2,000),
  `total_points` (1–100), `difficulty` (1–5), and `answers`. Optional:
  `answer_bank` and `visuals`. The type must already exist and be unique at
  approval. A new category is created only on approval; an ambiguous category
  name is rejected.
- An answer has `answer_text` (key, ≤255), `points` (1–100), `difficulty` (1–5),
  `citation`, and optional `text` (≤1,000). Points must sum to `total_points`.
  Standard has one answer and no bank; put any player-facing clue into the
  question `text` (answer `text` is not a displayed Standard clue). Matching
  needs four distinct clues (`answers[].text`) and four distinct choices in
  `answer_bank` (each ≤255, no commas or line breaks). Every choice must be
  used exactly once as a key, in a different order, and each clue must not
  contain its own key.
- A `citation` is exactly `{publisher, url, locator}`. `publisher` is the link
  label (≤160); `locator` is the specific section/page/table (≤250). URLs are
  HTTP(S), ≤500 characters, without credentials. The editor opens them
  deliberately; the application never fetches them.
- `visuals` declares `player`, `reveal`, or both. Each declaration needs `kind`
  (`chart`, `existing_photo`, `generated_illustration`, or `screenshot`) and may
  include `credit` (≤250 characters, include creator and license/permission) and
  `source_url` (same URL rules; for provenance, never used as an image URL).
  `existing_photo` requires `credit`. Every packaged image needs a declaration;
  to require a visual, declare its side even if bytes are not ready. For a
  text-only draft omit `visuals` and both images.
- Each image must be static, match its extension, be ≤**4 MiB**, have no side
  over **6,000 px**, and contain at most **12 million pixels**. The loader
  validates and decodes it, applies orientation, and re-encodes pixels into
  metadata-free WebP (also capped at **4 MiB**). It does not extract the ZIP.
  Approval uses normal bank media storage and optimization with short,
  category-independent image keys under `question-bank/ai-drafts/`. Published
  files can be smaller than the full-size staging preview.

Synthetic example (`draft.json`, with a root `player.png`):

```json
{
  "version": 2,
  "type": "Standard",
  "category": "Example",
  "text": "What do the colors in this diagram represent?",
  "total_points": 1,
  "difficulty": 3,
  "answers": [{
    "answer_text": "Synthetic categories",
    "points": 1,
    "difficulty": 3,
    "citation": {
      "publisher": "Example archive",
      "url": "https://example.invalid/diagram",
      "locator": "Figure 1, legend"
    }
  }],
  "visuals": {"player": {"kind": "chart", "credit": "Synthetic editor example"}}
}
```

## Persistence, permissions, and pilot limits

- Staging is private DB data, limited to **20 pending drafts per reviewer**.
  Discard unwanted pending drafts to free slots. There is no bulk ingest or
  auto-expiry. The same canonical package for the same reviewer reopens its
  existing draft/receipt; a corrected package is a separate item. Save/approval
  checks the draft revision, and replaying approval cannot create another question.
- Draft previews are served only by authenticated, owner-scoped admin routes;
  edit, approval, and discard are CSRF-protected POSTs. Once approved, media is ordinary
  question bank media. Question/Answer editorial metadata is in the **content
  fixture**, not the manual editor, gameplay, or public API. Don't include
  confidential data. The content fixture exports references to approved files,
  not the files themselves, and never includes inbox rows, receipts or staged
  bytes. Keep the bank media in its normal storage across fixture reloads.
- This pilot does not change the live API's existing early answer/reveal URL
  exposure. The dedicated Player preview renders no keyed pairs or citations.
- Named admin routes (namespace `admin`): `quiz_aidraft_inbox`,
  `quiz_aidraft_review`, `quiz_aidraft_image`, `quiz_aidraft_edit`,
  `quiz_aidraft_approve`, `quiz_aidraft_discard`, `quiz_aidraft_evidence_index`
  and `quiz_aidraft_evidence_detail`, rooted at `/admin/quiz/ai-drafts/`.
  Saved evidence lives at `evidence/` and `evidence/<question_id>/`. Use `?view=reveal` on the
  review route for Reveal. Key smoke selectors use `data-testid`: `draft-row`,
  `draft-status`, `draft-player`, `draft-reveal`, `draft-preview`, `draft-image`,
  `draft-image-full`, `draft-question`, `draft-bank`, `draft-clues`, `draft-key`,
  `draft-citation`, `draft-credits`, `draft-missing-visual`, `draft-needs-setup`,
  `draft-needs-format`, `draft-variant`, `draft-difficulty`,
  `draft-editor`, `draft-save`, `draft-approve`, `draft-discard`, `draft-receipt`,
  `saved-evidence-link`, `saved-evidence-index` and `saved-evidence-detail`.
