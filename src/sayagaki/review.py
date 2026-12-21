"""Run one appraisal."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from sayagaki.config import Settings
from sayagaki.diff import ReviewDiff, snapshot_digest
from sayagaki.fingerprint import normalize_title, stamp
from sayagaki.gates import run_verify, scan_secrets
from sayagaki.llm import ChatClient
from sayagaki.models import BLOCKING, Appraisal, Finding, ModelCall
from sayagaki.prompts import ADJUDICATOR_SYSTEM, SCOUT_SYSTEM, adjudicator_user, scout_user
from sayagaki.spend import SpendLimit, admit_review
from sayagaki.store import (
    carry_forward_open,
    coverage_complete,
    load_state,
    prior_review,
    review_key,
    review_record,
    save_review_record,
)


class RoundLimit(RuntimeError):
    """Raised when the branch already used its review rounds."""


def _usable_finding(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    title = str(item.get("title") or "").strip()
    path = str(item.get("path") or "").strip()
    return bool(title and path)


def _checked_scout(payload: dict, call: ModelCall) -> tuple[dict, ModelCall]:
    if call.ok and not _scout_schema_ok(payload):
        call.ok = False
        call.error = call.error or "scout reply missing findings list or has malformed entries"
    return payload, call


def _scout_schema_ok(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    items = payload.get("findings")
    if not isinstance(items, list):
        return False
    return all(_usable_finding(item) for item in items)


def _adjudication_decision_ok(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    fingerprint = str(item.get("fingerprint") or "").strip()
    if not fingerprint:
        return False
    return isinstance(item.get("keep"), bool)


def _adjudication_schema_ok(payload: dict, disputed: list[Finding]) -> bool:
    if not isinstance(payload, dict):
        return False
    items = payload.get("findings")
    if not isinstance(items, list):
        return False
    if not all(_adjudication_decision_ok(item) for item in items):
        return False
    if not disputed:
        return True
    decided = {
        str(item.get("fingerprint") or "").strip()
        for item in items
        if isinstance(item, dict)
    }
    return {item.fingerprint for item in disputed}.issubset(decided)


def _stored_truncated(previous: dict, diff: ReviewDiff) -> bool:
    if "truncated" in previous:
        return bool(previous.get("truncated"))
    return diff.truncated


def _findings_from_payload(payload: dict, source: str) -> list[Finding]:
    items = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    out: list[Finding] = []
    for item in items[:8]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        path = str(item.get("path") or "").strip()
        if not title or not path:
            continue
        severity = str(item.get("severity") or "minor").strip().lower()
        if severity not in {"critical", "major", "minor", "info"}:
            severity = "minor"
        try:
            line = int(item.get("line") or 1)
        except (TypeError, ValueError):
            line = 1
        out.append(
            Finding(
                path=path,
                line=max(line, 1),
                severity=severity,
                category=str(item.get("category") or "correctness").strip() or "correctness",
                title=title,
                detail=str(item.get("detail") or "").strip(),
                evidence=str(item.get("evidence") or "").strip()[:240],
                source=source,
            )
        )
    return stamp(out)


def _same_issue(left: Finding, right: Finding) -> bool:
    if left.path != right.path or left.category != right.category:
        return False
    if left.fingerprint and left.fingerprint == right.fingerprint:
        return True
    return normalize_title(left.title) == normalize_title(right.title)


def merge_scouts(
    scout_a: list[Finding], scout_b: list[Finding]
) -> tuple[list[Finding], list[Finding]]:
    confirmed: list[Finding] = []
    disputed: list[Finding] = []
    used_b: set[int] = set()
    for left in scout_a:
        match_idx = next(
            (
                idx
                for idx, right in enumerate(scout_b)
                if idx not in used_b and _same_issue(left, right)
            ),
            None,
        )
        if match_idx is None:
            disputed.append(left)
            continue
        used_b.add(match_idx)
        right = scout_b[match_idx]
        chosen = left if _rank(left.severity) >= _rank(right.severity) else right
        chosen.confirmed = True
        chosen.source = "consensus"
        confirmed.append(chosen)
    for idx, right in enumerate(scout_b):
        if idx not in used_b:
            disputed.append(right)
    return stamp(confirmed), stamp(disputed)


def _rank(severity: str) -> int:
    return {"info": 0, "minor": 1, "major": 2, "critical": 3}.get(severity, 1)


CREDIT_SUMMARY = (
    "The review is incomplete because the model workspace is out of credits. "
    "Add credits, then re-run the review."
)


def _http_status(error: str) -> int | None:
    text = (error or "").strip()
    if not text.upper().startswith("HTTP "):
        return None
    token = text.split(":", 1)[0].split()
    if len(token) < 2 or not token[1].isdigit():
        return None
    return int(token[1])


def _credit_shortage(error: str) -> bool:
    """True for HTTP 402/403 wallet text, not usage-accounting or 429 quota."""
    status = _http_status(error)
    if status not in {402, 403}:
        return False
    text = (error or "").lower()
    tokens = ("budget", "credits", "payment required")
    return any(token in text for token in tokens)


def _credit_gap(call_a: ModelCall, call_b: ModelCall) -> bool:
    """True when every failed scout is a wallet miss. Does not cover the adjudicator."""
    failed = [call for call in (call_a, call_b) if not call.ok]
    return bool(failed) and all(_credit_shortage(call.error) for call in failed)


def _incomplete_coverage(call_a: ModelCall, call_b: ModelCall) -> Finding:
    failed = []
    if not call_a.ok:
        failed.append(f"Scout A: {call_a.error or 'unparseable reply'}")
    if not call_b.ok:
        failed.append(f"Scout B: {call_b.error or 'unparseable reply'}")
    return Finding(
        path="sayagaki",
        line=1,
        severity="major",
        category="coverage",
        title="Incomplete scout coverage",
        detail=(
            "A scout reply was missing, failed, or unparseable. "
            "Incomplete scout coverage is not a clean appraisal."
        ),
        evidence="; ".join(failed)[:800],
        source="gate",
        blocking=True,
    )


def _incomplete_adjudication(judge_call: ModelCall, *, schema_ok: bool) -> Finding:
    if judge_call.ok and not schema_ok:
        evidence = "Adjudicator reply missing findings list or incomplete decisions"
        detail = (
            "The adjudicator reply was schema-invalid or incomplete for disputed items. "
            "Incomplete adjudication is not a clean appraisal."
        )
    else:
        evidence = judge_call.error or "unparseable reply"
        detail = (
            "The adjudicator reply was missing, failed, or unparseable. "
            "Incomplete adjudication is not a clean appraisal."
        )
    return Finding(
        path="sayagaki",
        line=1,
        severity="major",
        category="coverage",
        title="Incomplete adjudication",
        detail=detail,
        evidence=evidence[:240],
        source="gate",
        blocking=True,
    )


def apply_adjudication(disputed: list[Finding], payload: dict) -> list[Finding]:
    decisions = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(decisions, list):
        return []
    by_fp = {item.fingerprint: item for item in disputed}
    kept: list[Finding] = []
    for decision in decisions:
        if not isinstance(decision, dict) or not decision.get("keep"):
            continue
        fingerprint = str(decision.get("fingerprint") or "").strip()
        finding = by_fp.get(fingerprint)
        if finding is None:
            continue
        severity = str(decision.get("severity") or finding.severity).lower()
        if severity in {"critical", "major", "minor", "info"}:
            finding.severity = severity
        detail = str(decision.get("detail") or "").strip()
        if detail:
            finding.detail = detail
        finding.confirmed = True
        finding.source = "adjudicator"
        kept.append(finding)
    return stamp(kept)


def _drop_closed(
    findings: list[Finding], closed: set[str], changed_paths: set[str]
) -> list[Finding]:
    kept: list[Finding] = []
    for item in findings:
        if item.source == "gate":
            kept.append(item)
            continue
        if item.fingerprint in closed and item.path not in changed_paths:
            continue
        kept.append(item)
    return kept


def replay_stored_review(settings: Settings, diff: ReviewDiff) -> Appraisal | None:
    """Return the committed appraisal for this head without a model round."""
    if not diff.head_sha:
        return None
    state = load_state(settings.state_path)
    key = review_key(diff.branch, diff.base_ref)
    previous = prior_review(state, key)
    if int(previous.get("rounds") or 0) <= 0:
        return None
    if str(previous.get("last_head") or "") != diff.head_sha:
        return None
    if not coverage_complete(previous):
        verdict = str(previous.get("verdict") or "")
        has_blocking = any(
            isinstance(item, dict) and item.get("blocking")
            for item in (previous.get("findings") or [])
        )
        if verdict == "comment" and not has_blocking:
            return None
    if not _stored_replay_is_trustworthy(previous):
        return None
    appraisal = _cached_appraisal(previous, diff)
    notes = list(appraisal.notes)
    notes.insert(0, "Replayed the stored appraisal for this head.")
    return Appraisal(
        verdict=appraisal.verdict,
        summary=appraisal.summary,
        findings=appraisal.findings,
        calls=appraisal.calls,
        round=appraisal.round,
        incremental=appraisal.incremental,
        truncated=appraisal.truncated,
        base_ref=appraisal.base_ref,
        head_sha=appraisal.head_sha,
        branch=appraisal.branch,
        notes=notes,
        blocking_floor=appraisal.blocking_floor,
    )


def run_review(
    settings: Settings,
    diff: ReviewDiff,
    client: ChatClient | None,
    *,
    verify: bool,
    gates_only: bool,
    again: bool,
    recovery: bool = False,
    reason: str = "",
) -> Appraisal:
    state = load_state(settings.state_path)
    key = review_key(diff.branch, diff.base_ref)
    previous = prior_review(state, key)
    head_matches = bool(diff.head_sha) and previous.get("last_head") == diff.head_sha
    rounds_done = int(previous.get("rounds") or 0) if head_matches else 0
    content_hash = hashlib.sha256(diff.text.encode("utf-8")).hexdigest()
    snapshot_hash = diff.snapshot_hash or snapshot_digest(diff.text)
    if (
        not gates_only
        and not again
        and rounds_done > 0
        and coverage_complete(previous)
        and _cached_snapshot_matches(previous, diff, snapshot_hash, verify=verify)
    ):
        return _cached_appraisal(previous, diff)

    if not gates_only and rounds_done >= settings.max_rounds and not again:
        raise RoundLimit(
            f"This branch already has {rounds_done} review rounds. Pass --again to run another."
        )

    notes: list[str] = []
    findings = scan_secrets(diff)
    if verify:
        verify_finding = run_verify(settings.repo)
        if verify_finding is not None:
            findings.append(verify_finding)
            if verify_finding.blocking:
                notes.append("Verify failed, so the model review was skipped.")
                gates_only = True

    calls: list[ModelCall] = []
    covered = False
    if not gates_only:
        if client is None:
            raise RuntimeError("No model client is configured.")
        if not diff.text.strip():
            notes.append("The diff is empty.")
            covered = True
        else:
            repository = settings.spend_repository or settings.repo.name
            blocked = admit_review(
                settings.spend_path,
                repository=repository,
                head_sha=diff.head_sha,
                hour_limit=settings.max_reviews_per_hour,
                day_limit=settings.max_reviews_per_repo_per_day,
                channel=settings.spend_channel,
                pr_key=settings.spend_pr or diff.branch,
                pr_hour_limit=settings.max_reviews_per_pr_per_hour,
                recovery=recovery,
                recovery_limit=settings.max_review_recoveries_per_pr_per_hour,
                reason=reason,
            )
            if blocked:
                raise SpendLimit(blocked)
            open_findings = previous.get("findings") or []
            user = scout_user(diff.text, incremental=diff.incremental, open_findings=open_findings)
            with ThreadPoolExecutor(max_workers=2) as pool:
                future_a = pool.submit(
                    client.complete,
                    role="scout_a",
                    model=settings.scout_a,
                    system=SCOUT_SYSTEM,
                    user=user,
                )
                future_b = pool.submit(
                    client.complete,
                    role="scout_b",
                    model=settings.scout_b,
                    system=SCOUT_SYSTEM,
                    user=user,
                )
                payload_a, call_a = future_a.result()
                payload_b, call_b = future_b.result()
            payload_a, call_a = _checked_scout(payload_a, call_a)
            payload_b, call_b = _checked_scout(payload_b, call_b)
            calls.extend([call_a, call_b])
            if not call_a.ok:
                payload_a, call_a = _checked_scout(
                    *client.complete(
                        role="scout_a",
                        model=settings.scout_a,
                        system=SCOUT_SYSTEM,
                        user=user,
                    )
                )
                calls.append(call_a)
            if not call_b.ok:
                payload_b, call_b = _checked_scout(
                    *client.complete(
                        role="scout_b",
                        model=settings.scout_b,
                        system=SCOUT_SYSTEM,
                        user=user,
                    )
                )
                calls.append(call_b)
            incomplete = not call_a.ok or not call_b.ok
            credit_gap = _credit_gap(call_a, call_b)
            adjudication_ok = True
            if not call_a.ok and not call_b.ok:
                if credit_gap:
                    notes.append(CREDIT_SUMMARY)
                else:
                    notes.append(
                        f"Both scouts failed: {call_a.error or call_b.error or 'no reply'}"
                    )
                    notes.append("Incomplete scout coverage is not a clean appraisal.")
                scout_a: list[Finding] = []
                scout_b: list[Finding] = []
                disputed: list[Finding] = []
            else:
                if not call_a.ok:
                    notes.append(f"Scout A failed: {call_a.error}")
                if not call_b.ok:
                    notes.append(f"Scout B failed: {call_b.error}")
                if incomplete:
                    if credit_gap:
                        notes.append(CREDIT_SUMMARY)
                    else:
                        notes.append("Incomplete scout coverage is not a clean appraisal.")
                scout_a = _findings_from_payload(payload_a, "scout_a") if call_a.ok else []
                scout_b = _findings_from_payload(payload_b, "scout_b") if call_b.ok else []
                confirmed, disputed = merge_scouts(scout_a, scout_b)
                needs_judge = [item for item in disputed if item.severity in BLOCKING] or [
                    item for item in confirmed if item.severity in BLOCKING
                ]
                judged: list[Finding] = []
                if disputed or needs_judge:
                    judge_user = adjudicator_user(
                        diff.text,
                        [
                            item.to_dict()
                            for item in disputed + confirmed
                            if item.severity in BLOCKING or item in disputed
                        ],
                    )
                    judge_payload, judge_call = client.complete(
                        role="adjudicator",
                        model=settings.adjudicator,
                        system=ADJUDICATOR_SYSTEM,
                        user=judge_user,
                    )
                    calls.append(judge_call)
                    if not (
                        judge_call.ok and _adjudication_schema_ok(judge_payload, disputed)
                    ):
                        judge_payload, judge_call = client.complete(
                            role="adjudicator",
                            model=settings.adjudicator,
                            system=ADJUDICATOR_SYSTEM,
                            user=judge_user,
                        )
                        calls.append(judge_call)
                    if judge_call.ok and _adjudication_schema_ok(judge_payload, disputed):
                        judged = apply_adjudication(disputed, judge_payload)
                        # Confirmed majors stay unless the adjudicator drops them.
                        dropped = {
                            str(item.get("fingerprint") or "").strip()
                            for item in (judge_payload.get("findings") or [])
                            if isinstance(item, dict) and item.get("keep") is False
                        }
                        confirmed = [
                            item for item in confirmed if item.fingerprint not in dropped
                        ]
                    else:
                        adjudication_ok = False
                        schema_ok = bool(judge_call.ok) and _adjudication_schema_ok(
                            judge_payload, disputed
                        )
                        if judge_call.ok:
                            notes.append(
                                "Adjudicator reply missing findings list or "
                                "incomplete decisions for disputed items."
                            )
                        else:
                            notes.append(f"Adjudicator failed: {judge_call.error}")
                        notes.append(
                            "Adjudication was unavailable, so disputed blocking findings were kept."
                        )
                        judged.extend(disputed)
                        findings.append(
                            _incomplete_adjudication(judge_call, schema_ok=schema_ok)
                        )
                findings.extend(confirmed)
                findings.extend(judged)
                # Non-blocking disputed findings that the adjudicator never saw stay notes.
                seen = {item.fingerprint for item in findings}
                for item in disputed:
                    if item.fingerprint not in seen and item.severity not in BLOCKING:
                        item.blocking = False
                        findings.append(item)
            # Scout wallet misses skip incomplete-coverage; adjudicator failure still blocks.
            if incomplete and not credit_gap:
                findings.append(_incomplete_coverage(call_a, call_b))
            covered = (not incomplete) and adjudication_ok

    closed = set(previous.get("closed") or [])
    findings = stamp(findings, floor=settings.blocking_floor)
    if not gates_only:
        findings = carry_forward_open(previous, findings, coverage_complete_now=covered)
        findings = stamp(findings, floor=settings.blocking_floor)
    findings = _drop_closed(findings, closed, diff.paths)
    blocking = [item for item in findings if item.blocking]
    verdict = "request_changes" if blocking else "comment"
    failed = [call for call in calls if not call.ok]
    # All failed calls (scouts and adjudicator) must be wallet; mixed 500s still block.
    wallet_miss = bool(failed) and all(_credit_shortage(call.error) for call in failed)
    if not blocking and wallet_miss:
        verdict = "skipped"
        summary = CREDIT_SUMMARY
    elif not findings:
        summary = "No defects found in this appraisal."
    elif blocking:
        summary = f"{len(blocking)} blocking finding(s) need a fix before merge."
    else:
        summary = f"{len(findings)} note(s). Nothing here blocks the change."

    if gates_only:
        round_no = rounds_done
    else:
        lock_head = str(previous.get("last_head") or "")
        lock_rounds = int(previous.get("rounds") or 0)
        lock_revision = int(previous.get("revision") or 0)
        record = review_record(
            previous,
            head_sha=diff.head_sha,
            findings=findings,
            changed_paths=diff.paths,
            summary=summary,
            coverage_complete=covered,
            truncated=diff.truncated,
            content_hash=content_hash,
            snapshot_hash=snapshot_hash,
            verified=verify,
            reviewed_chars=len(diff.text),
            calls=calls,
        )
        pr_key = str(settings.spend_pr or "")
        prior = previous or {}
        if pr_key.startswith("pr:"):
            record["pull_request"] = pr_key[3:]
        elif str(prior.get("pull_request") or "").strip():
            record["pull_request"] = str(prior.get("pull_request") or "").strip()
        if settings.spend_repository:
            record["repository"] = settings.spend_repository
        elif str(prior.get("repository") or "").strip():
            record["repository"] = str(prior.get("repository") or "").strip()
        record["updated"] = datetime.now(UTC).isoformat()
        if save_review_record(
            settings.state_path,
            key,
            record,
            expect_last_head=lock_head,
            expect_rounds=lock_rounds,
            expect_revision=lock_revision,
        ):
            round_no = int(record.get("rounds") or 1)
        else:
            notes.append("Concurrent review changed state; this appraisal was not stored.")
            verdict = "error"
            summary = "Concurrent review changed state; this appraisal was not stored."
            round_no = int(
                prior_review(load_state(settings.state_path), key).get("rounds") or lock_rounds or 1
            )

    return Appraisal(
        verdict=verdict,
        summary=summary,
        findings=findings,
        calls=calls,
        round=round_no,
        incremental=diff.incremental,
        truncated=diff.truncated,
        base_ref=diff.base_ref,
        head_sha=diff.head_sha,
        branch=diff.branch,
        notes=notes,
        blocking_floor=settings.blocking_floor,
    )


def _stored_replay_is_trustworthy(previous: dict) -> bool:
    verdict = str(previous.get("verdict") or "")
    has_blocking = any(
        isinstance(item, dict) and item.get("blocking")
        for item in (previous.get("findings") or [])
    )
    if verdict != "comment" or has_blocking:
        return True
    return bool(previous.get("snapshot_hash") or previous.get("content_hash"))


def _cached_snapshot_matches(
    previous: dict, diff: ReviewDiff, snapshot_hash: str, *, verify: bool
) -> bool:
    if not diff.head_sha or previous.get("last_head") != diff.head_sha:
        return False
    if verify and not bool(previous.get("verified")):
        return False
    if previous.get("truncated"):
        if not diff.truncated:
            return False
        stored_content = str(previous.get("content_hash") or "")
        current_text = hashlib.sha256(diff.text.encode("utf-8")).hexdigest()
        if not stored_content or stored_content != current_text:
            return False
    stored_snapshot = str(previous.get("snapshot_hash") or "")
    stored_content = str(previous.get("content_hash") or "")
    if stored_snapshot:
        return stored_snapshot == snapshot_hash
    current_text = hashlib.sha256(diff.text.encode("utf-8")).hexdigest()
    if stored_content:
        if diff.truncated:
            return False
        return stored_content in {snapshot_hash, current_text}
    # Upgrade path: old state has no content hash. Reuse only an unchanged head
    # whose current snapshot is complete enough to identify the reviewed bytes.
    if diff.truncated:
        return False
    return True


def _stored_calls(previous: dict) -> list[ModelCall]:
    calls: list[ModelCall] = []
    for item in previous.get("calls") or []:
        if not isinstance(item, dict):
            continue
        try:
            cost = float(item.get("cost_usd") or 0)
        except (TypeError, ValueError):
            cost = 0.0
        calls.append(
            ModelCall(
                role=str(item.get("role") or ""),
                model=str(item.get("model") or ""),
                ok=bool(item.get("ok")),
                latency_ms=int(item.get("latency_ms") or 0),
                prompt_tokens=int(item.get("prompt_tokens") or 0),
                completion_tokens=int(item.get("completion_tokens") or 0),
                cost_usd=cost,
                error=str(item.get("error") or ""),
            )
        )
    return calls


def _cached_appraisal(previous: dict, diff: ReviewDiff) -> Appraisal:
    findings = []
    for item in previous.get("findings") or []:
        if not isinstance(item, dict):
            continue
        findings.append(
            Finding(
                path=str(item.get("path") or ""),
                line=int(item.get("line") or 1),
                severity=str(item.get("severity") or "minor"),
                category=str(item.get("category") or "correctness"),
                title=str(item.get("title") or ""),
                detail=str(item.get("detail") or ""),
                evidence=str(item.get("evidence") or ""),
                source=str(item.get("source") or "model"),
                blocking=bool(item.get("blocking")),
                fingerprint=str(item.get("fingerprint") or ""),
                confirmed=bool(item.get("confirmed")),
            )
        )
    verdict = str(previous.get("verdict") or "")
    if verdict not in {"comment", "request_changes"}:
        verdict = "request_changes" if any(item.blocking for item in findings) else "comment"
    summary = str(previous.get("summary") or "This head was already reviewed.")
    return Appraisal(
        verdict=verdict,
        summary=summary,
        findings=findings,
        calls=_stored_calls(previous),
        round=int(previous.get("rounds") or 1),
        incremental=diff.incremental,
        truncated=_stored_truncated(previous, diff),
        base_ref=diff.base_ref,
        head_sha=diff.head_sha,
        branch=diff.branch,
        notes=["Same head as the last appraisal. Model review was skipped."],
        blocking_floor=str(previous.get("blocking_floor") or "major"),
    )
