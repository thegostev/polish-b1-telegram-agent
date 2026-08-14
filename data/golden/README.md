# Golden set — verified Polish corrections

`corrections.jsonl` is the benchmark that picks the grading model (T-08 / FYR-194) and then
becomes the **monthly drift check** described in the setup doc's guardrail 6. It outlives the
issue that created it.

A wrong "correct" answer in this file is worse than no file at all: it silently picks the
wrong model, and a wrong correction becomes a card that gets drilled for 90 days and shows
up as a fossilised error in front of an examiner. Treat every line as load-bearing.

## What is in it

26 records: **21 error sentences** (exactly one target error each) and **5 clean controls**
that are already correct Polish and must **not** be changed. The controls are the whole point
of the false-correction score in FYR-194 — without them a grader that "fixes" `słucham
muzyki` into `słucham muzykę` scores the same as one that leaves it alone.

Difficulty is held at B1 (research doc 03): short everyday sentences, no B2+ vocabulary.
The interference target is Ukrainian → Polish (research doc 04: 67.8% of errors in the
862-essay corpus are inflectional), with the one Russian-shaped `dywan`/`диван` false friend
kept because the setup doc names it.

### Coverage

| `error_type`   | n  | what it is |
|----------------|----|------------|
| `rekcja`       | 7  | verb/preposition governs a different case than the Ukrainian cognate |
| `case`         | 4  | wrong case for a non-government reason (preposition, negation, predicate) |
| `false_friend` | 5  | wrong lexeme borrowed from Ukrainian/Russian |
| `orthography`  | 3  | rz/ż, ó/u, ch/h |
| `gender`       | 1  | Polish gender differs from the Ukrainian cognate |
| `aspect`       | 1  | perfective/imperfective misuse |
| `none`         | 5  | clean controls |

The setup doc's five named traps: `rekcja-sluchac-gen` (słucham muzyki), `ff-dywan-kanapa`
(dywan ≠ диван), `ff-meta-cel` (meta vs cel), plus two more rekcja traps —
`rekcja-uczyc-sie-gen` (uczyć się + genitive vs Ukrainian accusative) and `rekcja-szukac-gen`
(szukać + genitive vs Ukrainian accusative). Three of the five also have a matching control
(`control-sluchac-gen`, `control-dywan`, `control-cel`) so the drift check can tell a real
fix from an over-correction on the same words.

## Format

JSONL, one record per line, UTF-8, not YAML. Reasons: a new sentence is a one-line append, so
git diffs stay per-record and two lanes adding sentences do not conflict on indentation; a
truncated write breaks exactly one line and the loader catches it; and it matches how the
`llm_calls` log is already shaped, so the benchmark runner can stream it.

```jsonc
{
  "id": "rekcja-sluchac-gen",          // stable slug, unique across the file
  "input": "Wieczorem słucham polską muzykę.",
  "corrected": "Wieczorem słucham polskiej muzyki.",
  "error_type": "rekcja",              // controlled vocab, see below
  "tags": ["setup-doc-trap", "ua-interference"],
  "explanation_pl": "…",               // short, B1-level
  "explanation_en": "…",
  "sources": ["https://wsjp.pl/…"],    // URLs actually fetched and checked
  "notes": "…"                          // ambiguity, contested calls, why this wording
}
```

`error_type` vocabulary (defined in `babciobot/golden.py`, `ErrorType`):
`rekcja`, `case`, `false_friend`, `aspect`, `orthography`, `gender`, `none`.
`none` means a control: `corrected` must equal `input`.

## Loading it

Never parse the file by hand — the loader is the schema gate:

```python
from babciobot.golden import load_golden_set

for record in load_golden_set():
    if record.is_control:
        ...  # a grader that changes this sentence scores a false correction
```

`load_golden_set()` raises `GoldenSetError` on a missing file, a bad line, a schema
violation, or duplicate ids. `tests/unit/test_golden.py` runs it against the committed file on
every test run.

## Verification standard (guardrail 1)

Every non-control record cites at least one URL that was **actually fetched and read** while
writing the record. Preference order:

