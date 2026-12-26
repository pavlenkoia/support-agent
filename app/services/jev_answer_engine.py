"""Opt-in, no-send-friendly Jev turn type and single-fact answer engine."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml

from app.services.knowledge_bundle import validate_runtime_knowledge_artifact
from app.services.simple_answer_engine import SimpleAnswerEngine

JEV_ENDPOINT = "https://openrouter.ai/api/v1/systemone"
TURN_TYPES = {
    "substantive": "Содержательный запрос по теме поддержки: вопрос, выраженное намерение получить сведения или помощь, либо продолжение такого запроса. Учитывай текст, историю и переданный контекст вложения. Вопросительный знак и вопросительная форма не обязательны.",
    "social_reply": "Приветствие или эмоциональная реакция, требующая короткого ответа, без нового содержательного запроса.",
    "social_no_reply": "Только благодарность, подтверждение понимания или завершение разговора без нового запроса и без необходимости отвечать.",
    "off_topic": "Вопрос вне предмета поддержки, без вопроса по теме поддержки.",
    "flood": "Флуд без содержательного запроса; приветствие, благодарность и подтверждение понимания не флуд.",
}


class JevChoiceClient:
    def __init__(self, api_key: str, *, model: str = "typesafe/jev-1.13", endpoint: str = JEV_ENDPOINT):
        if not api_key:
            raise ValueError("Jev API key required for opt-in mode")
        self.api_key = api_key
        self.model = model
        self.endpoint = endpoint

    def choose(self, *, state: dict[str, Any], question: str, criteria: dict[str, str], instructions: str) -> str:
        if not criteria or len(criteria) > 255:
            raise ValueError("invalid Jev choice candidates")
        payload = {"model": self.model, "state": state, "questions": {question: {
            "type": "choice", "instructions": instructions, "criteria": criteria,
        }}}
        request = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
        }, method="POST")
        for attempt in range(3):
            try:
                with urlopen(request, timeout=45) as response:
                    answer = json.load(response)["answers"][question]
                choice = answer["choice"]
                probabilities = answer["probabilities"]
                if (not isinstance(choice, str) or choice not in criteria or not isinstance(probabilities, dict)
                        or set(probabilities) != set(criteria) or any(
                            not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1
                            for value in probabilities.values()
                        ) or probabilities[choice] <= 0):
                    raise ValueError("invalid Jev choice result")
                return choice
            except HTTPError as exc:
                if exc.code not in {429, 502, 503, 504} or attempt == 2:
                    raise
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError("Jev request exhausted")

    def choose_many(self, *, state: dict[str, Any], facts: list[dict[str, Any]]) -> list[str]:
        if not facts or len(facts) > 255:
            raise ValueError("invalid Jev fact count")
        questions = {
            f"fact_{index}": {
                "type": "choice",
                "instructions": "Оцени пригодность конкретного факта для прямого ответа хотя бы на одну часть последнего запроса; тематической близости недостаточно. Факт: " + json.dumps(
                    {key: fact[key] for key in ("id", "text", "conditions")}, ensure_ascii=False),
                "criteria": {
                    "yes": "Этот факт непосредственно отвечает на одну из частей запроса.",
                    "no": "Этот факт не отвечает непосредственно ни на одну часть запроса.",
                },
            }
            for index, fact in enumerate(facts)
        }
        payload = {"model": self.model, "state": state, "questions": questions}
        request = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
        }, method="POST")
        for attempt in range(3):
            try:
                with urlopen(request, timeout=45) as response:
                    answers = json.load(response)["answers"]
                if not isinstance(answers, dict) or set(answers) != set(questions):
                    raise ValueError("incomplete Jev fact decisions")
                selected = []
                for index, fact in enumerate(facts):
                    answer = answers[f"fact_{index}"]
                    choice = answer["choice"]
                    probabilities = answer["probabilities"]
                    if (choice not in {"yes", "no"} or not isinstance(probabilities, dict)
                            or set(probabilities) != {"yes", "no"} or any(
                                not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1
                                for value in probabilities.values()
                            ) or probabilities[choice] <= 0):
                        raise ValueError("invalid Jev fact decision")
                    if choice == "yes":
                        selected.append(fact["id"])
                return selected
            except HTTPError as exc:
                if exc.code not in {429, 502, 503, 504} or attempt == 2:
                    raise
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError("Jev request exhausted")


class JevAnswerEngine:
    def __init__(self, *, selector: Any, writer: Any, profile_root: str | Path, max_corpus_chars: int = 50_000):
        self.selector = selector
        self.writer = writer
        self.profile_root = Path(profile_root)
        self.max_corpus_chars = max_corpus_chars

    @staticmethod
    def _result(kind: str, text: str = "", refs: list[str] | None = None, **telemetry: Any) -> dict[str, Any]:
        return {"kind": kind, "response_text": text, "source_refs": refs or [], "telemetry": {
            "answer_engine": "jev_selected_fact", **telemetry,
        }}

    def answer(self, *, question: str, history: list[dict[str, Any]], tool_observations: list[dict[str, Any]] | None = None,
               internal_context: dict[str, Any] | None = None) -> dict[str, Any]:
        _ = tool_observations
        runtime_context = (internal_context or {}).get("runtime_context")
        projected_history = SimpleAnswerEngine._project_history(history)
        stage = "profile"
        decision: dict[str, Any] = {}
        try:
            profile = yaml.safe_load((self.profile_root / "profile.yaml").read_text(encoding="utf-8"))
            if not isinstance(profile, dict) or not isinstance(profile.get("scope"), dict):
                raise ValueError("missing support scope")
            state = {"message": question, "history": projected_history,
                     "role": profile.get("role"), "scope": profile["scope"]}
            stage = "turn_type"
            turn_type = self.selector.choose(state=state, question="turn_type", criteria=TURN_TYPES,
                instructions="Определи тип последней реплики в контексте истории. Если клиент спрашивает, просит сведения или уточняет прежний ответ, выбери substantive, даже если реплика также выражает эмоцию. Приветствие или эмоциональная реакция, нуждающаяся в коротком ответе, — social_reply. Только благодарность, подтверждение или завершение без нового запроса — social_no_reply. Благодарность и подтверждение понимания не флуд.")
            if turn_type not in TURN_TYPES:
                raise ValueError("invalid turn type")
            if turn_type == "social_no_reply":
                return self._result("social_no_reply", turn_type=turn_type, logical_llm_call_count=0)
            if turn_type != "substantive":
                stage = "dialogue_writer"
                user_fields = {"question": question, "turn_type": turn_type,
                    "role": profile.get("role"), "scope": profile["scope"],
                    "output_contract": {"response_text": "short natural reply without new business facts"}}
                if turn_type != "social_reply":
                    user_fields["history"] = projected_history
                raw = self.writer.generate(system_prompt=self._prompt("JEV_DIALOGUE_PROMPT.md"),
                    user_prompt=json.dumps(user_fields, ensure_ascii=False),
                    temperature=0.0, response_format={"type": "json_object"})
                try:
                    text = SimpleAnswerEngine._parse_json_object(raw).get("response_text")
                except json.JSONDecodeError:
                    plain = raw.strip()
                    if turn_type != "social_reply" or not plain or len(plain) > 500 or "\n" in plain or plain.startswith(("{", "[", "```")):
                        raise
                    text = plain
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("invalid dialogue reply")
                return self._result("social_reply" if turn_type == "social_reply" else "out_of_scope", text.strip(),
                                    turn_type=turn_type, logical_llm_call_count=1)

            stage = "knowledge"
            corpus_bytes = (self.profile_root / "kb" / "knowledge-base.v1.json").read_bytes()
            corpus = json.loads(corpus_bytes)
            validate_runtime_knowledge_artifact(corpus, max_chars=self.max_corpus_chars)
            decision["kb_sha256"] = hashlib.sha256(corpus_bytes).hexdigest()
            facts = {fact["id"]: fact for fact in corpus["facts"]}
            stage = "fact_choice"
            selected_ids = self.selector.choose_many(state=state, facts=list(facts.values()))
            if not isinstance(selected_ids, list) or len(set(selected_ids)) != len(selected_ids) or any(
                    not isinstance(fact_id, str) or fact_id not in facts for fact_id in selected_ids):
                raise ValueError("invalid selected facts")
            decision["selected_fact_ids"] = selected_ids
            if not selected_ids:
                stage = "fallback"
                text = profile["fallback_policy"]["no_answer"]["evidence"]["text"]
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("missing no_answer fallback")
                return self._result("cannot_answer", text.strip(), **decision,
                                    turn_type=turn_type, logical_llm_call_count=0)
            decision["selected_facts"] = [dict(facts[fact_id]) for fact_id in selected_ids]
            stage = "fact_writer"
            selected = [{key: facts[fact_id][key] for key in ("id", "text", "conditions")}
                        for fact_id in selected_ids]
            raw = self.writer.generate(system_prompt=self._prompt("JEV_ANSWER_PROMPT.md"),
                user_prompt=json.dumps({"question": question, "history": projected_history,
                    "selected_facts": selected,
                    **({"runtime_context": runtime_context} if runtime_context else {}),
                }, ensure_ascii=False), temperature=0.0, response_format=None)
            text = raw.strip()
            if (not text or len(text) > 1200 or "\n" in text
                    or text.startswith(("{", "[", "```", "<think>"))):
                raise ValueError("invalid plain selected facts reply")
            return self._result("grounded_answer", text, selected_ids, **decision,
                                writer_content_format="plain", turn_type=turn_type, logical_llm_call_count=1)
        except Exception as exc:
            # Transport and schema errors do not mean that knowledge is absent.
            return self._result("retry_pending", contract_error=f"jev_engine:{stage}:{type(exc).__name__}",
                                **decision, logical_llm_call_count=0)

    def _prompt(self, name: str) -> str:
        text = (self.profile_root / name).read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError("empty Jev prompt")
        return text
