import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import link_rot_artifact_state as state


REPO = "example/project"
WORKFLOW_ID = 77
REPOSITORY_ID = 12
SHA1 = "a" * 40
SHA2 = "b" * 40
SEED = b"{}"
FEATURE_SOURCE = "name: test\\n# " + state.FEATURE_MARKER
PRE_FEATURE_SOURCE = "name: old workflow\\n"


def run(run_id, sha, *, branch="main", event="schedule", status="completed", conclusion="success", started="2026-04-01T00:00:00Z", updated="2026-04-01T01:00:00Z", attempt=1):
    return {
        "id": run_id, "workflow_id": WORKFLOW_ID, "run_attempt": attempt,
        "head_branch": branch, "head_sha": sha, "event": event,
        "status": status, "conclusion": conclusion,
        "run_started_at": started, "updated_at": updated,
        "path": ".github/workflows/link-rot.yml",
        "repository": {"id": REPOSITORY_ID, "full_name": REPO},
    }


def current(run_id=2, sha=SHA2, started="2026-04-02T00:00:00Z", attempt=1):
    result = run(run_id, sha, status="in_progress", conclusion=None, started=started, updated=started, attempt=attempt)
    result["repository"] = {"id": REPOSITORY_ID, "full_name": REPO}
    return result


def valid_state_bytes(entries=None):
    if entries is None:
        entries = {"https|example.com||": {
            "first_seen": "2026-03-01", "consecutive_failures": 0,
            "first_failed": None, "last_status": 200, "last_class": "OK",
            "redirect_to": None,
        }}
    return json.dumps(entries, sort_keys=True).encode()


def artifact_zip(raw_state, source_run, attempt=1, *, workflow_id=WORKFLOW_ID, repository=REPO, branch="main"):
    provenance = {
        "format": state.FEATURE_MARKER,
        "schema_version": state.STATE_SCHEMA,
        "repository": repository,
        "workflow_id": workflow_id,
        "run_id": source_run["id"],
        "run_attempt": attempt,
        "branch": branch,
        "head_sha": source_run["head_sha"],
        "state_sha256": hashlib.sha256(raw_state).hexdigest(),
        "state_bytes": len(raw_state),
    }
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("state.json", raw_state)
        archive.writestr("provenance.json", json.dumps(provenance).encode())
    return bio.getvalue()


class FakeAPI:
    def __init__(self, runs, artifacts=None, archive=None, fail_at=None):
        self.runs = runs
        self.artifacts = artifacts or []
        self.archive_data = archive
        self.fail_at = fail_at
        self.archive_paths = []

    def json(self, path):
        if self.fail_at == "json":
            raise state.StateError("simulated API failure")
        if "/actions/workflows/" in path and "/runs?" in path:
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if "/actions/runs/" in path and "/artifacts?" in path:
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        raise AssertionError("unexpected API JSON path: " + path)

    def archive(self, path):
        self.archive_paths.append(path)
        if self.fail_at == "archive":
            raise state.StateError("simulated download failure")
        return self.archive_data


def eligible_artifact(source_run, *, expired=False, artifact_name=None, raw_state=None, artifact_id=500):
    raw = raw_state if raw_state is not None else valid_state_bytes()
    return {
        "id": artifact_id,
        "name": artifact_name or f"{state.ARTIFACT_PREFIX}-{source_run['id']}-{source_run['run_attempt']}",
        "expired": expired,
        "size_in_bytes": 100,
        "workflow_run": {
            "id": source_run["id"], "head_branch": source_run["head_branch"],
            "head_sha": source_run["head_sha"], "repository_id": REPOSITORY_ID,
        },
    }


