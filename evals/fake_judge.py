"""Deterministic fake judge for DeepEval (Step 10, `evals/fake_judge.py`).

DeepEval metrics need a judge LLM. Live judging is a user gate (provider
keys + spend approval), so offline runs use this ``DeepEvalBaseLLM``
adapter instead: it answers each metric prompt with a transparent lexical
heuristic (content-token containment between the judged text and the
reference text in the same prompt, EN words + JP character bigrams).

This makes the DeepEval metric computations real (statement extraction,
verdict aggregation, weighted precision, GEval normalisation all run in
DeepEval itself) while the *judgement* is a labelled deterministic fake —
scores prove the harness works and give a regression baseline; they are
NOT live-judge quality scores and must never be quoted as such.

The adapter mirrors the repo's fake-mode labelling convention
(``LLM_MODE=fake`` / ``FakeDecisionLLMService``): model name carries
``fake`` and every reason string states the heuristic used.
"""

from __future__ import annotations

import ast
import re
from typing import Any

try:  # deepeval is a dev-extra dependency; import lazily for clear errors
    from deepeval.models import DeepEvalBaseLLM
except Exception as exc:  # pragma: no cover - exercised only without deepeval
    raise ImportError(
        "deepeval is not installed; install the dev extra "
        "(`uv sync --extra dev`) to run DeepEval evals."
    ) from exc

FAKE_JUDGE_MODEL_NAME = "deterministic-fake-judge (lexical overlap, NOT a live LLM)"

_STOPWORDS = {
    "the",
    "a",
    "an",
    "is",
    "are",
    "was",
    "were",
    "be",
    "to",
    "of",
    "in",
    "on",
    "for",
    "and",
    "or",
    "with",
    "by",
    "at",
    "from",
    "that",
    "this",
    "it",
    "as",
    "should",
    "must",
    "will",
    "can",
    "not",
    "no",
    "yes",
}
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9\-._/]*", re.IGNORECASE)
_JP_RE = re.compile(r"[぀-ヿ㐀-鿿]+")
_SENTENCE_RE = re.compile(r"[^.!?。！？\n]+[.!?。！？]?")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def content_tokens(text: str) -> set[str]:
    """EN content words + JP character bigrams + numbers (deterministic)."""
    tokens = {w.lower() for w in _WORD_RE.findall(text)} - _STOPWORDS
    tokens.update(_NUMBER_RE.findall(text))
    for run in _JP_RE.findall(text):
        if len(run) == 1:
            tokens.add(run)
        tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def containment(judged: str, reference: str) -> float:
    """Fraction of judged content tokens present in the reference text."""
    judged_tokens = content_tokens(judged)
    if not judged_tokens:
        return 0.0
    return len(judged_tokens & content_tokens(reference)) / len(judged_tokens)


def split_sentences(text: str) -> list[str]:
    # Protect decimals (4.0 hours) from being read as sentence boundaries.
    protected = re.sub(r"(\d)\.(\d)", r"\1<DEC>\2", text)
    parts = [p.strip(" -*\t").replace("<DEC>", ".") for p in _SENTENCE_RE.findall(protected)]
    return [p for p in parts if len(p) >= 2] or ([text.strip()] if text.strip() else [])


def _section(prompt: str, labels: tuple[str, ...]) -> str:
    """Text after the LAST matching section header (prompts contain examples
    with the same labels earlier; the real section is last)."""
    best_idx, best_end = -1, -1
    for label in labels:
        stem = label.rstrip(":").strip()
        pattern = re.compile(re.escape(stem) + r"\s*(?:\(\d+ documents?\))?\s*:", re.IGNORECASE)
        for match in pattern.finditer(prompt):
            if match.start() > best_idx:
                best_idx, best_end = match.start(), match.end()
    if best_idx == -1:
        return ""
    rest = prompt[best_end:]
    stop = re.search(
        r"\n(?:Expected Output|Actual Output|Retrieval Context|Input|"
        r"Context|JSON|Evaluation Criteria|Rubric|Test Case|"
        r"Statements|Claims|Truths|Nodes|Criteria)[^\n]*:\s*\n",
        rest,
        flags=re.IGNORECASE,
    )
    if stop:
        rest = rest[: stop.start()]
    rest = re.sub(r"\nJSON:\s*$", "", rest.strip())
    return rest.strip().strip("`").strip()


