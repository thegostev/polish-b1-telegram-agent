# telc Język polski B1·B2 Szkoła — kryteria oceny części „Pisanie"

**Provenance.** Verbatim extract from the official telc mock exam
`uebungstest_polnisch.pdf` ("Egzamin próbny 1 — Język polski B1·B2 Szkoła",
© telc GmbH, Frankfurt a. M., 2013, re-published 2023), obtained from the free
ZIP at
<https://www.telc.net/fileadmin/user_upload/mock_exams/Polnisch/Polnisch_B1_B2_Schule.zip>.
Booklet pages 33–34 (criteria and descriptors) and page 37 (points → CEFR band).
Extracted 2026-08-13 for FYR-194 with `pdftotext -layout`; whitespace and table
layout reflowed by hand, wording untouched.

The PDF and MP3 themselves are **not** committed (size + unclear licensing) —
only the criteria text the grader needs, quoted for the purpose of grading
against the official rubric. See `PROVENANCE.md`.

This file is the **ground truth pasted into the grading system prompt**
(setup-doc guardrail 5: ground the grader in the actual rubric text, never in
model memory). It supersedes the state-exam rubric (30 points, 3 criteria,
165–175 word counts), which is obsolete per T-11.

---

## Kryteria oceny dla części „Pisanie" (s. 33)

> Praca zdającego w module testowym „Pisanie" oceniana jest zgodnie z czterema
> kryteriami. „Wykonanie zadania" dotyczy treści tekstu, podczas gdy
> „Kompozycja", „Poprawność" i „Słownictwo" dotyczą języka, jakiego użył piszący.
> Kryteria te oparte są na wymaganiach, które podaje dla każdego poziomu
> Europejski system opisu kształcenia językowego.

| Treść | Język |
| --- | --- |
| I Wykonanie zadania | II Kompozycja |
| | III Poprawność |
| | IV Słownictwo |

Each criterion is worth 0–5 points; 4 × 5 = **20 points total**.

## I Wykonanie zadania — treść (s. 33)

> Moduł testowy „Pisanie" składa się z krótkiego opisu zadania oraz trzech
> punktów wytycznych, które zdający powinien uwzględnić w swojej pracy. Na
> marginesie po prawej stronie arkusza odpowiedzi sprawdzający wskazuje miejsce
> każdego punktu w tekście oraz sposób jego ujęcia:
>
> - jasno, szczegółowo i zgodnie z zadaniem (ujęty właściwie) → **++**
> - zrozumiale i zgodnie z zadaniem (ujęty zrozumiale) → **+**
> - jest mało zrozumiały lub nie jest wcale ujęty (ujęty niewłaściwie) → **Ø**
>
> Następnie przyznaje się oceny zgodnie z następującą tabelą:

| Punkty | Opis | Możliwa kombinacja ocen za trzy punkty wytyczne |
| --- | --- | --- |
| 5 punktów | Wszystkie punkty wytyczne zostały właściwie ujęte | `++ , ++ , ++` |
| 4 punkty | Dwa punkty wytyczne zostały właściwie ujęte | `++ , ++ , +` |
| 3 punkty | Wszystkie punkty wytyczne zostały zrozumiale ujęte | `++ , + , +` — `++ , ++ , Ø` — `+ , + , +` |
| 2 punkty | Dwa punkty wytyczne zostały zrozumiale ujęte albo tylko jeden punkt wytyczny został właściwie ujęty | `++ , + , Ø` — `++ , Ø , Ø` — `+ , + , Ø` |
| 1 punkt | Tylko jeden punkt wytyczny został zrozumiale ujęty | `+ , Ø , Ø` |
| 0 punktów | Żaden punkt wytycznych nie został zrozumiale ujęty | `Ø , Ø , Ø` |

Zero rule (footnote, s. 33), verbatim:

> W przypadkach, gdy tekst napisany przez zdającego nie ma związku z zadanym
> tematem, kryteria II, III i IV muszą również zostać ocenione na zero punktów.
> Jeżeli zadanie zostało tylko niewłaściwie zrozumiane, kryterium I ocenia się
> na zero punktów, ale język zdającego (kryteria II–IV) ocenia się w zwykły
> sposób.

## Kryteria językowe II–IV — deskryptory poziomów (s. 34)

### II Kompozycja

- **B2**: „Potrafi wyrażać się w sposób przekonujący, jasny i uprzejmy stosując
  formalny lub nieformalny rejestr wypowiedzi – odpowiednio do sytuacji. Potrafi
  używać pewnej liczby wskaźników zespolenia tekstu, by łączyć wypowiedzi w
  klarowną, spójną całość. Potrafi stworzyć dobrze zbudowany tekst. Potrafi
  przestrzegać norm dotyczących struktury i podziału tekstu."
