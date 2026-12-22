#!/usr/bin/env python3
"""Fail-closed artifact-backed state for the read-only link-rot workflow.

Only the workflow's default-branch run may read/publish state. The GitHub API
client uses the built-in urllib module; downloaded artifacts are treated as
hostile ZIP/JSON input and are strictly bounded and validated.
"""
import argparse
import datetime as _dt
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

FEATURE_MARKER = "link-rot-artifact-state-v1"
ARTIFACT_PREFIX = "link-rot-state-v1"
STATE_SCHEMA = 1
MAX_API_BYTES = 5 * 1024 * 1024
MAX_ZIP_BYTES = 25 * 1024 * 1024
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_PAGES = 100
CLASSES = {"OK", "HARD_DEAD", "SUSPECT", "BLOCKED"}
EVENTS = {"schedule", "workflow_dispatch"}
SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


class StateError(Exception):
    """A condition that must stop the workflow rather than reset state."""


def _json_loads(data, label):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise StateError(f"{label}: duplicate JSON key")
            out[key] = value
        return out
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                          parse_constant=lambda value: (_ for _ in ()).throw(StateError(f"{label}: invalid JSON constant")))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise StateError(f"{label}: malformed JSON") from exc


def validate_state_bytes(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_STATE_BYTES:
        raise StateError("state exceeds size limit")
    state = _json_loads(raw, "state")
    if not isinstance(state, dict) or len(state) > MAX_ENTRIES:
        raise StateError("state must be a bounded JSON object")
    expected = {"first_seen", "consecutive_failures", "first_failed", "last_status", "last_class", "redirect_to"}
    for key, item in state.items():
        if not isinstance(key, str) or len(key) > 8192 or "\n" in key or "\r" in key:
            raise StateError("state contains an invalid key")
        parts = key.split("|", 3)
        if len(parts) != 4 or parts[0] not in ("http", "https") or not parts[1] or len(parts[1]) > 1024:
            raise StateError("state contains an invalid URL key")
        if not isinstance(item, dict) or set(item) != expected:
            raise StateError("state entry has an unexpected schema")
        try:
            first_seen = _dt.date.fromisoformat(item["first_seen"])
            first_failed = _dt.date.fromisoformat(item["first_failed"]) if item["first_failed"] is not None else None
        except (TypeError, ValueError) as exc:
            raise StateError("state contains an invalid date") from exc
        failures = item["consecutive_failures"]
        if type(failures) is not int or not 0 <= failures <= 1_000_000:
            raise StateError("state contains an invalid failure count")
        if (failures == 0) != (first_failed is None):
            raise StateError("state failure count and first_failed disagree")
        if first_failed and first_failed < first_seen:
            raise StateError("state dates are inconsistent")
        status = item["last_status"]
        if status is not None and (type(status) is not int or not 100 <= status <= 599):
            raise StateError("state contains an invalid HTTP status")
        if item["last_class"] is not None and item["last_class"] not in CLASSES:
            raise StateError("state contains an invalid result class")
        redirect = item["redirect_to"]
        if redirect is not None and (not isinstance(redirect, str) or len(redirect) > 8192 or not redirect.startswith(("http://", "https://"))):
            raise StateError("state contains an invalid redirect URL")
    return state


def validate_state_file(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise StateError(f"cannot read state: {exc}") from exc
    return validate_state_bytes(raw), raw


def is_default_branch(ref, default_branch):
    return bool(default_branch) and ref == "refs/heads/" + default_branch


def _timestamp(value, label):
    if not isinstance(value, str):
        raise StateError(f"{label}: missing timestamp")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StateError(f"{label}: invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise StateError(f"{label}: timestamp lacks timezone")
    return parsed.astimezone(_dt.timezone.utc)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect())


class GitHubAPI:
    def __init__(self, base_url, token):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise StateError("GITHUB_API_URL must be an HTTPS URL")
        if not token:
            raise StateError("GITHUB_TOKEN is unavailable")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.api_host = (parsed.hostname or "").lower()

    def _read(self, url, limit, api_request):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "pbl-link-rot-state/1", "X-GitHub-Api-Version": "2022-11-28"}
        if api_request:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(url, headers=headers)
        try:
            # API requests never follow redirects: in particular, never forward
            # the bearer token to an artifact storage URL.
            with _NO_REDIRECT.open(req, timeout=30) as response:
                final = urllib.parse.urlsplit(response.geturl())
                if final.scheme != "https" or (final.hostname or "").lower() != self.api_host:
                    raise StateError("GitHub API response changed origin")
                data = response.read(limit + 1)
        except StateError:
            raise
        except Exception as exc:
            raise StateError(f"GitHub API failure: {type(exc).__name__}") from exc
        if len(data) > limit:
            raise StateError("GitHub response exceeds size limit")
        return data

    def json(self, path):
        url = self.base_url + path
        return _json_loads(self._read(url, MAX_API_BYTES, True), "GitHub API response")

    def archive(self, path):
        url = self.base_url + path
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "pbl-link-rot-state/1",
            "X-GitHub-Api-Version": "2022-11-28", "Authorization": "Bearer " + self.token,
        })
        try:
            try:
                response = _NO_REDIRECT.open(req, timeout=30)
            except urllib.error.HTTPError as redirect:
                if redirect.code not in (301, 302, 303, 307, 308):
                    raise
                location = redirect.headers.get("Location")
                if not location:
                    raise StateError("artifact API redirect has no location")
                target = urllib.parse.urljoin(url, location)
                parsed = urllib.parse.urlsplit(target)
                host = (parsed.hostname or "").lower()
                allowed = (host == self.api_host or host.endswith(".blob.core.windows.net") or
                           host.endswith(".actions.githubusercontent.com") or
                           host.endswith(".githubusercontent.com") or host.endswith(".github.com"))
                if parsed.scheme != "https" or not allowed or parsed.username or parsed.password:
                    raise StateError("artifact API redirected to an unexpected host")
                # The signed URL is fetched without the GitHub bearer token.
                response = urllib.request.urlopen(urllib.request.Request(target, headers={
                    "User-Agent": "pbl-link-rot-state/1", "Accept": "application/octet-stream",
                }), timeout=30)
            with response:
                final = urllib.parse.urlsplit(response.geturl())
                host = (final.hostname or "").lower()
                allowed = (host == self.api_host or host.endswith(".blob.core.windows.net") or
                           host.endswith(".actions.githubusercontent.com") or
                           host.endswith(".githubusercontent.com") or host.endswith(".github.com"))
                if final.scheme != "https" or not allowed:
                    raise StateError("artifact download ended at an unexpected host")
                data = response.read(MAX_ZIP_BYTES + 1)
        except StateError:
            raise
        except Exception as exc:
            raise StateError(f"artifact download failure: {type(exc).__name__}") from exc
        if len(data) > MAX_ZIP_BYTES:
            raise StateError("artifact archive exceeds size limit")
        return data


