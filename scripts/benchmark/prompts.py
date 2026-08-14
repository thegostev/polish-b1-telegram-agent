"""Prompt construction for both benchmark tasks.

Two rules shape this module:

1. **The correction task must measure production.** It imports the system prompt straight
   from ``scripts/correct.py`` rather than copying it. If another lane edits that prompt,
   the benchmark follows — a copy would silently benchmark a prompt nobody ships. The
   import failing loudly is the intended behaviour.
2. **The grading task must never rely on model memory** (setup-doc guardrail 5). The
   entire verbatim criteria text from the official mock is pasted into the system prompt,
   together with an explicit instruction that the state exam's 30-point / 3-criterion
   rubric is wrong for this exam — every shortlisted model has seen that obsolete rubric
   in training and it is the likeliest failure mode.
"""

from __future__ import annotations

from scripts.correct import SYSTEM_PROMPT as CORRECTION_SYSTEM_PROMPT
from scripts.benchmark.rubric import WritingTask, load_criteria_text

__all__ = [
    "CORRECTION_SYSTEM_PROMPT",
    "GRADING_SYSTEM_PREAMBLE",
    "build_correction_messages",
    "build_grading_messages",
]

#: Prepended to the pasted criteria. Says three things the models get wrong unprompted:
#: which exam this is, that the rubric below overrides anything they remember, and that
#: no word count exists (T-11 — the state exam's 165-175 word rule is obsolete and models
#: will otherwise penalise short scripts for length).
GRADING_SYSTEM_PREAMBLE = """\
Jesteś licencjonowanym przez telc sprawdzającym część „Pisanie" egzaminu
telc Język polski B1·B2 Szkoła.

Oceniaj WYŁĄCZNIE według kryteriów podanych poniżej. Są to oficjalne kryteria telc,
przepisane dosłownie z arkusza egzaminu próbnego. Jeżeli pamiętasz inne kryteria oceny
prac pisemnych z języka polskiego — na przykład skalę 30-punktową z trzema kryteriami,
stosowaną na państwowym egzaminie certyfikatowym — są one NIEWŁAŚCIWE dla tego egzaminu.
Ignoruj je całkowicie i stosuj tylko poniższą skalę: 4 kryteria po 0-5 punktów, razem 20.

Zwróć uwagę:
- Punkty są poziomami ESOKJ, a nie procentami jakości: 3 = wyższy zakres B1, 5 = wyższy
  zakres B2.
- Kryterium I wynika mechanicznie z ocen trzech punktów wytycznych (++ / + / Ø) według
  załączonej tabeli. Najpierw oceń każdy punkt wytyczny osobno, potem odczytaj punktację
  z tabeli.
- W tym egzaminie NIE MA wymaganej liczby słów. Nigdy nie obniżaj oceny za długość tekstu
  samą w sobie — liczy się to, czy każdy punkt wytyczny został uwzględniony i rozwinięty.
- Stosuj regułę zerową: tekst nie na temat = 0 punktów we wszystkich czterech kryteriach.
  Zadanie tylko źle zrozumiane = 0 punktów w kryterium I, kryteria II-IV oceniane normalnie.

Uzasadnienia pisz po polsku, krótko, powołując się na konkretne miejsca w tekście.
"""


def build_correction_messages(sentence: str) -> list[dict[str, str]]:
    """Build the chat messages for one correction-task item.

    Uses the production system prompt from ``scripts/correct.py`` unchanged, so the
    benchmark ranks models on the prompt the bot actually ships.

    Args:
        sentence: The golden-set input sentence.

    Returns:
        Messages for ``LLMClient.complete_json``.
    """
    return [
        {"role": "system", "content": CORRECTION_SYSTEM_PROMPT},
        {"role": "user", "content": sentence},
    ]


def build_grading_messages(
    task: WritingTask,
    script: str,
    *,
    criteria_text: str | None = None,
) -> list[dict[str, str]]:
    """Build the chat messages for one grading-task item.

    Args:
        task: The official writing task the script answers, including its three guiding
            points — criterion I cannot be judged without them.
        script: The candidate's text.
        criteria_text: Override the pasted criteria (tests). Defaults to the committed
            verbatim extract.

    Returns:
        Messages for ``LLMClient.complete_json``.
    """
    criteria = criteria_text if criteria_text is not None else load_criteria_text()
    points = "\n".join(f"{i}. {p}" for i, p in enumerate(task.guiding_points, start=1))
    system = (
        f"{GRADING_SYSTEM_PREAMBLE}\n"
        "=== OFICJALNE KRYTERIA telc (tekst źródłowy) ===\n"
        f"{criteria}\n"
        "=== KONIEC KRYTERIÓW ===\n"
    )
    user = (
        f"ZADANIE ({task.id}, rejestr: {task.register}):\n{task.prompt}\n\n"
        f"PUNKTY WYTYCZNE:\n{points}\n\n"
        f"PRACA ZDAJĄCEGO:\n{script}\n\n"
        "Oceń tę pracę zgodnie z powyższymi kryteriami."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
