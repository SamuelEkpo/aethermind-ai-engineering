"""AetherMind Agent — a coding agent over a customer's own ingested repo.

``POST /v1/agent/run`` (see ``apps/api/routes/agent.py``) runs a bounded,
multi-step loop against one repository the caller has ingested:

1. **PLAN** — one LLM call breaks the natural-language task into an
   ordered list of steps, given the repo's file listing.
2. **RETRIEVE + ACT** — for each step, the repo's existing BM25 index
   pulls the relevant code chunks; one LLM call proposes a concrete
   change to one file as a *unified diff*, plus a short explanation.
   The diff is parsed and machine-applied to an in-memory working copy:
   a patch that does not apply cleanly is rejected, never returned.
3. **REVIEW** — one final LLM call self-reviews the combined patches.
   If it returns corrected patches, they are validated the same way
   (applied to the *original* file contents) and replace the originals
   only if every one applies. At most one correction round, ever.

Safety model (also stated in docs/agent.md and the dashboard):

- by default the agent **never writes** to the customer's repository
  or GitHub and never commits — it returns patch proposals for a
  human to review and apply. The single exception is the explicit
  per-run opt-in (``push_to_github`` on the run request): the *route*
  may then hand the final validated patches to
  apps.api.core.github_push, which opens a pull request from a new
  branch — never a direct push to the default branch, never a merge.
  This module itself performs no writes; the optional build step
  executes the repo's own build/test commands only inside the sandbox
  boundary (apps.api.core.sandbox, docs/sandboxed-builds.md);
- it only ever sees the caller's own ingested index (repo isolation is
  enforced by the route, by construction of the customer store);
- file contents come from the index snapshot, which already excludes
  files containing detected secrets (RepoIndex guarantees this).

Cost discipline: the production provider is a free-tier model with a
small account-wide daily generation budget (~50/day on OpenRouter
free), so a run is hard-capped on steps and on total LLM calls, and
the review call is skipped when there is nothing to review. Quota
accounting is the route's job: the route hands this module an
``on_llm_call`` callback and charges each *successful* LLM call 1:1
against the caller's monthly generation quota, exactly like a
``/v1/generate`` call. Internal BM25 retrievals are not billed as
searches — they are part of the agent run, not ``/v1/search`` calls.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from packages.code_intelligence import RepoIndex

log = structlog.get_logger(__name__)

# prompt -> completion text. Raises AgentLLMError on provider failure.
LLMFn = Callable[[str], str]


class AgentLLMError(Exception):
    """The LLM callable failed (provider error, timeout, bad response)."""


class AgentProviderError(Exception):
    """The run cannot proceed because the provider failed at plan time."""


class _BudgetExhausted(Exception):
    """Internal: the run's LLM-call cap has been reached."""


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanStep:
    title: str
    query: str
    file: str | None = None


@dataclass(frozen=True)
class PatchProposal:
    file: str
    diff: str
    explanation: str


@dataclass
class AgentResult:
    plan: list[PlanStep]
    patches: list[PatchProposal]
    review_notes: str
    notes: list[str] = field(default_factory=list)
    llm_calls: int = 0
    searches: int = 0
    steps_completed: int = 0
    build_status: str = "not_run"  # passed | failed | not_detected | not_run | sandbox_unavailable
    build_stack: str | None = None
    build_log_tail: str = ""
    build_fix_attempted: bool = False
    build_sandbox: str | None = None  # provider that ran the build (local | service | e2b)
    build_isolation: str | None = None  # honest description of the sandbox boundary used


# --------------------------------------------------------------------------
# File contents from the index snapshot
# --------------------------------------------------------------------------


def file_contents_from_index(index: RepoIndex) -> dict[str, str]:
    """Reconstruct each indexed file's text from its chunks.

    Chunks are line-addressed and overlapping, so merging them by line
    number rebuilds the file exactly as indexed (modulo a normalised
    trailing newline — chunking itself is line-based). Working from the
    index, rather than the on-disk clone, means the agent works the
    same whether the repo was just ingested or restored from the
    persistent registry after a restart, and it can only ever see
    content the indexer accepted (secret-bearing files are excluded).
    """
    by_path: dict[str, dict[int, str]] = {}
    for chunk in index.chunks:
        lines = by_path.setdefault(chunk.path, {})
        for offset, line in enumerate(chunk.text.split("\n")):
            lines[chunk.start_line + offset] = line
    contents: dict[str, str] = {}
    for path, lines in by_path.items():
        if not lines:
            contents[path] = ""
            continue
        ordered = [lines[n] for n in range(min(lines), max(lines) + 1) if n in lines]
        contents[path] = "\n".join(ordered) + "\n"
    return contents