def _paginated(api, endpoint, collection):
    all_rows, reported_total, page = [], None, 1
    while page <= MAX_PAGES:
        separator = "&" if "?" in endpoint else "?"
        data = api.json(f"{endpoint}{separator}per_page=100&page={page}")
        if not isinstance(data, dict) or not isinstance(data.get(collection), list) or type(data.get("total_count")) is not int:
            raise StateError("GitHub pagination response has an invalid schema")
        if reported_total is None:
            reported_total = data["total_count"]
            if reported_total < 0 or reported_total > MAX_PAGES * 100:
                raise StateError("GitHub pagination exceeds supported history limit")
        elif data["total_count"] != reported_total:
            raise StateError("GitHub pagination changed during lookup")
        rows = data[collection]
        if len(rows) > 100 or len(all_rows) + len(rows) > reported_total:
            raise StateError("GitHub pagination returned inconsistent results")
        all_rows.extend(rows)
        if len(rows) < 100:
            break
        page += 1
    else:
        raise StateError("GitHub pagination limit reached")
    if len(all_rows) != reported_total:
        raise StateError("GitHub pagination is incomplete")
    return all_rows


def git_workflow_source(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise StateError("previous run has an invalid source commit")
    try:
        result = subprocess.run(["git", "show", f"{sha}:.github/workflows/link-rot.yml"],
                                check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    except Exception as exc:
        raise StateError("cannot inspect previous workflow source commit") from exc
    if result.returncode != 0 or len(result.stdout) > 1_000_000:
        raise StateError("previous workflow source commit is unavailable")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError as exc:
        raise StateError("previous workflow source is not UTF-8") from exc


def _artifact_name(run_id, attempt):
    return f"{ARTIFACT_PREFIX}-{run_id}-{attempt}"


def _artifact_for_run(api, repo, run, workflow_id, repository_id):
    run_id, attempt = run.get("id"), run.get("run_attempt")
    if type(run_id) is not int or type(attempt) is not int or attempt < 1:
        raise StateError("previous run metadata is invalid")
    rows = _paginated(api, f"/repos/{repo}/actions/runs/{run_id}/artifacts", "artifacts")
    name = _artifact_name(run_id, attempt)
    matches = [a for a in rows if isinstance(a, dict) and a.get("name") == name]
    if len(matches) != 1:
        raise StateError("latest feature-enabled run is missing its unique state artifact")
    artifact = matches[0]
    if type(artifact.get("id")) is not int or artifact.get("expired") is not False:
        raise StateError("latest state artifact is missing or expired")
    size = artifact.get("size_in_bytes")
    if type(size) is not int or not 0 < size <= MAX_ZIP_BYTES:
        raise StateError("state artifact size is invalid")
    owner = artifact.get("workflow_run")
    if not isinstance(owner, dict):
        raise StateError("state artifact has no run provenance")
    expected_owner = {"id": run_id, "head_branch": run.get("head_branch"), "head_sha": run.get("head_sha")}
    if any(owner.get(k) != v for k, v in expected_owner.items()):
        raise StateError("state artifact is attached to a different workflow run")
    if owner.get("repository_id") != repository_id:
        raise StateError("state artifact repository provenance mismatch")
    raw_zip = api.archive(f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip")
    if not raw_zip or len(raw_zip) > MAX_ZIP_BYTES:
        raise StateError("state artifact archive is empty or oversized")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            infos = archive.infolist()
            if len(infos) != 2 or {entry.filename for entry in infos} != {"state.json", "provenance.json"}:
                raise StateError("state artifact has unexpected archive members")
            files = {}
            for entry in infos:
                mode = entry.external_attr >> 16
                if entry.is_dir() or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG)):
                    raise StateError("state artifact contains a non-regular file")
                if entry.flag_bits & 1 or entry.file_size > MAX_STATE_BYTES or entry.compress_size > MAX_ZIP_BYTES:
                    raise StateError("state artifact member exceeds safety limits")
                if entry.file_size > max(1, entry.compress_size) * 100:
                    raise StateError("state artifact compression ratio is excessive")
                with archive.open(entry, "r") as fh:
                    content = fh.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise StateError("state artifact member size mismatch")
                files[entry.filename] = content
    except StateError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
        raise StateError("state artifact is corrupt") from exc
    state = validate_state_bytes(files["state.json"])
    provenance = _json_loads(files["provenance.json"], "state provenance")
    expected = {
        "format": FEATURE_MARKER,
        "schema_version": STATE_SCHEMA,
        "repository": repo,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "run_attempt": attempt,
        "branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"),
        "state_sha256": hashlib.sha256(files["state.json"]).hexdigest(),
        "state_bytes": len(files["state.json"]),
    }
    if provenance != expected:
        raise StateError("state artifact provenance does not match its workflow run")
    return state, files["state.json"]


