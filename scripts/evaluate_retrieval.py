"""Compare authenticated retrieval modes through a real local HTTP server.

The evaluator injects an isolated mail sink and account DB. Only the
approved public evidence for --cloud-example is sent to a cloud model.
"""

import argparse
from functools import partial
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from answer_models import SUPPLEMENT_TEMPERATURE, supplement_from_cloud
from email_auth import AccountStore, read_trading_settings
from rag import SemanticModels
from webapp import Application, Server


EMAIL = "evaluation@example.test"


def request(port, endpoint, payload, cookie=None):
    headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
    if cookie:
        headers["Cookie"] = cookie
    connection = HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        connection.request("POST", endpoint, json.dumps(payload), headers)
        response = connection.getresponse()
        result = json.load(response)
        if response.status not in {200, 202}:
            raise RuntimeError(f"{endpoint}: HTTP {response.status}")
        session = response.getheader("Set-Cookie")
        return result, session.split(";", 1)[0] if session else None
    finally:
        connection.close()


def measure(case, result, elapsed):
    direct = [v["citation"] for v in result["answer"]]
    related = [v["citation"] for v in result["related_evidence"]]
    ids = [citation["id"] for citation in direct]
    related_ids = [citation["id"] for citation in related]
    expected = case["primary"]
    text = " ".join(v["text"] for v in result["answer"])
    sources_well_formed = all(
        urlsplit(c["url"]).scheme == "https" and c["locator"] and c["revision"]
        for c in direct + related
    )
    return {
        "id": case["id"], "region": case["region"], "question": case["question"],
        "direct": ids, "related": related_ids, "expected": expected,
        "top1_hit": bool(ids and ids[0] in expected) if expected else None,
        "fact_hit": (bool(ids and ids[0] in expected)
                     and all(any(x in text for x in group) for group in case["fact_groups"]))
                    if expected else None,
        "abstained": result["status"] == "insufficient_evidence",
        "related_recall": sum(x in related_ids + ids for x in case["related"]) / len(case["related"])
                          if case.get("related") else None,
        "wrong_region": any(c["region"] not in ("national", case["region"]) for c in direct + related),
        "expired_source": any(c["id"] in case.get("expired", []) for c in direct + related),
        "citation_metadata_ok": sources_well_formed, "elapsed_ms": round(elapsed * 1000, 1),
        "answer_text": text, "source_urls": [c["url"] for c in direct],
    }


def summary(results):
    latency = sorted(row["elapsed_ms"] for row in results)
    answerable = [row for row in results if row["expected"]]
    negative = [row for row in results if not row["expected"]]
    return {
        "answerable": len(answerable), "negative": len(negative),
        "top1_hits": sum(row["top1_hit"] for row in answerable),
        "fact_hits": sum(row["fact_hit"] for row in answerable),
        "expected_abstentions": sum(row["abstained"] for row in negative),
        "wrong_region": sum(row["wrong_region"] for row in results),
        "expired_source": sum(row["expired_source"] for row in results),
        "missing_citation_metadata": sum(not row["citation_metadata_ok"] for row in results),
        "median_ms": round(statistics.median(latency), 1),
        "max_ms": latency[-1],
    }


def evaluate(server, fixture, cloud_id):
    port = server.server_port
    mail = {}
    server.app.mailer = mail.__setitem__
    with server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _, challenge = request(port, "/api/v1/session/request-code", {"email": EMAIL})
            _, session = request(port, "/api/v1/session", {"email": EMAIL, "code": mail[EMAIL]}, challenge)
            # Warm both paths with the same public question before timing.
            warmup = {"question": "광명시 지역사회 통합돌봄", "region": "gwangmyeong",
                      "as_of": fixture["default_as_of"]}
            for mode in ("keyword", "hybrid"):
                request(port, "/api/v1/ask", warmup | {"retrieval": mode}, session)
            modes = {}
            for mode in ("keyword", "hybrid"):
                metrics = []
                for case in fixture["cases"]:
                    payload = {key: case[key] for key in ("question", "region")}
                    payload |= {"as_of": case.get("as_of", fixture["default_as_of"]), "retrieval": mode}
                    t0 = perf_counter()
                    result, _ = request(port, "/api/v1/ask", payload, session)
                    metrics.append(measure(case, result, perf_counter() - t0))
                modes[mode] = {"summary": summary(metrics), "cases": metrics}
                print(mode, json.dumps(modes[mode]["summary"], ensure_ascii=False), file=sys.stderr, flush=True)
            cloud = None
            if cloud_id:
                case = next(c for c in fixture["cases"] if c["id"] == cloud_id)
                payload = {"question": case["question"], "region": case["region"],
                           "as_of": case.get("as_of", fixture["default_as_of"]), "retrieval": "hybrid",
                           "allow_external_model": True}
                result, _ = request(port, "/api/v1/ask", payload, session)
                cloud = {"case": cloud_id, "status": result["cloud_status"],
                         "prompt_version": result["prompt_version"],
                         "requested_temperature": SUPPLEMENT_TEMPERATURE, "summary": result["summary"],
                         "highlights": result["highlights"],
                         "local_source_ids": [item["citation"]["id"]
                                              for item in result["answer"] + result["related_evidence"]]}
            return {"evaluation": fixture["version"], "http_port": port, "modes": modes, "cloud": cloud}
        finally:
            server.shutdown()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=ROOT / "data/service-hybrid.sqlite3")
    parser.add_argument("--questions", type=Path, default=ROOT / "data/rag-evaluation.json")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cloud-example", choices=["gm-01", "gj-03"])
    parser.add_argument("--key-env", type=Path)
    args = parser.parse_args()
    fixture = json.loads(args.questions.read_text(encoding="utf-8"))
    supplementer = None
    if args.cloud_example:
        config = read_trading_settings(args.key_env, {"TRADING_OPENAI_API_KEY", "OPENAI_API_KEY"}) if args.key_env else {}
        key = os.getenv("DOLBOM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or config.get(
            "TRADING_OPENAI_API_KEY"
        ) or config.get("OPENAI_API_KEY")
        if not key:
            parser.error("클라우드 예시 검증에는 서버에서 사용할 키를 설정해야 합니다.")
        supplementer = partial(supplement_from_cloud, key)
    with TemporaryDirectory() as tmp:
        accounts = AccountStore(Path(tmp) / "accounts.sqlite3")
        accounts.create(EMAIL, "admin")
        app = Application(accounts, args.index, "", models=SemanticModels(),
                          answer_profile="test" if supplementer else "evidence", supplementer=supplementer)
        server = Server(("127.0.0.1", args.port), app)
        app.origin = f"http://127.0.0.1:{server.server_port}"
        result = evaluate(server, fixture, args.cloud_example)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