class ArtifactStateTests(unittest.TestCase):
    def resolve(self, api, current_run, seed=SEED, source_reader=None):
        return state.resolve_state(api, REPO, WORKFLOW_ID, current_run, "main", seed,
                                   source_reader=source_reader or (lambda sha: FEATURE_SOURCE))

    def test_bootstrap_with_no_prior_success_uses_checked_in_seed(self):
        api = FakeAPI([current(22, SHA2)])
        picked, raw = self.resolve(api, current(22, SHA2))
        self.assertEqual(picked, {})
        self.assertEqual(raw, SEED)

    def test_bootstrap_only_after_prior_source_is_verified_pre_feature(self):
        old = run(1, SHA1)
        api = FakeAPI([old, current()])
        picked, raw = self.resolve(api, current(), source_reader=lambda sha: PRE_FEATURE_SOURCE)
        self.assertEqual(picked, {})
        self.assertEqual(raw, SEED)

    def test_two_run_progression_bootstraps_then_selects_artifact(self):
        first = current(10, SHA1, started="2026-04-01T00:00:00Z")
        first_api = FakeAPI([first])
        first_state, first_raw = self.resolve(first_api, first)
        self.assertEqual(first_state, {})

        with tempfile.TemporaryDirectory() as temp:
            state_file = Path(temp) / "state.json"
            state_file.write_bytes(valid_state_bytes())
            out = Path(temp) / "artifact"
            env = {
                "GITHUB_REPOSITORY": REPO, "GITHUB_REF_NAME": "main", "GITHUB_SHA": SHA1,
                "GITHUB_RUN_ID": "10", "GITHUB_RUN_ATTEMPT": "1", "STATE_WORKFLOW_ID": str(WORKFLOW_ID),
            }
            with patch.dict(os.environ, env, clear=False):
                state.command_package(type("Args", (), {"state": str(state_file), "output_dir": str(out)})())
            archive_bytes = io.BytesIO()
            with zipfile.ZipFile(archive_bytes, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(out / "state.json", "state.json")
                zf.write(out / "provenance.json", "provenance.json")

        previous = run(10, SHA1, started="2026-04-01T00:00:00Z", updated="2026-04-01T01:00:00Z")
        second = current(11, SHA2, started="2026-04-02T00:00:00Z")
        api = FakeAPI([previous, second], [eligible_artifact(previous)], archive_bytes.getvalue())
        picked, raw = self.resolve(api, second)
        self.assertEqual(picked, json.loads(valid_state_bytes()))
        self.assertEqual(raw, valid_state_bytes())
        self.assertEqual(len(api.archive_paths), 1)

    def test_wrong_event_is_ignored_and_latest_valid_attempt_is_used(self):
        wrong = run(3, "c" * 40, event="pull_request", updated="2026-04-01T23:00:00Z")
        good = run(2, SHA1, updated="2026-04-01T22:00:00Z", attempt=2)
        later = current(4, SHA2)
        package = artifact_zip(valid_state_bytes(), good, attempt=2)
        api = FakeAPI([wrong, good, later], [eligible_artifact(good)], package)
        picked, _ = self.resolve(api, later)
        self.assertEqual(picked, json.loads(valid_state_bytes()))
        self.assertEqual(api.archive_paths, ["/repos/example/project/actions/artifacts/500/zip"])

    def test_expired_and_absent_feature_artifacts_fail_closed(self):
        previous, active = run(1, SHA1), current()
        cases = [
            ("expired", [eligible_artifact(previous, expired=True)], artifact_zip(valid_state_bytes(), previous)),
            ("absent", [], None),
        ]
        for label, artifacts, raw_zip in cases:
            with self.subTest(label=label):
                api = FakeAPI([previous, active], artifacts, raw_zip)
                with self.assertRaises(state.StateError):
                    self.resolve(api, active)

    def test_corrupt_archive_and_malformed_state_fail_closed(self):
        previous, active = run(1, SHA1), current()
        malformed_zip = artifact_zip(b"not json", previous)
        cases = [(b"not-a-zip", "corrupt ZIP"), (malformed_zip, "malformed state JSON")]
        for archive_data, label in cases:
            with self.subTest(label=label):
                api = FakeAPI([previous, active], [eligible_artifact(previous)], archive_data)
                with self.assertRaises(state.StateError):
                    self.resolve(api, active)

    def test_api_failure_fails_closed(self):
        with self.assertRaises(state.StateError):
            self.resolve(FakeAPI([], fail_at="json"), current())

    def test_missing_artifact_for_new_feature_is_not_a_bootstrap(self):
        previous, active = run(1, SHA1), current()
        with self.assertRaises(state.StateError):
            self.resolve(FakeAPI([previous, active]), active)

    def test_newer_pre_feature_workflow_cannot_revert_to_older_state(self):
        newest_old = run(2, SHA2, updated="2026-04-01T23:00:00Z")
        older_feature = run(1, SHA1, updated="2026-04-01T22:00:00Z")
        active = current(3, "c" * 40)
        api = FakeAPI([newest_old, older_feature, active])
        def source(sha):
            return PRE_FEATURE_SOURCE if sha == SHA2 else FEATURE_SOURCE
        with self.assertRaises(state.StateError):
            self.resolve(api, active, source_reader=source)

    def test_current_rerun_fails_closed(self):
        rerun = current(22, SHA2, attempt=2)
        with self.assertRaises(state.StateError):
            self.resolve(FakeAPI([rerun]), rerun)

    def test_newer_failed_feature_rerun_cannot_roll_back_state(self):
        older = run(4, SHA1, updated="2026-04-01T22:00:00Z")
        failed_rerun = run(5, SHA2, status="completed", conclusion="failure", attempt=2,
                           updated="2026-04-01T23:00:00Z")
        active = current(6, "c" * 40)
        api = FakeAPI([failed_rerun, older, active], [eligible_artifact(older)],
                      artifact_zip(valid_state_bytes(), older))
        with self.assertRaises(state.StateError):
            self.resolve(api, active)

    def test_state_schema_is_strict_and_bounded(self):
        with self.assertRaises(state.StateError):
            state.validate_state_bytes(b'{"x":{"consecutive_failures":0}}')
        with self.assertRaises(state.StateError):
            state.validate_state_bytes(b'{"x":NaN}')

    def test_default_branch_gate(self):
        self.assertTrue(state.is_default_branch("refs/heads/main", "main"))
        self.assertFalse(state.is_default_branch("refs/heads/feature", "main"))
        self.assertFalse(state.is_default_branch("refs/tags/main", "main"))


if __name__ == "__main__":
    unittest.main()