def resolve_state(api, repo, workflow_id, current, default_branch, seed_bytes, source_reader=git_workflow_source):
    if not is_default_branch("refs/heads/" + current.get("head_branch", ""), default_branch):
        raise StateError("state access is restricted to the default branch")
    if current.get("workflow_id") != workflow_id:
        raise StateError("current workflow ID does not match the selected workflow")
    if current.get("event") not in EVENTS or current.get("status") not in ("in_progress", "queued"):
        raise StateError("current workflow run is not an allowed active run")
    path = current.get("path")
    workflow_path, separator, workflow_ref = path.partition("@") if isinstance(path, str) else ("", "", "")
    allowed_refs = {default_branch, "refs/heads/" + default_branch}
    # GitHub's REST API commonly returns just the workflow path. Some run
    # representations include an @ref suffix, which must match the branch.
    if (workflow_path != ".github/workflows/link-rot.yml" or
            (separator and workflow_ref not in allowed_refs)):
        raise StateError("current run is not the link-rot workflow on the default branch")
    seed_state = validate_state_bytes(seed_bytes)
    run_id, run_started = current.get("id"), _timestamp(current.get("run_started_at"), "current run")
    if type(run_id) is not int or type(current.get("run_attempt")) is not int or current["run_attempt"] < 1:
        raise StateError("current run metadata is invalid")
    # The run-list endpoint exposes only the latest attempt. Avoid silently
    # rolling back a rerun to an older run's artifact until attempt history is
    # explicitly resolved.
    if current["run_attempt"] > 1:
        raise StateError("current run is a rerun; refusing ambiguous attempt history")
    # Do not use the API's branch search parameter: GitHub caps searched run
    # results at 1,000. Fetch workflow history, then filter branch locally.
    endpoint = "/repos/" + repo + "/actions/workflows/" + str(workflow_id) + "/runs"
    runs = _paginated(api, endpoint, "workflow_runs")
    if len({item.get("id") for item in runs if isinstance(item, dict)}) != len(runs):
        raise StateError("GitHub returned duplicate workflow runs")
    eligible, failed_feature_reruns = [], []
    for run in runs:
        if not isinstance(run, dict):
            raise StateError("workflow run list contains invalid row")
        if run.get("id") == run_id:
            continue
        if (run.get("workflow_id") != workflow_id or run.get("head_branch") != default_branch or
                run.get("event") not in EVENTS):
            continue
        if run.get("status") == "completed" and run.get("conclusion") != "success" and type(run.get("run_attempt")) is int and run["run_attempt"] > 1:
            sha = run.get("head_sha")
            if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
                raise StateError("rerun history has an invalid head SHA")
            failed_at = _timestamp(run.get("updated_at") or run.get("completed_at"), "failed rerun")
            if failed_at < run_started and FEATURE_MARKER in source_reader(sha):
                failed_feature_reruns.append(failed_at)
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        if not isinstance(run.get("head_sha"), str) or not SHA_RE.fullmatch(run["head_sha"]):
            raise StateError("eligible prior run has an invalid head SHA")
        completed = _timestamp(run.get("updated_at") or run.get("completed_at"), "previous run")
        if completed < run_started:
            eligible.append((completed, run))
    eligible.sort(key=lambda pair: pair[0], reverse=True)
    saw_pre_feature = False
    for completed, run in eligible:
        source = source_reader(run["head_sha"])
        if FEATURE_MARKER not in source:
            saw_pre_feature = True
            continue
        if saw_pre_feature:
            raise StateError("a newer successful run predates the state feature; refusing state rollback")
        if any(failed_at > completed for failed_at in failed_feature_reruns):
            raise StateError("a newer feature-enabled rerun failed; refusing to restore older state")
        repository_id = current.get("repository", {}).get("id")
        if type(repository_id) is not int:
            raise StateError("current repository identity is unavailable")
        return _artifact_for_run(api, repo, run, workflow_id, repository_id)
    if failed_feature_reruns:
        raise StateError("feature-enabled rerun history is ambiguous; refusing seed bootstrap")
    # An empty history or history containing only verified pre-feature workflow
    # sources is the sole bootstrap case. A missing/unavailable source is fatal.
    return seed_state, seed_bytes