# --------------------------------------------------------------------------
# Unified diff parsing and application
# --------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class _Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[tuple[str, str], ...]  # (tag, text); tag in {" ", "-", "+"}


@dataclass(frozen=True)
class ParsedDiff:
    file: str
    hunks: tuple[_Hunk, ...]
    creates_file: bool = False


def _clean_path(raw: str) -> str:
    path = raw.strip().split("\t")[0].strip()
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def parse_unified_diff(text: str) -> ParsedDiff | None:
    """Parse a single-file unified diff; None when it is not well-formed."""
    lines = text.split("\n")
    old_path: str | None = None
    new_path: str | None = None
    hunks: list[_Hunk] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- "):
            old_path = _clean_path(line[4:])
        elif line.startswith("+++ "):
            new_path = _clean_path(line[4:])
        elif line.startswith("@@"):
            match = _HUNK_RE.match(line)
            if match is None:
                return None
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            body: list[tuple[str, str]] = []
            i += 1
            while i < len(lines) and lines[i][:1] in (" ", "-", "+", "\\"):
                tag = lines[i][0]
                if tag != "\\":  # "\ No newline at end of file" — annotation only
                    body.append((tag, lines[i][1:]))
                i += 1
            old_seen = sum(1 for tag, _ in body if tag in (" ", "-"))
            new_seen = sum(1 for tag, _ in body if tag in (" ", "+"))
            if old_seen != old_count or new_seen != new_count:
                return None
            hunks.append(_Hunk(old_start, old_count, new_start, new_count, tuple(body)))
            continue
        i += 1
    if new_path is None or not hunks:
        return None
    creates = old_path == "/dev/null"
    if new_path == "/dev/null":
        return None  # file deletion is out of scope for patch proposals
    return ParsedDiff(file=new_path, hunks=tuple(hunks), creates_file=creates)


def _find_hunk_position(lines: list[str], hunk: _Hunk) -> int | None:
    """0-based index where the hunk's old side matches, or None.

    The position implied by the header is tried first; if the model's
    line numbers drifted, the whole file is scanned for the (unique)
    position where the context+removed lines match contiguously.
    """
    old_side = [text for tag, text in hunk.lines if tag in (" ", "-")]
    if not old_side:
        # Pure insertion: only the header position is meaningful.
        pos = hunk.old_start  # insert after line old_start (1-based)
        return pos if 0 <= pos <= len(lines) else None

    def matches(pos: int) -> bool:
        return lines[pos : pos + len(old_side)] == old_side

    expected = hunk.old_start - 1
    if 0 <= expected <= len(lines) - len(old_side) and matches(expected):
        return expected
    found: int | None = None
    for pos in range(0, len(lines) - len(old_side) + 1):
        if matches(pos):
            if found is not None:
                return None  # ambiguous — refuse rather than guess
            found = pos
    return found