1. **[wsjp.pl](https://wsjp.pl/)** — Wielki słownik języka polskiego PAN. For rekcja, the
   citation must be the sense page whose *Składnia* block spells out the government, e.g.
   `Rz żywotny + słuchać + KOGO/CZEGO`. Read `KOGO/CZEGO` as genitive, `KOGO/CO` as
   accusative, `KOMU` dative, `CZYM` instrumental — WSJP writes the case as a question form,
   not a label.
2. **[pl.wiktionary.org](https://pl.wiktionary.org/)** — used for declension/conjugation
   tables and for lexical definitions of the false-friend pairs.
3. **[sjp.pwn.pl/poradnia](https://sjp.pwn.pl/poradnia/)** — used where the rule is
   syntactic rather than lexical (genitive of negation).

Recall is not verification. If a claim cannot be pinned to one of these, the sentence is cut
rather than shipped.

## Re-running it as the monthly drift check (guardrail 6)

On the 1st of each month (next: 1 September, then 1 October):

1. `git pull`, then run the FYR-194 benchmark harness over `corrections.jsonl` with the
   **currently configured** grading and correction models from `config.toml`.
2. Compare against the previous month's stored result.
3. Two signals matter, in this order:
   - **A control that is now "corrected".** The grader marked correct Polish wrong. This is
     the heaviest failure and almost always means something drifted — a prompt edit, a model
     version bump, or context leaking between calls.
   - **A previously-passing error sentence that is now missed.**
4. Any regression: check `git log` for prompt/config changes since the last run before
   blaming the model. If the model moved, the fallback named in T-08 takes over and the
   change is recorded in the ticket.

The file itself is frozen between runs. Changing a sentence because a model disagrees with it
defeats the purpose; if a model's objection looks right, it goes to the `#zapytać-polaka`
escalation list (guardrail 7) and only a native-speaker ruling changes the file.

## Adding a sentence

The bar is the same as the original 26. Do not lower it to make a category look fuller.

1. **One error per sentence.** If the fix touches two independent things, split it — the
   exception is agreement that the fix *forces* (correcting `metą` → `celem` also flips
   `moją główną` → `moim głównym`); say so in `notes`.
2. **B1 vocabulary and B1 topics only.** Everyday life, 8–12 words, no subordinate-clause
   towers.
3. **The intended meaning must be unambiguous from the sentence itself**, especially for
   false friends — `ff-dywan-kanapa` uses `stoi ... z miękkim oparciem` precisely so that
   "carpet" cannot be the intended reading. Check this the hard way: write out the *smallest*
   edit that makes the input correct without touching the false friend. If that edit exists
   (`stoi` → `leży` did, before `oparcie` was added), the sentence is not forcing the target
   and a correct grader would be scored as a miss.
4. **Verify, then cite.** Fetch the source, read the entry, put its URL in `sources`. For
   rekcja the URL must be the entry that states the case, not a general dictionary landing
   page.
5. **Check the input is actually wrong**, not just unusual. Idioms are the trap here:
   `iść za chlebem` is a real Polish idiom, which is why `rekcja-po-cel-acc` uses `mleko`.
6. **Add a control** if the new sentence teaches a rule a grader could over-apply — but the
   control must not be a near-paraphrase of the error sentence. A control that differs from
   its error sentence by a word or two is answered by priming rather than by grammar; use a
   different verb and a different noun in the same construction (`control-genitive-negation`
   uses `nie piję mocnej kawy` against `nie mam czasu`).
7. Give it a stable `id`; never renumber or reuse an old one — benchmark history is keyed on
   it.
8. Run `/tmp/venv312/bin/python -m pytest tests/unit -q`.

## Known caveats

Recorded here rather than buried in `notes`:

- **`rekcja-potrzebowac-gen`** is not Ukrainian interference — Ukrainian `потребувати` also
  takes the genitive. It is kept as a general B1 rekcja check because the accusative is the
  common learner default.
- **`aspect-habitual-present`** is likewise not Ukrainian-specific; Ukrainian aspect behaves
  the same way. It is in because aspect is a separately graded category in the official B1
  grammar spec. Its citation is indirect but factual: Wiktionary's conjugation table for
  `napisać` has no present-tense row at all.
- **`case-do-genitive`** does not use wsjp.pl: WSJP has no standalone case-labelled entry for
  the preposition `do`, and the pl.wiktionary `do` entry is marked `{{nieodm}}` with an empty
  `{{składnia}}`, so neither states the case. The citation is SJP PWN's `do-` entry instead,
  which states it directly: *"połączenie przyimka do z rzeczownikiem w dopełniaczu"*. An
  earlier version cited it sideways, via `uczęszczać + do CZEGO`; that was below the bar.
- No source disagreed with any correction in this set. If one ever does, the record must say
  so explicitly and the item should be considered for removal rather than left contested.