def _write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def command_prepare(args):
    env = os.environ
    repo = env.get("GITHUB_REPOSITORY", "")
    ref = env.get("GITHUB_REF", "")
    event_path = env.get("GITHUB_EVENT_PATH", "")
    if not re.fullmatch(r"[^/]+/[^/]+", repo) or not event_path:
        raise StateError("GitHub run context is incomplete")
    try:
        event_data = _json_loads(Path(event_path).read_bytes(), "GitHub event")
    except OSError as exc:
        raise StateError("cannot read GitHub event context") from exc
    default_branch = event_data.get("repository", {}).get("default_branch") if isinstance(event_data, dict) else None
    if not isinstance(default_branch, str) or not is_default_branch(ref, default_branch):
        raise StateError("non-default branch: no state read or publication allowed")
    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
    api = GitHubAPI(env.get("GITHUB_API_URL", "https://api.github.com"), token)
    run_id = int(env.get("GITHUB_RUN_ID", "0"))
    current = api.json(f"/repos/{repo}/actions/runs/{run_id}")
    workflow_id = current.get("workflow_id") if isinstance(current, dict) else None
    if type(workflow_id) is not int:
        raise StateError("current workflow run has no workflow ID")
    if (current.get("repository", {}).get("full_name", repo).lower() != repo.lower() or
            current.get("head_branch") != default_branch or current.get("event") != env.get("GITHUB_EVENT_NAME") or
            current.get("run_attempt") != int(env.get("GITHUB_RUN_ATTEMPT", "1"))):
        raise StateError("current workflow run identity does not match GitHub context")
    seed_bytes = Path(args.seed).read_bytes()
    _, raw = resolve_state(api, repo, workflow_id, current, default_branch, seed_bytes)
    validate_state_bytes(raw)
    Path(args.output).write_bytes(raw)
    output_file = env.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as fh:
            fh.write(f"workflow_id={workflow_id}\n")
    print(f"Prepared validated link-rot state ({len(raw)} bytes).")


