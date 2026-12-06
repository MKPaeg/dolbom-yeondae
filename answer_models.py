"""Versioned, citation-constrained model adapters for public RAG evidence."""

from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.request import ProxyHandler, Request, build_opener, urlopen
from rag import content_revision


PROMPT_VERSION = "care-answer-v1"
PROMPT = (Path(__file__).resolve().parent / "prompts" / f"{PROMPT_VERSION}.txt").read_text(
    encoding="utf-8"
)
SUPPLEMENT_VERSION = "care-summary-v4"
SUPPLEMENT_PROMPT = (Path(__file__).resolve().parent / "prompts" / f"{SUPPLEMENT_VERSION}.txt").read_text(
    encoding="utf-8"
).strip()
DEFAULT_GUIDANCE = (Path(__file__).resolve().parent / "prompts" / "care-explanation-v4.txt").read_text(
    encoding="utf-8"
).strip()
TEST_MODEL = "gpt-6-luna"
SUPPLEMENT_TEMPERATURE = 0
APPROVED_CLOUD_REVISIONS = json.loads(
    (Path(__file__).resolve().parent / "data" / "cloud-public-evidence.json").read_text(encoding="utf-8")
)


def model_input(question, passages, *, region=None, as_of=None):
    schema = {
        "type": "object",
        "required": ["ids"],
        "additionalProperties": False,
        "properties": {"ids": {
            "type": "array",
            "items": {"type": "string", "enum": [row["id"] for row in passages]},
        }},
    }
    context = json.dumps({
        "question": question,
        "context": {"region": region, "as_of": as_of},
        "passages": [{key: row[key] for key in ("id", "title", "body", "region", "kind")}
                     for row in passages],
    }, ensure_ascii=False)
    return schema, context


def post_json(url, payload, *, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, data=json.dumps(payload).encode(), headers=headers)
    # Route requests to the local LLM directly, even if a proxy is configured.
    open_request = build_opener(ProxyHandler({})).open if token is None else urlopen
    try:
        with open_request(req, timeout=45) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise OSError("답변 모델에 연결하지 못했습니다.") from exc


def cloud_structured_answer(key, model, prompt, context, schema, *, effort=None, temperature=None):
    payload = {
        "model": model,
        "instructions": prompt,
        "input": context,
        "store": False,
        "max_output_tokens": 2400,
        "text": {"format": {"type": "json_schema", "name": "care_evidence",
                            "schema": schema, "strict": True}},
    }
    if effort:
        payload["reasoning"] = {"effort": effort}
    if temperature is not None:
        payload["temperature"] = temperature
    result = post_json("https://api.openai.com/v1/responses", payload, token=key)
    texts = [block["text"] for item in result.get("output", []) if item.get("type") == "message"
             for block in item.get("content", []) if block.get("type") == "output_text"]
    if result.get("status") != "completed" or len(texts) != 1:
        raise OSError("답변 모델이 근거 선택을 완료하지 못했습니다.")
    return texts[0]


TOPICS = {"overview": "제도 개요", "steps": "신청 절차", "cost": "비용", "contact": "문의", "conditions": "적용 조건"}
QUANTITY = re.compile(
    r"\d+(?:[.,]\d+)*(?:\s*(?:%|개월|시간|분의|년|월|일|주|분|세|급|원|회|명))?"
    r"(?:\s*(?:이상|이하|미만|초과|이내))?"
)


def quantities(text):
    return {re.sub(r"[\s,]", "", match.group()) for match in QUANTITY.finditer(text)}


def guidance_version(guidance):
    if guidance == DEFAULT_GUIDANCE:
        return SUPPLEMENT_VERSION
    return f"{SUPPLEMENT_VERSION}-{sha256(guidance.encode()).hexdigest()[:12]}"


def supplement_from_cloud(key, evidence, *, guidance=DEFAULT_GUIDANCE):
    # Recalculate the revision from the exact text about to leave the server.
    approved_evidence = []
    for item in evidence:
        citation = item["citation"]
        source_id = citation["id"]
        approved = APPROVED_CLOUD_REVISIONS.get(source_id)
        if approved and approved == citation["revision"] == content_revision(citation | {"body": item["text"]}):
            approved_evidence.append(item)

    def generate(prompt, context, schema):
        return cloud_structured_answer(key, TEST_MODEL, prompt, context, schema,
                                       effort="none", temperature=SUPPLEMENT_TEMPERATURE)

    return grounded_summary(approved_evidence, guidance, generate)


def grounded_summary(evidence, guidance, generate):
    sources = {}
    for item in evidence:
        sources.setdefault(item["citation"]["id"], item)
    direct = {source_id for source_id, item in sources.items() if "relation" not in item}
    if not direct:
        return None
    public = {
        source_id: {"title": item["citation"]["title"], "role": "direct" if source_id in direct else "related",
                    "sentences": re.split(r"(?<=[.!?])\s+", item["text"].strip())}
        for source_id, item in sources.items()
    }
    schema = {
        "type": "object", "required": ["summary"], "additionalProperties": False,
        "properties": {"summary": {"type": "array", "items": {
            "type": "object", "required": ["text", "id", "sentences", "topic"], "additionalProperties": False,
            "properties": {
                "text": {"type": "string"}, "id": {"type": "string", "enum": list(sources)},
                "sentences": {"type": "array", "items": {"type": "integer"}},
                "topic": {"type": "string", "enum": list(TOPICS)},
            },
        }}},
    }
    context = json.dumps({"evidence": public}, ensure_ascii=False)
    try:
        prompt = f"{SUPPLEMENT_PROMPT}\n\n[답변 작성 지침]\n{guidance}"
        raw = generate(prompt, context, schema)
        paragraphs = json.loads(raw)["summary"]
        if not isinstance(paragraphs, list) or len(paragraphs) > 6:
            raise ValueError
        summary, excerpts = [], []
        for row in paragraphs:
            source_id, indices, topic = row["id"], row["sentences"], TOPICS[row["topic"]]
            text = row["text"].strip()
            sentences = public[source_id]["sentences"]
            if (not summary and source_id not in direct or not 1 <= len(text) <= 500
                    or not isinstance(indices, list) or not 1 <= len(indices) <= len(sentences)
                    or any(type(i) is not int or not 0 <= i < len(sentences) for i in indices)
                    or len(set(indices)) != len(indices)):
                raise ValueError
            support = " ".join(sentences[i] for i in sorted(indices))
            if (not quantities(text).issubset(quantities(support))
                    or re.search(r"https?://|www\.|@|[<>]", text, re.I)):
                raise ValueError
            summary.append({"text": text, "source_id": source_id})
            excerpts.append({"topic": topic, "text": support, "citation": sources[source_id]["citation"]})
        return {"summary": summary, "highlights": excerpts}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise OSError("AI 답변과 근거를 대조하지 못했습니다.") from exc


def ollama_structured_answer(model, prompt, context, schema):
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": context}],
        "format": schema,
        "stream": False,
        "options": {"temperature": 0},
    }
    result = post_json("http://127.0.0.1:11434/api/chat", payload)
    return result.get("message", {}).get("content")


def select_with_ollama(model, question, passages, *, region=None, as_of=None):
    schema, context = model_input(question, passages, region=region, as_of=as_of)
    return parse_ids(ollama_structured_answer(model, PROMPT, context, schema))


def parse_ids(output):
    try:
        result = json.loads(output)
        if not isinstance(result, dict) or set(result) != {"ids"}:
            raise ValueError
        return result["ids"]
    except (TypeError, ValueError) as exc:
        raise OSError("답변 모델이 올바른 근거 형식을 반환하지 못했습니다.") from exc