def _parse_context_nodes(prompt: str) -> list[str]:
    """Retrieval-context nodes appear as a Python list repr or numbered lines."""
    raw = _section(prompt, ("Retrieval Context:", "Retrieval Context", "Context:"))
    raw = re.sub(r"^\(\d+ documents?\):\s*", "", raw)
    if raw.startswith("["):
        try:
            parsed = ast.literal_eval(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except (ValueError, SyntaxError):
            pass
    numbered = re.findall(r"^\s*\d+[.)]\s*(.+)$", raw, flags=re.MULTILINE)
    if numbered:
        return numbered
    return [raw] if raw else []


class DeterministicFakeJudge(DeepEvalBaseLLM):
    """Schema-aware lexical judge. Verdict = overlap >= threshold (default 0.25)."""

    def __init__(self, *, overlap_threshold: float = 0.25) -> None:
        self.overlap_threshold = overlap_threshold
        self.calls = 0
        super().__init__(model=FAKE_JUDGE_MODEL_NAME)

    def load_model(self) -> Any:
        return self

    def get_model_name(self) -> str:
        return FAKE_JUDGE_MODEL_NAME

    # -- prompt dissection -------------------------------------------------
    def _list_section(self, prompt: str, labels: tuple[str, ...]) -> list[str]:
        raw = _section(prompt, labels)
        if raw.startswith("["):
            try:
                parsed = ast.literal_eval(raw)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
            except (ValueError, SyntaxError):
                pass
        return []

    def _judged_items(self, prompt: str, schema_name: str) -> tuple[list[str], str]:
        """Return (items to verdict, reference text) for a Verdicts prompt."""
        expected = _section(prompt, ("Expected Output:",))
        actual = _section(prompt, ("Actual Output:",))
        user_input = _section(prompt, ("Input:", "User Input:"))
        nodes = _parse_context_nodes(prompt)
        context_text = "\n".join(nodes)
        low = prompt.lower()

        if schema_name == "ContextualRelevancyVerdicts":
            node = _section(prompt, ("Context:",))
            return split_sentences(node), user_input
        claims = self._list_section(prompt, ("Claims:",))
        if claims:
            contexts = _section(prompt, ("Retrieval Contexts:", "Retrieval Context:"))
            return claims, contexts
        statements = self._list_section(prompt, ("Statements:",))
        if statements:
            return statements, user_input
        if "tool calls:" in low:
            calls = re.findall(r"input_parameters=\{([^}]*)\}", prompt)
            # Last block(s) are the real calls (examples come first); the
            # real section follows the final "Tool Calls:" header.
            tail = prompt.rsplit("Tool Calls:", 1)[-1]
            real_calls = re.findall(r"input_parameters=\{([^}]*)\}", tail)
            return (real_calls or calls), user_input

        if (
            "each context" in low
            or "each node in the retrieval context" in low
            or (
                "retrieval context" in low
                and "relevant" in low
                and expected
                and nodes
                and "expected output" in low.split("retrieval context")[0][-200:]
            )
        ):
            # ContextualPrecision: verdict per context node vs expected output.
            return nodes, expected or user_input
        if "expected output" in low and "attributed" in low:
            # ContextualRecall: verdict per expected-output sentence vs context.
            return split_sentences(expected), context_text
        if "statements" in low and user_input:
            # AnswerRelevancy verdicts: statements listed in prompt vs input.
            listed = re.findall(r"^\s*\d+[.)]\s*(.+)$", prompt, flags=re.MULTILINE)
            items = listed or split_sentences(actual)
            return items, user_input
        if "claims" in low or "truths" in low:
            # Faithfulness verdicts: claims listed in prompt vs context truths.
            listed = re.findall(r"^\s*\d+[.)]\s*(.+)$", prompt, flags=re.MULTILINE)
            items = listed or split_sentences(actual)
            return items, context_text or expected
        if nodes and (user_input or actual):
            # ContextualRelevancy: verdict per context statement vs input.
            statements: list[str] = []
            for node in nodes:
                statements.extend(split_sentences(node))
            return statements, user_input or actual
        return split_sentences(actual or expected), context_text or expected or user_input

    # -- DeepEvalBaseLLM API ------------------------------------------------
    def generate(self, prompt: str, schema: Any = None) -> Any:
        self.calls += 1
        if schema is None:
            return (
                "Deterministic fake judge (lexical overlap heuristic, "
                "not a live LLM): see structured verdicts."
            )
        fields = set(getattr(schema, "model_fields", {}) or {})
        name = schema.__name__

        if "verdicts" in fields:
            items, reference = self._judged_items(prompt, name)
            if not items:
                items = [""]
            verdicts = []
            for item in items:
                score = containment(item, reference)
                verdict = "yes" if score >= self.overlap_threshold else "no"
                entry: dict[str, Any] = {
                    "verdict": verdict,
                    "reason": (
                        f"fake judge: lexical containment {score:.2f} "
                        f"vs threshold {self.overlap_threshold:.2f}"
                    ),
                }
                # ContextualRelevancy verdicts also carry the statement.
                verdict_fields = set()
                try:
                    verdict_fields = set(
                        schema.model_fields["verdicts"].annotation.__args__[0].model_fields
                    )  # type: ignore[attr-defined]
                except Exception:
                    verdict_fields = set()
                if "statement" in verdict_fields:
                    entry["statement"] = item
                verdicts.append(entry)
            return schema(verdicts=verdicts)

        if fields & {"statements", "claims", "truths"}:
            key = next(iter(fields & {"statements", "claims", "truths"}))
            if key == "truths":
                source = _section(prompt, ("Text:",)) or "\n".join(_parse_context_nodes(prompt))
            elif key == "claims":
                source = _section(prompt, ("AI Output:", "Actual Output:", "Text:"))
            else:
                source = _section(prompt, ("Text:", "Actual Output:", "Expected Output:"))
            return schema(**{key: split_sentences(source) or ["(empty)"]})

        if "score" in fields:  # GEval ReasonScore (0-10 scale)
            actual = _section(prompt, ("Actual Output:",))
            reference = (
                _section(prompt, ("Expected Output:",))
                or "\n".join(_parse_context_nodes(prompt))
                or _section(prompt, ("Input:",))
            )
            overlap = containment(actual, reference) if actual else 0.0
            # Also credit reference coverage so terse-but-complete answers score.
            coverage = containment(reference, actual) if actual and reference else 0.0
            score = round(10.0 * (0.7 * coverage + 0.3 * overlap), 2)
            return schema(
                score=score,
                reason=(
                    f"fake judge: lexical overlap {overlap:.2f}, "
                    f"coverage {coverage:.2f} (not a live LLM judgement)"
                ),
            )

        if "steps" in fields:  # GEval evaluation steps generation
            return schema(
                steps=[
                    "Check the actual output against the criteria using "
                    "deterministic lexical overlap (fake judge)."
                ]
            )

        if "reason" in fields:  # score-reason summaries
            return schema(reason="fake judge: score from deterministic lexical-overlap verdicts.")

        # Unknown schema: fill required fields with neutral values.
        payload: dict[str, Any] = {}
        for field_name, field in schema.model_fields.items():
            ann = str(field.annotation)
            if "list" in ann.lower():
                payload[field_name] = []
            elif "float" in ann.lower() or "int" in ann.lower():
                payload[field_name] = 0
            else:
                payload[field_name] = "fake judge"
        return schema(**payload)

    async def a_generate(self, prompt: str, schema: Any = None) -> Any:
        return self.generate(prompt, schema=schema)
