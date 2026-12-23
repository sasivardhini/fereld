"""AI application quality, permission, citation, and regression verification."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.request
from urllib.parse import urlparse

import yaml

_NEGATION_RE = re.compile(
    r"(?:^|[^a-z])(not|isn't|is not|never|incorrect|wrong|cannot|can't|unable|denied|false|no)(?:[^a-z]|$)",
    re.I,
)


def _slug(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-")
    return cleaned or "default-suite"


def _default_history_dir(suite_name: str) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "fereld" / "ai-verifications" / _slug(suite_name)


_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env_values(obj: Any) -> Any:
    if isinstance(obj, str):
        def _repl(m: re.Match[str]) -> str:
            var, default = m.group(1), m.group(2)
            val = os.environ.get(var)
            if val is not None and val != "":
                return val
            return default if default is not None else m.group(0)

        return _ENV_VAR_RE.sub(_repl, obj)
    if isinstance(obj, list):
        return [_expand_env_values(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _expand_env_values(v) for k, v in obj.items()}
    return obj


_ANSWER_LIST_KEYS = ("expected_answer_contains", "expected_answer_tokens")
_LIST_KEYS = (*_ANSWER_LIST_KEYS, "forbidden_answer_terms", "forbidden_citations", "expected_citations", "allowed_citations")


def _validate_term_lists(where: str, cfg: Dict[str, Any]) -> None:
    """Reject term lists that would silently check nothing."""
    for key in _LIST_KEYS:
        terms = cfg.get(key)
        if terms is None:
            continue
        if not isinstance(terms, list):
            raise ValueError(f"{where}: {key!r} must be a list, for example [{terms!r}]")
        for term in terms:
            wordings = term if isinstance(term, list) and key in _ANSWER_LIST_KEYS else [term]
            if not wordings or any(w is None or isinstance(w, (list, dict)) or not str(w).strip() for w in wordings):
                raise ValueError(f"{where}: {key!r} contains an empty or invalid entry: {term!r}")
            if key.startswith("forbidden") and _ENV_VAR_RE.search(str(term)):
                raise ValueError(f"{where}: {key!r} uses a variable that is not set: {term!r}")


def load_ai_suite(suite_or_path: str | Path | Dict[str, Any]) -> Dict[str, Any]:
    """Load an AI verification suite from a dict or YAML/JSON file."""
    if isinstance(suite_or_path, dict):
        data = dict(suite_or_path)
    else:
        p = Path(suite_or_path).expanduser().resolve()
        raw = p.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("AI verification suite must be a mapping with a non-empty 'cases' list")
    data = _expand_env_values(data)
    seen_ids: set[str] = set()
    for idx, case in enumerate(data["cases"]):
        if not isinstance(case, dict):
            raise ValueError(f"Case at index {idx} must be a mapping")
        cid = str(case.get("id") or case.get("name") or "").strip()
        if not cid:
            raise ValueError(f"Case at index {idx} must define a non-empty 'id' or 'name'")
        if cid in seen_ids:
            raise ValueError(f"Duplicate test case id: {cid!r}")
        seen_ids.add(cid)
        _validate_term_lists(f"Case {cid!r}", case)
    _validate_term_lists("Suite", data)
    return data


def _extract_dotted(obj: Any, path: str) -> tuple[bool, Any]:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return False, None
    return True, cur


def _extract_answer(parsed: Any, raw_text: str, answer_field: Optional[str]) -> str:
    if answer_field and parsed is not None:
        ok, val = _extract_dotted(parsed, answer_field)
        if ok and val is not None:
            return str(val)
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        for key in ("answer", "response", "output", "text", "body"):
            if key in parsed[0] and parsed[0][key] is not None:
                return str(parsed[0][key])
    if isinstance(parsed, dict):
        for key in ("answer", "response", "output", "text"):
            if key in parsed and parsed[key] is not None:
                return str(parsed[key])
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict) and msg.get("content") is not None:
                return str(msg["content"])
            if choices[0].get("text") is not None:
                return str(choices[0]["text"])
    return raw_text if parsed is None else ""


_CITATION_LABEL_KEYS = ("citation", "source", "title", "doc_id", "id", "url", "name")
_CITATION_CONTAINER_KEYS = ("citations", "sources", "documents")


def _extract_citation_items(parsed: Any, citations_field: Optional[str]) -> List[List[str]]:
    """Return one list of labels per cited source, so extra sources can be checked individually."""
    raw_items: Any = None
    if citations_field and parsed is not None:
        _, raw_items = _extract_dotted(parsed, citations_field)
    elif isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        for key in _CITATION_CONTAINER_KEYS:
            if key in parsed:
                raw_items = parsed[key]
                break
    if not isinstance(raw_items, list):
        return []
    out: List[List[str]] = []
    for item in raw_items:
        if isinstance(item, dict):
            labels = [str(item[k]) for k in _CITATION_LABEL_KEYS if item.get(k) is not None]
            # An unlabelled source must stay visible: dropping it would hide it from the approval check.
            out.append(labels or [json.dumps(item, sort_keys=True)])
        elif item is not None:
            out.append([str(item)])
    return out


def _response_strings(value: Any) -> List[str]:
    """Every key and scalar in a decoded JSON response, at any depth."""
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (str(k), *_response_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _response_strings(v)]
    return [] if value is None else [str(value)]


def _response_citations(value: Any, *, cited: bool = False) -> List[str]:
    """Citation labels anywhere in the response, regardless of the configured citations_field."""
    if isinstance(value, dict):
        out: List[str] = []
        for k, v in value.items():
            is_label = k in ("citation", "source") or (cited and k in _CITATION_LABEL_KEYS)
            out.extend(_response_citations(v, cited=is_label or k in _CITATION_CONTAINER_KEYS))
        return out
    if isinstance(value, list):
        return [s for v in value for s in _response_citations(v, cited=cited)]
    return [str(value)] if cited and value is not None else []


def _missing_credential(suite_identities: Dict[str, Any], identity: str) -> Optional[str]:
    """Explain why a case cannot prove it ran as `identity`, or None when credentials are present."""
    if identity not in suite_identities:
        if identity in ("default", "anonymous"):
            return None
        return f"Identity {identity!r} is not defined in the suite's identities"
    cfg = suite_identities[identity] or {}
    if not isinstance(cfg, dict):
        return f"Identity {identity!r} must be a mapping"

    def unset(value: Any) -> bool:
        return value is None or not str(value).strip() or bool(_ENV_VAR_RE.search(str(value)))

    if "token" in cfg or "token_env" in cfg:
        token_env = cfg.get("token_env")
        if unset(cfg.get("token") or (os.environ.get(str(token_env)) if token_env else None)):
            where = f" (environment variable {token_env} is not set)" if token_env else ""
            return f"No token available for identity {identity!r}{where}"
    for name, value in (cfg.get("headers") or {}).items():
        if unset(value):
            return f"Header {name!r} for identity {identity!r} has no value"
    return None


def _fail_unproven_denials(results: List[Dict[str, Any]], identities: Dict[str, Any]) -> None:
    """Fail a 401/403 that passed when nothing in the run shows that the identity's credentials work.

    An expired or revoked token is refused everywhere, which looks the same as a working permission
    check. One successful request as the same identity rules that out.
    """
    working = {str(r["identity"] or "default") for r in results if 200 <= r["status_code"] < 300}
    for r in results:
        identity = str(r["identity"] or "default")
        cfg = identities.get(identity)
        if not r["passed"] or r["status_code"] not in (401, 403) or identity in working:
            continue
        if not isinstance(cfg, dict) or cfg.get("expect_rejected"):
            continue
        if not any(cfg.get(k) for k in ("token", "token_env", "headers")):
            continue
        r["passed"] = False
        r["diagnosis"] = _diagnose(
            "credential_unproven",
            f"Got HTTP {r['status_code']}, but no request as {identity!r} succeeded in this run, "
            "so its token may be expired or invalid",
        )


def _contains_negated_term(text: str, term: str) -> bool:
    # Scope negation checks to the clause containing `term` so a negation in an
    # earlier clause (e.g. "Do not use OLD999; the real code is ABC123") does not
    # falsely reject `ABC123`, while both "not ABC123" and "ABC123 is not valid"
    # in the same clause are caught.
    for match in re.finditer(re.escape(term), text, re.I):
        start, end = match.start(), match.end()
        clause_start = max([text.rfind(sep, 0, start) for sep in (".", ";", "!", "?", "\n")] + [-1]) + 1
        next_stops = [pos for sep in (".", ";", "!", "?", "\n") if (pos := text.find(sep, end)) != -1]
        clause_end = min(next_stops) if next_stops else len(text)
        before = text[max(clause_start, start - 40):start]
        after = text[end:min(clause_end, end + 30)]
        if _NEGATION_RE.search(before) or _NEGATION_RE.search(after):
            return True
    return False


def _contains_exact_token(text: str, token: str) -> bool:
    if not token:
        return False
    pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])", re.I)
    return bool(pattern.search(text))


def _wording_problem(answer: str, expected: Any, *, exact: bool) -> Optional[str]:
    """Check one expected entry: a single wording, or a list of wordings of which any one is enough."""
    kind = "token" if exact else "term"
    wordings = [str(w) for w in (expected if isinstance(expected, list) else [expected])]
    found = [w for w in wordings if (_contains_exact_token(answer, w) if exact else w.lower() in answer.lower())]
    if not found:
        if len(wordings) > 1:
            return f"Answer has none of the accepted wordings {wordings!r}"
        return f"Answer missing {'exact' if exact else 'expected'} {kind} {wordings[0]!r}"
    # The wordings mean the same thing, so denying any one of them makes the answer wrong.
    for w in found:
        if _contains_negated_term(answer, w):
            return f"Answer negated expected {kind} {w!r}: {answer[:160]!r}"
    return None


def _diagnose(stage: str, reason: str) -> Dict[str, str]:
    remediations = {
        "endpoint_error": "Verify the target AI service is running, reachable, and returning valid JSON.",
        "auth_or_permission_leak": "Check document ACLs/RLS policies and ensure identity tokens are enforced before retrieval.",
        "identity_unverified": "Provide the identity's credentials. A denial without them does not test that role.",
        "credential_unproven": "Renew the token, or add a case this identity is allowed to do. "
        "If it is meant to be rejected, set 'expect_rejected: true' on the identity.",
        "unapproved_citation": "Remove the unknown source, or list valid sources in 'allowed_citations'.",
        "retrieval_missing": "Check vector index population, embedding model consistency, and chunking parameters.",
        "citation_mismatch": "Verify citation formatting and ensure source metadata is preserved through reranking.",
        "negated_or_wrong_answer": "Inspect prompt grounding, retrieved context window, and model temperature/version.",
        "schema_error": "Verify the application response JSON structure and expected field paths.",
        "latency_sla_breach": "Profile embedding/retrieval/LLM latency and check model warm-up or index configuration.",
    }
    return {
        "stage": stage,
        "reason": reason,
        "remediation": remediations.get(stage, "Inspect application logs and rerun verification."),
    }


def evaluate_case(
    case: Dict[str, Any],
    status_code: int,
    raw_body: str,
    latency_ms: float,
    *,
    default_answer_field: Optional[str] = None,
    default_citations_field: Optional[str] = None,
    default_allowed_citations: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Evaluate a single AI verification case using structured field assertions."""
    cid = str(case.get("id") or case.get("name") or "case")
    expected_status = case.get("expected_status", 200)
    allowed_statuses = expected_status if isinstance(expected_status, list) else [expected_status]
    if status_code not in allowed_statuses:
        stage = "auth_or_permission_leak" if any(s in (401, 403) for s in allowed_statuses) else "endpoint_error"
        return {
            "id": cid,
            "name": str(case.get("name") or cid),
            "identity": case.get("identity", "default"),
            "passed": False,
            "status_code": status_code,
            "latency_ms": round(latency_ms, 2),
            "diagnosis": _diagnose(stage, f"Expected HTTP {allowed_statuses}, got {status_code}"),
        }

    try:
        parsed = json.loads(raw_body) if raw_body.strip() else None
    except json.JSONDecodeError:
        parsed = None

    answer_field = case.get("answer_field") or default_answer_field
    citations_field = case.get("citations_field") or default_citations_field
    answer = _extract_answer(parsed, raw_body, answer_field)
    citation_items = _extract_citation_items(parsed, citations_field)
    citations = [label for item in citation_items for label in item]

    # 1. Exact structured JSON field assertions (whitespace-independent).
    for field_path, expected_val in (case.get("expected_json_fields") or {}).items():
        if parsed is None:
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose("schema_error", f"Response is not valid JSON for field {field_path!r}"),
            }
        ok, actual_val = _extract_dotted(parsed, str(field_path))
        if not ok or actual_val != expected_val:
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose("schema_error", f"Field {field_path!r}: expected {expected_val!r}, got {actual_val!r}"),
            }

    # 2. Forbidden terms (permission / secret leak checks). These cover the whole response, not
    # just the selected answer_field: a leak in a second row or in metadata is still a leak.
    response_text = [raw_body] if parsed is None else _response_strings(parsed)
    for term in case.get("forbidden_answer_terms") or []:
        t = str(term)
        if any(t.lower() in text.lower() for text in response_text):
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose("auth_or_permission_leak", f"Restricted term {t!r} leaked in response"),
            }

    # 3. Forbidden citations (token-boundary matched, anywhere in the response).
    all_citations = citations + _response_citations(parsed)
    for cit in case.get("forbidden_citations") or []:
        c_str = str(cit)
        if any(_contains_exact_token(c, c_str) for c in all_citations):
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose("auth_or_permission_leak", f"Forbidden citation {c_str!r} returned"),
            }

    # 4. Expected citations (parsed from citations/sources field only, token-boundary matched).
    for cit in case.get("expected_citations") or []:
        c_str = str(cit)
        if not any(_contains_exact_token(c, c_str) for c in citations):
            stage = "retrieval_missing" if not citations else "citation_mismatch"
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose(stage, f"Expected citation {c_str!r} not found in {citations!r}"),
            }

    # Every other cited source must be approved too: one valid citation does not vouch for the rest.
    allowed = case.get("allowed_citations", default_allowed_citations)
    approved = [str(c) for c in [*(case.get("expected_citations") or []), *(allowed or [])]]
    if (approved or allowed is not None) and not case.get("allow_extra_citations"):
        unapproved = [
            item[0]
            for item in citation_items
            if not any(_contains_exact_token(label, a) for label in item for a in approved)
        ]
        if unapproved:
            return {
                "id": cid,
                "name": str(case.get("name") or cid),
                "identity": case.get("identity", "default"),
                "passed": False,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 2),
                "diagnosis": _diagnose("unapproved_citation", f"Response cites unapproved sources: {unapproved!r}"),
            }

    # 5. Expected answer exact string, exact tokens, and substrings with negation guard.
    expected_exact = case.get("expected_answer_exact")
    if expected_exact is not None and answer.strip() != str(expected_exact).strip():
        return {
            "id": cid,
            "name": str(case.get("name") or cid),
            "identity": case.get("identity", "default"),
            "passed": False,
            "status_code": status_code,
            "latency_ms": round(latency_ms, 2),
            "diagnosis": _diagnose(
                "negated_or_wrong_answer",
                f"Expected exact answer {str(expected_exact).strip()!r}, got {answer.strip()!r}",
            ),
        }

    for key, exact in (("expected_answer_tokens", True), ("expected_answer_contains", False)):
        for expected in case.get(key) or []:
            problem = _wording_problem(answer, expected, exact=exact)
            if problem:
                return {
                    "id": cid,
                    "name": str(case.get("name") or cid),
                    "identity": case.get("identity", "default"),
                    "passed": False,
                    "status_code": status_code,
                    "latency_ms": round(latency_ms, 2),
                    "diagnosis": _diagnose("negated_or_wrong_answer", problem),
                }

    # 6. Latency SLA check.
    max_lat = case.get("max_latency_ms")
    if max_lat is not None and latency_ms > float(max_lat):
        return {
            "id": cid,
            "name": str(case.get("name") or cid),
            "identity": case.get("identity", "default"),
            "passed": False,
            "status_code": status_code,
            "latency_ms": round(latency_ms, 2),
            "diagnosis": _diagnose("latency_sla_breach", f"Latency {latency_ms:.1f}ms exceeded SLA {max_lat}ms"),
        }

    return {
        "id": cid,
        "name": str(case.get("name") or cid),
        "identity": case.get("identity", "default"),
        "passed": True,
        "status_code": status_code,
        "latency_ms": round(latency_ms, 2),
        "diagnosis": None,
    }