def apply_diff(content: str, diff: ParsedDiff) -> str | None:
    """Apply ``diff`` to ``content``; return the new text, or None if it
    does not apply cleanly (context mismatch, bad counts, overlap)."""
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # trailing newline is re-added on join
    for hunk in diff.hunks:
        # Positions are located against the *current* line list, so
        # earlier hunks shifting line numbers is handled naturally.
        pos = _find_hunk_position(lines, hunk)
        if pos is None:
            return None
        new_segment: list[str] = []
        cursor = pos
        for tag, text in hunk.lines:
            if tag == " ":
                if cursor >= len(lines) or lines[cursor] != text:
                    return None
                new_segment.append(text)
                cursor += 1
            elif tag == "-":
                if cursor >= len(lines) or lines[cursor] != text:
                    return None
                cursor += 1
            else:  # "+"
                new_segment.append(text)
        lines[pos:cursor] = new_segment
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def extract_diff(text: str) -> tuple[str | None, str]:
    """Split an LLM act response into (diff text, explanation).

    The diff is expected in a ```diff fenced block; if there is no
    fence, the first ``--- `` header starts the diff. The explanation
    is whatever prose precedes the diff.
    """
    fence = re.search(r"```(?:diff|patch)?[ \t]*\n(.*?)```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip(), text[: fence.start()].strip()
    marker = re.search(r"^--- ", text, re.MULTILINE)
    if marker:
        return text[marker.start() :].strip(), text[: marker.start()].strip()
    return None, text.strip()


# --------------------------------------------------------------------------
# LLM output parsing (plan / review)
# --------------------------------------------------------------------------


def _extract_json(text: str, opener: str, closer: str) -> str | None:
    start = text.find(opener)
    end = text.rfind(closer)
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start : end + 1]


def parse_plan(text: str, *, max_steps: int) -> list[PlanStep]:
    """Parse the planner's JSON array; [] when it is not usable."""
    raw = _extract_json(text, "[", "]")
    if raw is None:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    steps: list[PlanStep] = []
    for item in data:
        if isinstance(item, str) and item.strip():
            steps.append(PlanStep(title=item.strip(), query=item.strip()))
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("step") or item.get("description") or "")
            query = str(item.get("query") or item.get("search") or title)
            file = item.get("file") or item.get("path")
            if title.strip():
                steps.append(
                    PlanStep(
                        title=title.strip(),
                        query=query.strip() or title.strip(),
                        file=str(file).strip() if file else None,
                    )
                )
        if len(steps) >= max_steps:
            break
    return steps


def parse_review(text: str) -> tuple[list[str], list[tuple[str, str]], str]:
    """Parse the reviewer's output into (issues, corrected patches, notes).

    Corrected patches are (file, diff text) pairs, still to be
    validated by the caller. Anything unparseable degrades to plain
    notes — the review is advisory and must never crash the run.
    """
    raw = _extract_json(text, "{", "}")
    if raw is not None:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            issues = [str(i).strip() for i in data.get("issues", []) if str(i).strip()]
            corrected: list[tuple[str, str]] = []
            for item in data.get("corrected_patches", []) or []:
                if isinstance(item, dict) and item.get("diff"):
                    corrected.append((str(item.get("file", "")), str(item["diff"])))
            notes = str(data.get("summary") or data.get("notes") or "").strip()
            return issues, corrected, notes
    return [], [], text.strip()[:2000]


# --------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------

_MAX_LISTED_FILES = 200
_MAX_FILE_CHARS = 8_000
_MAX_CONTEXT_CHARS = 6_000


def _plan_prompt(task: str, file_list: list[str]) -> str:
    listed = "\n".join(f"- {path}" for path in file_list[:_MAX_LISTED_FILES])
    extra = (
        f"\n(and {len(file_list) - _MAX_LISTED_FILES} more files not listed)"
        if len(file_list) > _MAX_LISTED_FILES
        else ""
    )
    return (
        "You are the planning stage of a coding agent working on a customer's "
        "repository. Break this coding task into an ordered plan of small, "
        "concrete steps. Each step should change one file.\n\n"
        f"Task: {task}\n\n"
        f"Repository files:\n{listed}{extra}\n\n"
        "Reply with ONLY a JSON array. Each element is an object with:\n"
        '- "title": what the step does, in one sentence;\n'
        '- "query": keywords to search the code for this step;\n'
        '- "file": the repository file the step most likely changes.\n'
        "No prose outside the JSON array."
    )