def command_package(args):
    env = os.environ
    state, raw = validate_state_file(args.state)
    repo = env.get("GITHUB_REPOSITORY", "")
    branch = env.get("GITHUB_REF_NAME", "")
    sha = env.get("GITHUB_SHA", "")
    try:
        run_id, attempt = (int(env[k]) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
        workflow_id = int(env.get("STATE_WORKFLOW_ID", env.get("GITHUB_WORKFLOW_ID", "0")))
    except (KeyError, ValueError) as exc:
        raise StateError("workflow publication context is incomplete") from exc
    if not repo or not branch or not SHA_RE.fullmatch(sha) or min(run_id, attempt, workflow_id) < 1:
        raise StateError("workflow publication context is invalid")
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "state.json").write_bytes(raw)
    provenance = {
        "format": FEATURE_MARKER,
        "schema_version": STATE_SCHEMA,
        "repository": repo,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "run_attempt": attempt,
        "branch": branch,
        "head_sha": sha,
        "state_sha256": hashlib.sha256(raw).hexdigest(),
        "state_bytes": len(raw),
    }
    _write_json(out / "provenance.json", provenance)
    print(f"Packaged validated state ({len(state)} entries) for artifact { _artifact_name(run_id, attempt) }.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--seed", required=True)
    prepare.add_argument("--output", required=True)
    package = sub.add_parser("package")
    package.add_argument("--state", required=True)
    package.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        (command_prepare if args.command == "prepare" else command_package)(args)
        return 0
    except (StateError, OSError) as exc:
        print(f"state persistence failed closed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