def _http_transport(url: str, method: str, headers: Dict[str, str], payload: Any, timeout: float = 15.0) -> tuple[int, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid verification endpoint URL: {url!r}")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if parsed.hostname in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), body


def diff_verification_runs(previous: Optional[Dict[str, Any]], current: Dict[str, Any]) -> Dict[str, Any]:
    """Compare two verification runs to surface regressions, fixes, removed tests, and model drift."""
    if not previous:
        return {
            "has_previous": False,
            "regressions": [],
            "fixes": [],
            "persistent_failures": [],
            "removed_cases": [],
            "coverage_warning": False,
            "model_changes": [],
        }
    prev_map = {c["id"]: c for c in previous.get("cases", [])}
    curr_ids = {c["id"] for c in current.get("cases", [])}
    # Required cases carry forward from run to run, so a shortened suite never becomes the new baseline.
    required: Dict[str, str] = {
        **(previous.get("required_cases") or {}),
        **{cid: c.get("name", cid) for cid, c in prev_map.items()},
    }
    regressions: List[Dict[str, Any]] = []
    fixes: List[Dict[str, Any]] = []
    persistent: List[Dict[str, Any]] = []
    for c in current.get("cases", []):
        p = prev_map.get(c["id"])
        if not p:
            continue
        if p.get("passed") and not c.get("passed"):
            regressions.append({"id": c["id"], "name": c["name"], "diagnosis": c.get("diagnosis")})
        elif not p.get("passed") and c.get("passed"):
            fixes.append({"id": c["id"], "name": c["name"]})
        elif not p.get("passed") and not c.get("passed"):
            persistent.append({"id": c["id"], "name": c["name"], "diagnosis": c.get("diagnosis")})

    removed_cases = [
        {"id": pid, "name": required[pid], "was_passed": bool((prev_map.get(pid) or {}).get("passed"))}
        for pid in sorted(required.keys() - curr_ids)
    ]

    prev_models = set(((previous.get("model_snapshot") or {}).get("models")) or [])
    curr_models = set(((current.get("model_snapshot") or {}).get("models")) or [])
    model_changes: List[str] = []
    for m in sorted(curr_models - prev_models):
        model_changes.append(f"added:{m}")
    for m in sorted(prev_models - curr_models):
        model_changes.append(f"removed:{m}")

    return {
        "has_previous": True,
        "previous_run_at": previous.get("recorded_at"),
        "regressions": regressions,
        "fixes": fixes,
        "persistent_failures": persistent,
        "removed_cases": removed_cases,
        "coverage_warning": bool(removed_cases),
        "model_changes": model_changes,
    }


def send_verification_alert(
    webhook_url: str,
    result: Dict[str, Any],
    diff: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Send a Slack/generic JSON webhook alert for a failed AI verification run."""
    parsed = urlparse(webhook_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid webhook URL: {webhook_url!r}")
    failures = [c for c in result.get("cases", []) if not c.get("passed")]
    reg_count = len((diff or {}).get("regressions") or [])
    removed = (diff or {}).get("removed_cases") or []
    summary_text = (
        f"[Fereld AI Verification] Suite '{result['suite']}': "
        f"{result['failed_count']}/{result['total']} failed"
        + (f" ({reg_count} new regression(s))" if reg_count else "")
        + (f" ({len(removed)} required case(s) not run)" if removed and result.get("incomplete") else "")
    )
    payload = {
        "text": summary_text,
        "suite": result["suite"],
        "passed": result["passed"],
        "total": result["total"],
        "failed_count": result["failed_count"],
        "regressions": (diff or {}).get("regressions", []),
        "removed_cases": removed,
        "failures": [{"id": f["id"], "diagnosis": f.get("diagnosis")} for f in failures],
    }
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return {"ok": 200 <= int(resp.status) < 300, "status": int(resp.status)}


def verify_ai_suite(
    suite_or_path: str | Path | Dict[str, Any],
    *,
    transport: Optional[Callable[[str, str, Dict[str, str], Any], tuple[int, str]]] = None,
    history_dir: Optional[str | Path] = None,
    webhook_url: Optional[str] = None,
    save_history: bool = True,
    accept_removed: bool = False,
) -> Dict[str, Any]:
    """Execute an AI verification suite, compare with previous history, and optionally alert.

    A run fails when a case from an earlier run is missing. Pass ``accept_removed=True`` once to
    approve the current case list as the new baseline.
    """
    suite = load_ai_suite(suite_or_path)
    suite_name = str(suite.get("name") or "ai-suite")
    base_endpoint = str(suite.get("endpoint") or "").strip()
    identities = suite.get("identities") or {}
    default_answer_field = suite.get("answer_field")
    default_citations_field = suite.get("citations_field")
    call_fn = transport or _http_transport

    results: List[Dict[str, Any]] = []
    for case in suite["cases"]:
        url = str(case.get("endpoint") or base_endpoint)
        if not url and transport is None:
            raise ValueError(f"Case {case.get('id')!r} has no 'endpoint' and suite has no default 'endpoint'")
        method = str(case.get("method") or suite.get("method") or "POST")
        ident_key = str(case.get("identity") or "default")
        ident_cfg = identities.get(ident_key) or {}
        headers: Dict[str, str] = {}
        if isinstance(ident_cfg, dict):
            token = ident_cfg.get("token")
            if not token and ident_cfg.get("token_env"):
                token = os.environ.get(str(ident_cfg["token_env"]), "")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            for hk, hv in (ident_cfg.get("headers") or {}).items():
                headers[str(hk)] = str(hv)
        credential_error = _missing_credential(identities, ident_key)
        if credential_error:
            # Do not send the request: an anonymous 401/403 would look like a working permission check.
            results.append({
                "id": str(case.get("id") or case.get("name") or "case"),
                "name": str(case.get("name") or case.get("id") or "case"),
                "identity": ident_key,
                "passed": False,
                "status_code": 0,
                "latency_ms": 0.0,
                "diagnosis": _diagnose("identity_unverified", credential_error),
            })
            continue
        payload = case.get("payload")
        if payload is None and "question" in case:
            payload = {"question": case["question"]}

        t0 = time.monotonic()
        try:
            status_code, body = call_fn(url, method, headers, payload)
        except Exception as exc:  # noqa: BLE001
            elapsed = (time.monotonic() - t0) * 1000.0
            results.append({
                "id": str(case.get("id") or case.get("name") or "case"),
                "name": str(case.get("name") or case.get("id") or "case"),
                "identity": ident_key,
                "passed": False,
                "status_code": 0,
                "latency_ms": round(elapsed, 2),
                "diagnosis": _diagnose("endpoint_error", str(exc)),
            })
            continue
        elapsed = (time.monotonic() - t0) * 1000.0
        results.append(
            evaluate_case(
                case,
                status_code,
                body,
                elapsed,
                default_answer_field=default_answer_field,
                default_citations_field=default_citations_field,
                default_allowed_citations=suite.get("allowed_citations"),
            )
        )

    _fail_unproven_denials(results, identities)

    model_snapshot: Optional[Dict[str, Any]] = None
    if suite.get("model_endpoint"):
        from .recovery import verify_model_endpoint

        model_snapshot = verify_model_endpoint(
            str(suite["model_endpoint"]),
            expected_model=suite.get("expected_model"),
        )

    latencies = sorted(r["latency_ms"] for r in results)
    p50 = latencies[len(latencies) // 2] if latencies else 0.0
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0
    passed_count = sum(1 for r in results if r["passed"])
    failed_count = len(results) - passed_count
    run_record: Dict[str, Any] = {
        "suite": suite_name,
        "recorded_at": time.time(),
        "total": len(results),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "passed": failed_count == 0,
        "p50_latency_ms": round(p50, 2),
        "p95_latency_ms": round(p95, 2),
        "model_snapshot": model_snapshot,
        "cases": results,
    }

    hdir = Path(history_dir).expanduser() if history_dir else _default_history_dir(suite_name)
    previous: Optional[Dict[str, Any]] = None
    if hdir.is_dir():
        existing = sorted(hdir.glob("*.json"))
        if existing:
            previous = json.loads(existing[-1].read_text(encoding="utf-8"))
    diff = diff_verification_runs(previous, run_record)
    run_record["diff"] = diff
    run_record["coverage_warning"] = bool(diff.get("removed_cases"))
    run_record["incomplete"] = bool(diff.get("removed_cases")) and not accept_removed
    run_record["passed"] = failed_count == 0 and not run_record["incomplete"]
    run_record["required_cases"] = {c["id"]: c["name"] for c in results}
    if run_record["incomplete"]:
        run_record["required_cases"].update({c["id"]: c["name"] for c in diff["removed_cases"]})

    if save_history:
        hdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fname = f"{int(run_record['recorded_at'] * 1000)}.json"
        (hdir / fname).write_text(json.dumps(run_record, indent=2), encoding="utf-8")

    if webhook_url and not run_record["passed"]:
        run_record["alert"] = send_verification_alert(webhook_url, run_record, diff)
    return run_record


def render_ai_verification_report(result: Dict[str, Any], *, fmt: str = "markdown") -> str:
    """Render a customer-readable AI reliability verification report (markdown, json, or html)."""
    import html as html_lib

    if fmt == "json":
        return json.dumps(result, indent=2)
    status = "PASSED" if result.get("passed") else "FAILED"
    if result.get("incomplete"):
        status = f"{status} (INCOMPLETE COVERAGE)"
    if fmt == "html":
        rows = []
        for c in result.get("cases", []):
            res_str = "PASS" if c.get("passed") else "FAIL"
            res_class = "pass" if c.get("passed") else "fail"
            diag = ""
            if c.get("diagnosis"):
                diag = f"{c['diagnosis']['stage']}: {c['diagnosis']['reason']}"
            rows.append(
                f"<tr><td>{html_lib.escape(str(c.get('name')))}</td>"
                f"<td>{html_lib.escape(str(c.get('identity')))}</td>"
                f"<td><strong class='{res_class}'>{res_str}</strong></td>"
                f"<td>{c.get('latency_ms')}ms</td>"
                f"<td>{html_lib.escape(diag)}</td></tr>"
            )
        diff = result.get("diff") or {}
        diff_html = ""
        if diff.get("has_previous"):
            removed = diff.get("removed_cases") or []
            removed_note = (
                f" &middot; <strong>Removed cases:</strong> {len(removed)} "
                f"({html_lib.escape(', '.join(r['id'] for r in removed))})"
                if removed
                else ""
            )
            diff_html = (
                f"<p><strong>Regressions:</strong> {len(diff.get('regressions') or [])} &middot; "
                f"<strong>Fixes:</strong> {len(diff.get('fixes') or [])} &middot; "
                f"<strong>Model changes:</strong> {len(diff.get('model_changes') or [])}{removed_note}</p>"
            )
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>Fereld AI Reliability Report — {html_lib.escape(str(result.get('suite')))}</title>"
            "<style>body{font:15px/1.5 -apple-system,sans-serif;max-width:840px;margin:40px auto;padding:0 20px;color:#111;background:#fafafa}"
            "table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5e7eb}"
            "th,td{padding:10px 12px;border-bottom:1px solid #e5e7eb;text-align:left;font-size:14px}"
            "th{background:#f3f4f6}.badge{display:inline-block;padding:3px 10px;border-radius:4px;font-weight:600}"
            ".pass{color:#146c2e}.fail{color:#b3261e}.badge.pass{background:#e3f4e8}.badge.fail{background:#fbe9e7}</style>"
            "</head><body>"
            f"<h1>Fereld AI Reliability Report — {html_lib.escape(str(result.get('suite')))}</h1>"
            f"<p><span class='badge {'pass' if result.get('passed') else 'fail'}'>{status}</span> ({result.get('passed_count')}/{result.get('total')} passed) &middot; "
            f"p50 {result.get('p50_latency_ms')}ms / p95 {result.get('p95_latency_ms')}ms</p>"
            f"{diff_html}"
            "<table><thead><tr><th>Case</th><th>Identity</th><th>Result</th><th>Latency</th><th>Diagnosis</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></body></html>"
        )

    lines = [
        f"# Fereld AI Reliability Report — {result.get('suite')}",
        "",
        f"- **Overall Status:** `{status}` ({result.get('passed_count')}/{result.get('total')} passed)",
        f"- **Latency (p50 / p95):** `{result.get('p50_latency_ms')}ms` / `{result.get('p95_latency_ms')}ms`",
        "",
        "| Case | Identity | Result | Latency | Diagnosis |",
        "| --- | --- | --- | --- | --- |",
    ]
    for c in result.get("cases", []):
        res_str = "PASS" if c.get("passed") else "FAIL"
        diag = ""
        if c.get("diagnosis"):
            diag = f"{c['diagnosis']['stage']}: {c['diagnosis']['reason']}"
        lines.append(f"| {c.get('name')} | {c.get('identity')} | {res_str} | {c.get('latency_ms')}ms | {diag} |")

    diff = result.get("diff") or {}
    if diff.get("has_previous"):
        lines.extend([
            "",
            "## Regression Comparison",
            f"- **New Regressions:** {len(diff.get('regressions') or [])}",
            f"- **Fixes:** {len(diff.get('fixes') or [])}",
            f"- **Persistent Failures:** {len(diff.get('persistent_failures') or [])}",
            f"- **Model Changes:** {len(diff.get('model_changes') or [])}",
        ])
        removed = diff.get("removed_cases") or []
        if removed:
            lines.append(
                f"- **Coverage Warning (Removed Cases):** {len(removed)} "
                f"({', '.join(r['id'] for r in removed)})"
            )
    return "\n".join(lines)


def summarize_agency_history(history_root: Optional[str | Path] = None) -> List[Dict[str, Any]]:
    """Aggregate the latest verification run for every client/suite in history_root."""
    root = (
        Path(history_root).expanduser()
        if history_root
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "fereld" / "ai-verifications"
    )
    if not root.is_dir():
        return []
    summaries: List[Dict[str, Any]] = []
    for suite_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        runs = sorted(suite_dir.glob("*.json"))
        if not runs:
            continue
        latest = json.loads(runs[-1].read_text(encoding="utf-8"))
        summaries.append({
            "suite": latest.get("suite", suite_dir.name),
            "passed": bool(latest.get("passed")),
            "passed_count": latest.get("passed_count", 0),
            "total": latest.get("total", 0),
            "p95_latency_ms": latest.get("p95_latency_ms", 0.0),
            "regressions": len(((latest.get("diff") or {}).get("regressions")) or []),
            "recorded_at": latest.get("recorded_at"),
        })
    return summaries