def _act_prompt(
    task: str,
    step: PlanStep,
    target: str,
    content: str,
    context: list[tuple[str, str]],
) -> str:
    context_text = ""
    if context:
        blocks = []
        total = 0
        for path, text in context:
            block = f"--- {path} (retrieved context)\n{text}"
            if total + len(block) > _MAX_CONTEXT_CHARS:
                break
            blocks.append(block)
            total += len(block)
        if blocks:
            context_text = "\n\nRelevant code retrieved from the repository:\n\n" + "\n\n".join(
                blocks
            )
    shown = content[:_MAX_FILE_CHARS]
    truncated = "\n[ file truncated for length ]" if len(content) > _MAX_FILE_CHARS else ""
    return (
        "You are the implementation stage of a coding agent. Propose ONE "
        "concrete code change for the step below, as a unified diff against "
        f"the file {target}. Do not change any other file in this step.\n\n"
        f"Overall task: {task}\n"
        f"Step: {step.title}\n\n"
        f"Current content of {target}:\n```\n{shown}{truncated}\n```"
        f"{context_text}\n\n"
        "Reply with: a one- or two-sentence explanation of the change, then "
        "the unified diff in a ```diff fenced block. The diff must use "
        "--- a/<path> and +++ b/<path> headers, @@ hunks with exact line "
        "numbers and context lines copied verbatim from the file above. "
        "If no change to this file is actually needed, reply with the "
        "explanation only and no diff block."
    )


def _review_prompt(task: str, patches: list[PatchProposal]) -> str:
    combined = "\n\n".join(f"--- patch for {p.file} ---\n{p.diff}" for p in patches)
    return (
        "You are the self-review stage of a coding agent. Review the "
        "proposed patches below for obvious problems: syntax errors, "
        "broken references, logic mistakes, changes unrelated to the "
        "task, or hunks that contradict each other.\n\n"
        f"Task: {task}\n\nProposed patches:\n{combined}\n\n"
        "Reply with ONLY a JSON object with:\n"
        '- "summary": one or two sentences on the overall quality;\n'
        '- "issues": a list of concrete problems found (empty if none);\n'
        '- "corrected_patches": ONLY when you found a real problem you can '
        'fix: a list of {"file": path, "diff": full corrected unified diff '
        "for that file, against the ORIGINAL file content}. Omit or leave "
        "empty when the patches are fine as they are."
    )


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


def _apply_patch_set(
    contents: dict[str, str], patches: list[PatchProposal]
) -> dict[str, str] | None:
    """Final file set after applying ``patches`` in order; None if any fails."""
    final = dict(contents)
    for patch in patches:
        parsed = parse_unified_diff(patch.diff)
        if parsed is None:
            return None
        applied = apply_diff(final.get(parsed.file, ""), parsed)
        if applied is None:
            return None
        final[parsed.file] = applied
    return final


def changed_file_contents(index: RepoIndex, patches: list[PatchProposal]) -> dict[str, str] | None:
    """Final contents of exactly the files ``patches`` change.

    Applies the patch set to the index snapshot (same validation the
    build step uses) and diffs the result against the originals, so
    the caller — the opt-in GitHub push-back flow — commits precisely
    the files the validated patches touch, with their final
    (post-review, post-build-fix) contents. Returns None when the
    patch set does not apply cleanly as a whole, and an empty dict
    when the patches change nothing.
    """
    contents = file_contents_from_index(index)
    final = _apply_patch_set(contents, patches)
    if final is None:
        return None
    return {path: text for path, text in final.items() if contents.get(path) != text}


def _fix_prompt(
    task: str, final_files: dict[str, str], patches: list[PatchProposal], log_tail: str
) -> str:
    patched_files = {p.file for p in patches}
    shown = "\n\n".join(
        f"--- current (patched) content of {path} ---\n{final_files[path][:_MAX_FILE_CHARS]}"
        for path in sorted(patched_files)
        if path in final_files
    )
    return (
        "You are the build-fix stage of a coding agent. The proposed "
        "patches were applied to an isolated copy of the repository and "
        "the project build/tests FAILED. Propose ONE fix as a unified "
        "diff against the CURRENT (patched) content of a single file "
        "shown below.\n\n"
        f"Task: {task}\n\n{shown}\n\n"
        f"Build/test output (tail):\n{log_tail[-3000:]}\n\n"
        "Reply with: a one-sentence explanation, then the unified diff "
        "in a ```diff fenced block with --- a/<path> and +++ b/<path> "
        "headers and exact context lines from the content above. If the "
        "failure is unrelated to the patches (for example a missing "
        "external service), reply with the explanation only."
    )