- **B1**: „Potrafi używać szerokiego zakresu funkcji językowych i reagować na nie
  korzystając z powszechnych form komunikacji (np. form grzecznościowych).
  Potrafi łączyć proste odrębne elementy w całościowy linearny tekst."
- **A2**: „Potrafi używać prostych funkcji językowych, takich jak wymiana
  informacji w prosty sposób, formułowanie prostych próśb, wyrażanie opinii i
  poglądów. Potrafi używać najpospolitszych spójników (i, lecz, dlatego że) w
  celu łączenia prostych zdań i grup słów."

### III Poprawność

- **B2**: „Wykazuje stosunkowo wysoki stopień kontroli gramatycznej. Nie popełnia
  błędów, które prowadzą do nieporozumień. Nie popełnia błędów systemowych,
  chociaż mogą pojawić się »potknięcia«. Ortografia i interpunkcja są dość
  poprawne, chociaż mogą pojawić się oznaki wpływu języka ojczystego."
- **B1**: „Ogólnie rzecz biorąc, posiada wysoki poziom opanowania struktur
  gramatycznych, pomimo zauważalnych wpływów języka ojczystego. Błędy pojawiają
  się, ale jasne jest, co osoba próbuje wyrazić. Ortografia, interpunkcja i
  układ tekstu są wystarczająco poprawne, aby można go było na bieżąco
  rozumieć."
- **A2**: „Potrafi poprawnie używać prostych struktur, jednak nadal
  systematycznie popełnia podstawowe błędy, np. w formach czasowników. Mimo to
  generalnie wiadomo, co chce powiedzieć. Potrafi dość poprawnie napisać krótkie
  słowa znajdujące się w zasobie ustnym słownictwa danej osoby."

### IV Słownictwo

- **B2**: „Potrafi używać szerokiego zakresu słownictwa. Potrafi różnicować
  sformułowania, choć braki leksykalne mogą wciąż powodować omówienia i parafrazy.
  Poprawność leksykalna jest na ogół na wysokim poziomie, chociaż mogą pojawić
  się niewłaściwe słowa, niezakłócające jednak komunikacji."
- **B1**: „Potrafi używać wystarczającego zakresu słownictwa do prowadzenia
  rozmowy na większość tematów związanych z codziennym życiem, chociaż potrzebne
  są omówienia w celu wyjaśnienia kwestii. Prezentuje dobry zasób słownictwa,
  mimo że nadal popełnia podstawowe błędy, gdy próbuje wyrazić bardziej złożone
  myśli."
- **A2**: „Potrafi używać wystarczającego zakresu słownictwa do prowadzenia
  rutynowej codziennej wymiany zdań związanej ze znanymi sytuacjami i tematami.
  Posługuje się ograniczonym zasobem słownictwa związanym z konkretnymi
  codziennymi potrzebami."

## Punkty na poziom (s. 37)

Each criterion's raw point maps onto a CEFR band range — the scale is a band
scale, not a linear quality scale:

| | B2 wyższy zakres | B2 niższy/środkowy | B1 wyższy zakres | B1 niższy/środkowy | A2 | 0 |
| --- | --- | --- | --- | --- | --- | --- |
| I Treść | 5 | 4 | 3 | 2 | 1 | 0 |
| II Kompozycja | 5 | 4 | 3 | 2 | 1 | 0 |
| III Poprawność | 5 | 4 | 3 | 2 | 1 | 0 |
| IV Słownictwo | 5 | 4 | 3 | 2 | 1 | 0 |
| **Razem** | **20** | **16** | **12** | **8** | **4** | **0** |

> Dla poziomów B2 i B1 egzaminatorzy muszą określić, czy wypowiedź zdającego
> znajduje się w wyższym czy niższym/środkowym zakresie danego poziomu.

Module band from the 20-point total:

| Punkty | Poziom ESOKJ |
| --- | --- |
| 15–20 | B2 |
| 7–14 | B1 |
| 0–6 | poniżej B1 |

## What the mock does NOT contain

Full-text search of the 52-page PDF (2026-08-13): the answer key (`Klucz
odpowiedzi`, s. 47) covers the objective battery only. **There are no rated /
benchmarked sample writing scripts with awarded scores anywhere in the mock**,
and **no word count** is specified for the writing task. Consequences for
FYR-194 are spelled out in `PROVENANCE.md` and `scripts/benchmark/README.md`.