def run_agent(
    *,
    index: RepoIndex,
    task: str,
    llm: LLMFn,
    max_steps: int = 5,
    max_llm_calls: int = 12,
    chunks_per_step: int = 5,
    on_llm_call: Callable[[], None] | None = None,
    build_fn: Callable[[dict[str, str]], Any] | None = None,
) -> AgentResult:
    """Run the plan → retrieve/act → review loop over ``index``.

    ``llm`` is a prompt->completion callable; the route builds it on the
    configured external provider and charges quota through
    ``on_llm_call`` (invoked once per *successful* LLM call).
    Raises :class:`AgentProviderError` only when the provider fails
    during planning — later failures degrade into notes, so a customer
    still gets whatever partial work succeeded.
    """
    result = AgentResult(plan=[], patches=[], review_notes="")
    calls = 0

    def call(prompt: str) -> str:
        nonlocal calls
        if calls >= max_llm_calls:
            raise _BudgetExhausted
        try:
            out = llm(prompt)
        except AgentLLMError:
            raise
        except Exception as exc:  # a misbehaving callable must not crash the run
            raise AgentLLMError(str(exc)) from exc
        calls += 1
        result.llm_calls = calls
        if on_llm_call is not None:
            on_llm_call()
        return out

    contents = file_contents_from_index(index)
    file_list = sorted(contents)

    # --- PLAN -------------------------------------------------------------
    try:
        plan_text = call(_plan_prompt(task, file_list))
    except _BudgetExhausted as exc:  # unreachable with sane caps; defensive
        raise AgentProviderError("LLM call budget exhausted before planning.") from exc
    except AgentLLMError as exc:
        raise AgentProviderError(f"model provider failed during planning: {exc}") from exc
    steps = parse_plan(plan_text, max_steps=max_steps)
    if not steps:
        steps = [PlanStep(title=task, query=task)]
        result.notes.append(
            "The model's plan could not be parsed, so the task was run as a single step."
        )
    result.plan = steps

    # --- RETRIEVE + ACT ----------------------------------------------------
    working = dict(contents)
    explanations: dict[str, str] = {}
    for position, step in enumerate(steps, start=1):
        hits = index.search(step.query or step.title, k=chunks_per_step)
        result.searches += 1
        target: str | None = None
        if step.file and step.file in working:
            target = step.file
        elif hits:
            target = hits[0].chunk.path
        if target is None:
            result.notes.append(f"Step {position} ({step.title}): no relevant code found; skipped.")
            continue
        context = [(hit.chunk.path, hit.chunk.text) for hit in hits if hit.chunk.path != target]
        try:
            act_text = call(_act_prompt(task, step, target, working[target], context))
        except _BudgetExhausted:
            result.notes.append("LLM call budget reached; remaining steps were not attempted.")
            break
        except AgentLLMError:
            result.notes.append(
                f"Step {position} ({step.title}): the model provider failed; step skipped."
            )
            break
        diff_text, explanation = extract_diff(act_text)
        if diff_text is None:
            result.notes.append(
                f"Step {position} ({step.title}): the model proposed no patch for {target}."
            )
            continue
        parsed = parse_unified_diff(diff_text)
        if parsed is None:
            result.notes.append(
                f"Step {position} ({step.title}): the proposed patch was not a valid "
                "unified diff and was discarded."
            )
            continue
        base = working.get(parsed.file)
        if base is None and not parsed.creates_file:
            result.notes.append(
                f"Step {position} ({step.title}): patch targets unknown file "
                f"{parsed.file}; discarded."
            )
            continue
        new_content = apply_diff(base or "", parsed)
        if new_content is None:
            result.notes.append(
                f"Step {position} ({step.title}): the patch for {parsed.file} did not "
                "apply cleanly and was discarded."
            )
            continue
        working[parsed.file] = new_content
        explanations[parsed.file] = explanation or step.title
        result.patches.append(
            PatchProposal(
                file=parsed.file,
                diff=diff_text.strip(),
                explanation=explanation or step.title,
            )
        )
        result.steps_completed += 1

    # --- BUILD (isolated copy; one bounded fix round on failure) -----------
    def _run_build_phase() -> None:
        if build_fn is None or not result.patches:
            return
        final_files = _apply_patch_set(contents, result.patches)
        if final_files is None:
            result.build_status = "not_run"
            result.notes.append("Build step skipped: the final patch set could not be applied.")
            return
        outcome = build_fn(final_files)
        result.build_status = str(outcome.status)
        result.build_stack = outcome.stack
        result.build_log_tail = str(outcome.log_tail)
        result.build_sandbox = getattr(outcome, "sandbox", None)
        result.build_isolation = getattr(outcome, "isolation", None)
        if outcome.status != "failed":
            return
        # One bounded fix round: the model sees the failure output and
        # may propose a single corrective patch against the patched
        # content. Whatever happens, the second build result is final.
        try:
            fix_text = call(_fix_prompt(task, final_files, result.patches, outcome.log_tail))
        except _BudgetExhausted:
            result.notes.append("Build failed; no LLM budget remained for a fix attempt.")
            return
        except AgentLLMError:
            result.notes.append("Build failed; the fix attempt could not reach the provider.")
            return
        result.build_fix_attempted = True
        diff_text, explanation = extract_diff(fix_text)
        parsed = parse_unified_diff(diff_text) if diff_text else None
        if parsed is None:
            result.notes.append("Build failed; the fix attempt proposed no valid patch.")
            return
        base = final_files.get(parsed.file)
        if base is None and not parsed.creates_file:
            result.notes.append("Build failed; the fix patch targeted an unknown file.")
            return
        fixed = apply_diff(base or "", parsed)
        if fixed is None:
            result.notes.append("Build failed; the fix patch did not apply cleanly.")
            return
        result.patches.append(
            PatchProposal(
                file=parsed.file,
                diff=(diff_text or "").strip(),
                explanation=explanation or "Build fix",
            )
        )
        final_files[parsed.file] = fixed
        outcome2 = build_fn(final_files)
        result.build_status = str(outcome2.status)
        result.build_stack = outcome2.stack
        result.build_log_tail = str(outcome2.log_tail)
        result.build_sandbox = getattr(outcome2, "sandbox", None)
        result.build_isolation = getattr(outcome2, "isolation", None)
        result.notes.append(
            "Build failed on the first attempt; a fix patch was applied and the "
            f"rebuild {'passed' if outcome2.status == 'passed' else 'also failed'}."
        )

    # --- REVIEW -------------------------------------------------------------
    if not result.patches:
        result.review_notes = "No patches were produced, so there was nothing to review."
        return result
    review_text: str | None = None
    try:
        review_text = call(_review_prompt(task, result.patches))
    except _BudgetExhausted:
        result.review_notes = "Self-review was skipped: the run reached its LLM call budget."
    except AgentLLMError:
        result.review_notes = "Self-review could not be completed (model provider error)."
    if review_text is None:
        _run_build_phase()
        return result

    issues, corrected, summary = parse_review(review_text)
    if corrected:
        candidate: list[PatchProposal] = []
        valid = True
        for file, diff_text in corrected:
            parsed = parse_unified_diff(diff_text)
            if parsed is None or parsed.file != (file or parsed.file):
                valid = False
                break
            base = contents.get(parsed.file)
            if base is None and not parsed.creates_file:
                valid = False
                break
            if apply_diff(base or "", parsed) is None:
                valid = False
                break
            candidate.append(
                PatchProposal(
                    file=parsed.file,
                    diff=diff_text.strip(),
                    explanation=explanations.get(parsed.file, "Corrected during self-review."),
                )
            )
        if valid and candidate:
            result.patches = candidate
            result.notes.append("Self-review replaced the original patches with corrected ones.")
        elif corrected:
            result.notes.append(
                "Self-review proposed corrections that did not validate; "
                "the original patches were kept."
            )
    notes_parts = [part for part in [summary] if part]
    if issues:
        notes_parts.append("Issues flagged: " + "; ".join(issues))
    result.review_notes = " ".join(notes_parts) or "Self-review found no issues to report."
    _run_build_phase()
    return result


__all__ = [
    "AgentLLMError",
    "AgentProviderError",
    "AgentResult",
    "PatchProposal",
    "PlanStep",
    "apply_diff",
    "changed_file_contents",
    "extract_diff",
    "file_contents_from_index",
    "parse_plan",
    "parse_review",
    "parse_unified_diff",
    "run_agent",
]
