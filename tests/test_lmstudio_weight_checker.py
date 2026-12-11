from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from lmstudio_weight_checker import (
    Artifact,
    CheckerError,
    RemoteFileMissing,
    _quant_family,
    build_variant_lookup,
    candidate_references,
    compare_artifact,
    find_weight_alternatives,
    is_projector_filename,
    parse_remote_reference,
    prune_hash_cache,
    resolve_artifacts,
    rollup_model_status,
)


def remote_entry(
    *,
    oid: str,
    size: int,
    title: str = "Upload folder using huggingface_hub",
    date: str = "2026-06-04T21:22:27.000Z",
) -> dict:
    return {
        "type": "file",
        "path": "ignored.gguf",
        "lfs": {"oid": oid, "size": size},
        "lastCommit": {"id": "commit-id", "title": title, "date": date},
    }


class ParseRemoteReferenceTests(unittest.TestCase):
    def test_parses_direct_path(self) -> None:
        parsed = parse_remote_reference(
            "unsloth/Qwen3.5-35B-A3B-GGUF/Qwen3.5-35B-A3B-UD-Q4_K_XL.gguf"
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.repo, "unsloth/Qwen3.5-35B-A3B-GGUF")
        self.assertEqual(parsed.remote_file, "Qwen3.5-35B-A3B-UD-Q4_K_XL.gguf")

    def test_parses_variant_indexed_identifier(self) -> None:
        parsed = parse_remote_reference(
            "liquid/lfm2-24b-a2b@lmstudio-community/LFM2-24B-A2B-GGUF/LFM2-24B-A2B-Q4_K_M.gguf"
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.repo, "lmstudio-community/LFM2-24B-A2B-GGUF")
        self.assertEqual(parsed.remote_file, "LFM2-24B-A2B-Q4_K_M.gguf")


class CandidateReferenceTests(unittest.TestCase):
    def test_deduplicates_candidate_paths(self) -> None:
        entry = {
            "modelKey": "unsloth/qwen3.5-35b-a3b",
            "path": "unsloth/Qwen3.5-35B-A3B-GGUF/Qwen3.5-35B-A3B-UD-Q4_K_XL.gguf",
            "indexedModelIdentifier": "unsloth/Qwen3.5-35B-A3B-GGUF/Qwen3.5-35B-A3B-UD-Q4_K_XL.gguf",
        }

        candidates = candidate_references(entry, {})

        self.assertEqual(len(candidates), 1)


class ProjectorDetectionTests(unittest.TestCase):
    def test_is_projector_filename_flags_common_names(self) -> None:
        for name in (
            "mmproj-F32.gguf",
            "mmproj-Qwen3.6-35B-A3B-BF16.gguf",
            "model.projector.gguf",
        ):
            self.assertTrue(is_projector_filename(name), name)

    def test_is_projector_filename_ignores_main_weights(self) -> None:
        for name in (
            "Qwen3.5-9B-UD-Q4_K_XL.gguf",
            "gemma-4-12b-it-UD-Q3_K_XL.gguf",
            "nomic-embed-text-v1.5.Q4_K_M.gguf",
        ):
            self.assertFalse(is_projector_filename(name), name)


class ResolveArtifactsTests(unittest.TestCase):
    def _entry(self, *, path: str, vision: bool = False) -> dict:
        return {
            "modelKey": "unsloth/qwen3.5-9b",
            "displayName": "Qwen3.5 9B",
            "publisher": "unsloth",
            "path": path,
            "indexedModelIdentifier": path,
            "vision": vision,
            "quantization": {"name": "Q4_K_XL"},
        }

    def _touch(self, path: Path, content: bytes = b"x") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def test_single_file_yields_one_weight_artifact(self) -> None:
        entry = self._entry(
            path="unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q4_K_XL.gguf"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "unsloth" / "Qwen3.5-9B-GGUF"
            self._touch(repo / "Qwen3.5-9B-UD-Q4_K_XL.gguf")

            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].kind, "weight")
        self.assertEqual(artifacts[0].remote_file, "Qwen3.5-9B-UD-Q4_K_XL.gguf")

    def test_sharded_quant_yields_one_artifact_per_local_shard(self) -> None:
        entry = self._entry(
            path="unsloth/Big-GGUF/Big-Q4_K-00001-of-00002.gguf"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "unsloth" / "Big-GGUF"
            self._touch(repo / "Big-Q4_K-00001-of-00002.gguf")
            self._touch(repo / "Big-Q4_K-00002-of-00002.gguf")
            # An unrelated shard total must NOT be pulled in.
            self._touch(repo / "Big-Q4_K-00001-of-00003.gguf")

            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        labels = sorted(a.label for a in artifacts)
        self.assertEqual(
            labels, ["weights (shard 1/2)", "weights (shard 2/2)"]
        )
        for a in artifacts:
            self.assertEqual(a.kind, "weight")

    def test_vision_model_includes_present_projector(self) -> None:
        entry = self._entry(
            path="unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q4_K_XL.gguf",
            vision=True,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "unsloth" / "Qwen3.5-9B-GGUF"
            self._touch(repo / "Qwen3.5-9B-UD-Q4_K_XL.gguf")
            self._touch(repo / "mmproj-F32.gguf")

            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        kinds = sorted(a.kind for a in artifacts)
        self.assertEqual(kinds, ["projector", "weight"])
        proj = next(a for a in artifacts if a.kind == "projector")
        self.assertEqual(proj.remote_file, "mmproj-F32.gguf")

    def test_vision_model_without_projector_is_not_an_error(self) -> None:
        # Generic handling: a missing projector (deleted, renamed, never
        # downloaded) is simply not an installed artifact. No alert, no error,
        # and crucially no knowledge of *why* it is missing.
        entry = self._entry(
            path="unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q4_K_XL.gguf",
            vision=True,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "unsloth" / "Qwen3.5-9B-GGUF"
            self._touch(repo / "Qwen3.5-9B-UD-Q4_K_XL.gguf")
            # No mmproj present (and no .BAK either -- the app does not look).

            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].kind, "weight")

    def test_missing_main_weight_raises_instead_of_guessing(self) -> None:
        entry = self._entry(
            path="unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q4_K_XL.gguf"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = Path(tmpdir) / "unsloth" / "Qwen3.5-9B-GGUF"
            # Only a projector is present; the referenced weight is absent.
            self._touch(repo / "mmproj-F32.gguf")

            with self.assertRaises(CheckerError):
                resolve_artifacts(entry, Path(tmpdir), {})

    def test_resolves_via_selected_variant_when_base_path_has_no_file(self) -> None:
        entry = {
            "modelKey": "liquid/lfm2-24b-a2b",
            "displayName": "Lfm2 24B A2B",
            "publisher": "liquid",
            "path": "liquid/lfm2-24b-a2b",
            "indexedModelIdentifier": "liquid/lfm2-24b-a2b",
            "selectedVariant": "liquid/lfm2-24b-a2b@q4_k_m",
            "quantization": {"name": "Q4_K_M"},
        }
        variant_groups = [
            {
                "model": {"modelKey": "liquid/lfm2-24b-a2b"},
                "variants": [
                    {
                        "modelKey": "liquid/lfm2-24b-a2b@q4_k_m",
                        "path": "liquid/lfm2-24b-a2b",
                        "indexedModelIdentifier": (
                            "liquid/lfm2-24b-a2b@"
                            "lmstudio-community/LFM2-24B-A2B-GGUF/LFM2-24B-A2B-Q4_K_M.gguf"
                        ),
                    }
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            model_file = (
                Path(tmpdir)
                / "lmstudio-community"
                / "LFM2-24B-A2B-GGUF"
                / "LFM2-24B-A2B-Q4_K_M.gguf"
            )
            self._touch(model_file)

            artifacts = resolve_artifacts(
                entry, Path(tmpdir), build_variant_lookup(variant_groups)
            )

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(
            artifacts[0].remote_repo, "lmstudio-community/LFM2-24B-A2B-GGUF"
        )


class CompareArtifactTests(unittest.TestCase):
    REPO = "tester/test-model"

    def _artifact(self, path: Path, *, remote_file: str = "test.gguf",
                  kind: str = "weight", label: str = "weights") -> Artifact:
        return Artifact(
            kind=kind, label=label, local_path=path,
            remote_repo=self.REPO, remote_file=remote_file,
        )

    def _tree(self, tmpdir: str, remote_file: str, entry: dict | None) -> dict:
        # Pre-populate the tree cache so compare_artifact never hits the network.
        # entry=None means "remote no longer has this file".
        return {(self.REPO, ""): {} if entry is None else {remote_file: entry}}

    def _folder_tree(self, folder: str, remote_file: str, entry: dict) -> dict:
        # LM Studio stores files from a repository folder under a flat name,
        # so the repository root lists the folder and not the file itself.
        return {
            (self.REPO, ""): {folder: {"type": "directory", "path": folder}},
            (self.REPO, folder): {f"{folder}/{remote_file}": entry},
        }

    def test_matching_blob_is_up_to_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"weights-bytes")
            digest = hashlib.sha256(b"weights-bytes").hexdigest()
            tree = self._tree(tmpdir, "test.gguf", remote_entry(oid=digest, size=len(b"weights-bytes")))

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree, hash_cache={}
            )

        self.assertEqual(result.status, "up-to-date")
        self.assertEqual(result.remote_oid, digest)
        self.assertEqual(result.local_oid, digest)
        self.assertIsNone(result.matched_remote_file)

    def test_mismatched_blob_flags_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"weights-bytes")
            tree = self._tree(
                tmpdir, "test.gguf",
                remote_entry(oid="0" * 64, size=len(b"weights-bytes")),
            )

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree, hash_cache={}
            )

        self.assertEqual(result.status, "update-available")
        # Size matched, so the file had to be hashed to know it differs.
        self.assertIsNotNone(result.local_oid)

    def test_size_difference_flags_update_without_hashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"short")
            tree = self._tree(
                tmpdir, "test.gguf",
                remote_entry(oid="0" * 64, size=999),
            )
            hash_cache: dict = {}

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree,
                hash_cache=hash_cache,
            )

        self.assertEqual(result.status, "update-available")
        # Size already settled it; the file must NOT have been hashed.
        self.assertIsNone(result.local_oid)
        self.assertEqual(hash_cache, {})

    def test_file_in_repo_folder_reports_matched_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"weights-bytes")
            entry = remote_entry(oid="0" * 64, size=len(b"weights-bytes"))
            tree = self._folder_tree("UD-Q4_K_XL", "test.gguf", entry)

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree, hash_cache={}
            )

        self.assertEqual(result.status, "update-available")
        # The identity stays the local name. The updater must download the
        # entry that was compared, which lives in the repository folder.
        self.assertEqual(result.remote_file, "test.gguf")
        self.assertEqual(result.matched_remote_file, "UD-Q4_K_XL/test.gguf")

    def test_missing_local_file_in_repo_folder_reports_matched_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "test-00002-of-00002.gguf"
            entry = remote_entry(oid="1" * 64, size=4096)
            tree = self._folder_tree("UD-Q4_K_XL", "test-00002-of-00002.gguf", entry)

            result = compare_artifact(
                self._artifact(
                    missing, remote_file="test-00002-of-00002.gguf",
                    label="weights (shard 2/2)",
                ),
                timeout_seconds=5, tree_cache=tree, hash_cache={},
            )

        self.assertEqual(result.status, "missing-local")
        self.assertEqual(result.remote_file, "test-00002-of-00002.gguf")
        self.assertEqual(result.matched_remote_file, "UD-Q4_K_XL/test-00002-of-00002.gguf")

    def test_remote_file_removed_with_local_copy_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"local-only")
            tree = self._tree(tmpdir, "test.gguf", None)

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree, hash_cache={}
            )

        self.assertEqual(result.status, "removed-remote")
        self.assertIsNone(result.matched_remote_file)

    def test_removed_weight_suggests_same_family_quants(self) -> None:
        # When the exact quant is deleted upstream but the repo still publishes
        # sibling quants of the same base model, surface those so the user knows
        # what to switch to instead of being offered a doomed download.
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "Test-Model-Q4_K_M.gguf"
            f.write_bytes(b"local-only")
            tree = {
                (self.REPO, ""): {
                    "Test-Model-BF16.gguf": remote_entry(oid="b" * 64, size=10),
                    "Test-Model-Q4_0.gguf": remote_entry(oid="c" * 64, size=10),
                    "Test-Model-Q8_0.gguf": remote_entry(oid="d" * 64, size=10),
                    "mmproj-F32.gguf": remote_entry(oid="e" * 64, size=10),
                    "OtherModel-Q4_0.gguf": remote_entry(oid="f" * 64, size=10),
                }
            }

            result = compare_artifact(
                self._artifact(f, remote_file="Test-Model-Q4_K_M.gguf"),
                timeout_seconds=5, tree_cache=tree, hash_cache={},
            )

        self.assertEqual(result.status, "removed-remote")
        self.assertEqual(
            result.suggestions,
            ["Test-Model-BF16.gguf", "Test-Model-Q4_0.gguf", "Test-Model-Q8_0.gguf"],
        )

    def test_local_shard_missing_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "does-not-exist.gguf"
            digest = hashlib.sha256(b"x").hexdigest()
            tree = self._tree(
                tmpdir, "test.gguf", remote_entry(oid=digest, size=1),
            )

            result = compare_artifact(
                self._artifact(missing), timeout_seconds=5, tree_cache=tree,
                hash_cache={},
            )

        self.assertEqual(result.status, "missing-local")

    def test_carries_last_commit_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"x")
            digest = hashlib.sha256(b"x").hexdigest()
            tree = self._tree(
                tmpdir, "test.gguf",
                remote_entry(oid=digest, size=1, title="Re-quantize Q4_K_XL"),
            )

            result = compare_artifact(
                self._artifact(f), timeout_seconds=5, tree_cache=tree, hash_cache={}
            )

        self.assertEqual(result.last_commit_title, "Re-quantize Q4_K_XL")


class RollupModelStatusTests(unittest.TestCase):
    def _art(self, status: str, *, kind: str = "weight", label: str = "weights") -> object:
        from lmstudio_weight_checker import ArtifactResult
        return ArtifactResult(
            kind=kind, label=label, status=status, local_path=None,
            remote_file="x.gguf", local_size=None, remote_size=None,
            local_oid=None, remote_oid=None, last_commit_title=None,
            last_commit_date_utc=None, message="",
        )

    def test_all_up_to_date(self) -> None:
        status, _ = rollup_model_status([self._art("up-to-date"), self._art("up-to-date")])
        self.assertEqual(status, "up-to-date")

    def test_any_update_available(self) -> None:
        status, message = rollup_model_status(
            [self._art("up-to-date"), self._art("update-available", label="weights (shard 2/2)")]
        )
        self.assertEqual(status, "update-available")
        self.assertIn("shard 2/2", message)

    def test_missing_local_weight_is_unresolved(self) -> None:
        status, _ = rollup_model_status([self._art("missing-local", label="weights (shard 2/2)")])
        self.assertEqual(status, "unresolved")

    def test_removed_remote_is_its_own_model_status(self) -> None:
        status, message = rollup_model_status([self._art("removed-remote", label="weights")])
        # A removed-remote file is tracked distinctly from a genuine weight
        # update: the UI shows "Removed upstream" and does not offer to
        # download (there is nothing to fetch), so it must not collapse into
        # "update-available".
        self.assertEqual(status, "removed-remote")
        self.assertIn("Hugging Face", message)

    def test_removed_remote_outranks_update_available(self) -> None:
        # If one artifact is removed upstream and another has new weights, the
        # removed-remote verdict wins so we never offer a partial, doomed update.
        status, _ = rollup_model_status(
            [self._art("removed-remote", label="weights"), self._art("update-available", label="projector")]
        )
        self.assertEqual(status, "removed-remote")

    def test_projector_missing_local_alone_does_not_break_model(self) -> None:
        # A projector is optional; even if one were reported missing-local it
        # must not elevate the whole model to unresolved.
        status, _ = rollup_model_status(
            [self._art("missing-local", kind="projector", label="projector")]
        )
        self.assertNotEqual(status, "unresolved")


class RunCheckIntegrationTests(unittest.TestCase):
    """End-to-end test of run_check (the entry point the watcher calls), with
    the network layer mocked so no real Hugging Face calls are made."""

    def test_run_check_assembles_artifacts_into_a_model_result(self) -> None:
        from unittest.mock import patch
        from lmstudio_weight_checker import run_check

        repo = "unsloth/Smol-GGUF"
        remote_file = "Smol-Q4_K_XL.gguf"
        content = b"weights"
        oid = hashlib.sha256(content).hexdigest()

        entry = {
            "modelKey": "unsloth/smol",
            "displayName": "Smol",
            "publisher": "unsloth",
            "path": f"{repo}/{remote_file}",
            "indexedModelIdentifier": f"{repo}/{remote_file}",
            "vision": True,
        }

        def fake_fetch_tree(repo_arg, parent, timeout):
            # Only the repo root is populated; everything else is empty.
            if parent == "":
                return {
                    remote_file: remote_entry(oid=oid, size=len(content)),
                    "mmproj-F32.gguf": remote_entry(
                        oid=hashlib.sha256(b"proj").hexdigest(), size=4
                    ),
                }
            return {}

        with tempfile.TemporaryDirectory() as tmpdir:
            models_root = Path(tmpdir)
            repo_dir = models_root / "unsloth" / "Smol-GGUF"
            repo_dir.mkdir(parents=True)
            (repo_dir / remote_file).write_bytes(content)
            (repo_dir / "mmproj-F32.gguf").write_bytes(b"proj")

            with patch("lmstudio_weight_checker.fetch_tree", side_effect=fake_fetch_tree):
                results = run_check(
                    models_root=models_root,
                    inventory=[entry],
                    variant_lookup={},
                    timeout_seconds=5,
                    hash_cache={},
                )

        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result.status, "up-to-date")
        self.assertEqual(result.remote_repo, repo)
        # Both the weight and the projector were checked as separate artifacts.
        kinds = sorted(a.kind for a in result.artifacts)
        self.assertEqual(kinds, ["projector", "weight"])
        self.assertEqual(len(result.artifacts), 2)


class RemoteFailureClassificationTests(unittest.TestCase):
    """Regression tests for the P1 bug: transient HF failures must not be
    reported as removed-remote (a false update alert)."""

    REPO = "tester/test-model"

    def _artifact(self, path: Path) -> Artifact:
        return Artifact(
            kind="weight", label="weights", local_path=path,
            remote_repo=self.REPO, remote_file="test.gguf",
        )

    def test_default_branch_other_than_main_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            urls = []

            def fake_fetch_json(url, timeout):
                urls.append(url)
                if url.endswith("/tester/test-model"):
                    return {"defaultBranch": "master"}
                if "/tree/master?" in url:
                    item = remote_entry(oid=hashlib.sha256(b"local").hexdigest(), size=5)
                    item["path"] = "test.gguf"
                    return [item]
                raise AssertionError(f"Unexpected URL: {url}")

            with patch("lmstudio_weight_checker.fetch_json", side_effect=fake_fetch_json):
                result = compare_artifact(
                    self._artifact(local), timeout_seconds=5, tree_cache={}, hash_cache={}
                )
            self.assertEqual(result.status, "up-to-date")
            self.assertTrue(any("/tree/master?" in url for url in urls))

    def test_default_branch_metadata_is_cached_per_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = {}
            metadata_calls = 0

            def fake_fetch_json(url, timeout):
                nonlocal metadata_calls
                if url.endswith("/tester/test-model"):
                    metadata_calls += 1
                    return {"defaultBranch": "master"}
                items = []
                for index in range(3):
                    item = remote_entry(oid=hashlib.sha256(bytes([index])).hexdigest(), size=1)
                    item["path"] = f"part{index}.gguf"
                    items.append(item)
                return items

            with patch("lmstudio_weight_checker.fetch_json", side_effect=fake_fetch_json):
                for index in range(3):
                    local = Path(tmpdir) / f"part{index}.gguf"
                    local.write_bytes(bytes([index]))
                    result = compare_artifact(
                        Artifact("weight", f"part{index}", local, self.REPO, local.name),
                        timeout_seconds=5, tree_cache=cache, hash_cache={},
                    )
                    self.assertEqual(result.status, "up-to-date")
            self.assertEqual(metadata_calls, 1)

    def test_metadata_failure_is_unresolved_not_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            cache = {}
            with patch("lmstudio_weight_checker.fetch_json", side_effect=CheckerError("metadata timeout")):
                first = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache=cache, hash_cache={})
                second = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache=cache, hash_cache={})
            for result in (first, second):
                self.assertEqual(result.status, "unresolved")
                self.assertIn("default revision", result.message)
                self.assertNotIn("removed", result.message)

    def test_metadata_without_valid_revision_is_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            with patch("lmstudio_weight_checker.fetch_json", return_value={"sha": "bad"}) as fetch:
                result = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache={}, hash_cache={})
            self.assertEqual(result.status, "unresolved")
            self.assertIn("default revision", result.message)
            self.assertEqual(fetch.call_count, 1)

    def test_tree_404_after_valid_metadata_is_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            with patch(
                "lmstudio_weight_checker.fetch_json",
                side_effect=[{"defaultBranch": "master"}, RemoteFileMissing("revision missing")],
            ):
                result = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache={}, hash_cache={})
            self.assertEqual(result.status, "unresolved")

    def test_repo_missing_still_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            with patch("lmstudio_weight_checker.fetch_json", side_effect=RemoteFileMissing("repo gone")):
                result = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache={}, hash_cache={})
            self.assertEqual(result.status, "removed-remote")

    def test_listed_tree_without_file_still_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            with patch("lmstudio_weight_checker.fetch_json", side_effect=[{"defaultBranch": "master"}, []]):
                result = compare_artifact(self._artifact(local), timeout_seconds=5, tree_cache={}, hash_cache={})
            self.assertEqual(result.status, "removed-remote")

    def test_metadata_request_uses_token_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "test.gguf"
            local.write_bytes(b"local")
            calls = []

            def fake_urlopen(request, timeout):
                calls.append((request.full_url, request.get_header("Authorization"), timeout))
                if request.full_url.endswith("/tester/test-model"):
                    return io.BytesIO(json.dumps({"sha": "a" * 40}).encode("utf-8"))
                item = remote_entry(oid=hashlib.sha256(b"local").hexdigest(), size=5)
                item["path"] = "test.gguf"
                return io.BytesIO(json.dumps([item]).encode("utf-8"))

            with (
                patch.dict(os.environ, {"HF_TOKEN": "test-token"}),
                patch("lmstudio_weight_checker.urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                result = compare_artifact(self._artifact(local), timeout_seconds=7, tree_cache={}, hash_cache={})
            self.assertEqual(result.status, "up-to-date")
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0][0].endswith("/tester/test-model"))
            self.assertEqual(calls[0][1], "Bearer test-token")
            self.assertEqual(calls[0][2], 7)

    def test_confirmed_missing_tree_is_removed_remote(self) -> None:
        # Tree fetched successfully but file absent -> genuine removal.
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"local")
            with patch(
                "lmstudio_weight_checker.fetch_tree", return_value={}
            ):
                result = compare_artifact(
                    self._artifact(f), timeout_seconds=5,
                    tree_cache={}, hash_cache={},
                )
        self.assertEqual(result.status, "removed-remote")

    def test_repo_404_is_removed_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"local")
            with patch(
                "lmstudio_weight_checker.fetch_tree",
                side_effect=RemoteFileMissing("repo gone"),
            ):
                result = compare_artifact(
                    self._artifact(f), timeout_seconds=5,
                    tree_cache={}, hash_cache={},
                )
        self.assertEqual(result.status, "removed-remote")

    def test_transient_network_error_is_unresolved_not_removed(self) -> None:
        # Timeout / auth / 5xx must never look like a removal.
        with tempfile.TemporaryDirectory() as tmpdir:
            f = Path(tmpdir) / "test.gguf"
            f.write_bytes(b"local")
            with patch(
                "lmstudio_weight_checker.fetch_tree",
                side_effect=CheckerError("Network error: timed out"),
            ):
                result = compare_artifact(
                    self._artifact(f), timeout_seconds=5,
                    tree_cache={}, hash_cache={},
                )
        self.assertEqual(result.status, "unresolved")
        self.assertIn("could not reach Hugging Face", result.message)


class RemovalProofTests(unittest.TestCase):
    REPO = "tester/test-model"
    FILE = "quants/Model-Q4_K_M.gguf"

    def _check(self, trees, remote_file=None):
        remote_file = remote_file or self.FILE
        calls = []

        def fake_fetch_tree(repo, parent, timeout):
            self.assertEqual(repo, self.REPO)
            calls.append(parent)
            value = trees[parent]
            if isinstance(value, Exception):
                raise value
            return value

        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "Model-Q4_K_M.gguf"
            local.write_bytes(b"local")
            artifact = Artifact("weight", "weights", local, self.REPO, remote_file)
            with patch("lmstudio_weight_checker.fetch_tree", side_effect=fake_fetch_tree):
                result = compare_artifact(
                    artifact, timeout_seconds=5, tree_cache={}, hash_cache={},
                )
        return result, calls

    @staticmethod
    def _directory(path):
        return {"type": "directory", "path": path}

    @staticmethod
    def _file(path):
        entry = remote_entry(oid=hashlib.sha256(b"local").hexdigest(), size=5)
        entry["path"] = path
        return entry

    def test_parent_directory_404_is_unresolved_not_removed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": RemoteFileMissing("directory 404"),
        })
        self.assertEqual(result.status, "unresolved")
        self.assertIn("could not confirm remote status", result.message)
        self.assertNotIn("removed from Hugging Face", result.message)

    def test_root_404_is_removed(self):
        result, _ = self._check({"": RemoteFileMissing("repo 404")})
        self.assertEqual(result.status, "removed-remote")

    def test_file_absent_from_listed_parent_is_removed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/other.gguf": self._file("quants/other.gguf")},
        })
        self.assertEqual(result.status, "removed-remote")

    def test_parent_absent_from_listed_root_is_removed(self):
        result, calls = self._check({"": {}})
        self.assertEqual(result.status, "removed-remote")
        self.assertEqual(calls, [""])

    def test_nested_parent_is_checked_from_root(self):
        result, calls = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/large": self._directory("quants/large")},
            "quants/large": {},
        }, remote_file="quants/large/Model-Q4_K_M.gguf")
        self.assertEqual(result.status, "removed-remote")
        self.assertEqual(calls, ["", "quants", "quants/large"])

    def test_flat_scan_finds_moved_file(self):
        moved = "other/Model-Q4_K_M.gguf"
        result, _ = self._check({
            "": {"other": self._directory("other")},
            "other": {moved: self._file(moved)},
        })
        self.assertEqual(result.status, "up-to-date")

    def test_flat_scan_finds_file_two_levels_deep(self):
        # LM Studio stores quants/sub/model.gguf flat; huggingface 404s the flat
        # name. The entry must resolve, not be reported as removed.
        nested = "quants/sub/Model-Q4_K_M.gguf"
        result, calls = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/sub": self._directory("quants/sub")},
            "quants/sub": {nested: self._file(nested)},
        })
        self.assertEqual(result.status, "up-to-date")
        self.assertEqual(result.matched_remote_file, nested)
        self.assertIn("quants/sub", calls)

    def test_flat_scan_finds_file_three_levels_deep(self):
        nested = "quants/sub/deeper/Model-Q4_K_M.gguf"
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/sub": self._directory("quants/sub")},
            "quants/sub": {"quants/sub/deeper": self._directory("quants/sub/deeper")},
            "quants/sub/deeper": {nested: self._file(nested)},
        })
        self.assertEqual(result.status, "up-to-date")
        self.assertEqual(result.matched_remote_file, nested)

    def test_failed_nested_flat_scan_is_unresolved_not_removed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/sub": self._directory("quants/sub")},
            "quants/sub": CheckerError("timeout"),
        })
        self.assertEqual(result.status, "unresolved")
        self.assertIn("could not confirm remote status", result.message)
        self.assertNotIn("removed from Hugging Face", result.message)

    def test_ambiguous_flat_scan_match_is_unresolved(self):
        first = "a/Model-Q4_K_M.gguf"
        second = "b/Model-Q4_K_M.gguf"
        result, _ = self._check({
            "": {"a": self._directory("a"), "b": self._directory("b")},
            "a": {first: self._file(first)},
            "b": {second: self._file(second)},
        })
        self.assertEqual(result.status, "unresolved")
        self.assertIsNone(result.matched_remote_file)

    def test_flat_scan_bound_is_unresolved(self):
        # More nested directories than the walk may visit: the name could hide
        # in the unvisited ones, so absence is not proven.
        from lmstudio_weight_checker import _FLAT_SEARCH_MAX_DIRECTORIES

        count = _FLAT_SEARCH_MAX_DIRECTORIES + 5
        trees = {
            "": {"quants": self._directory("quants")},
            "quants": {
                f"quants/dir{index}": self._directory(f"quants/dir{index}")
                for index in range(count)
            },
        }
        for index in range(count):
            trees[f"quants/dir{index}"] = {}
        result, _ = self._check(trees)
        self.assertEqual(result.status, "unresolved")

    def test_flat_scan_lists_every_first_level_folder_despite_bound(self):
        # The first-level scan predates the bound and must not lose a match in
        # a repository with many top-level folders.
        from lmstudio_weight_checker import _FLAT_SEARCH_MAX_DIRECTORIES

        count = _FLAT_SEARCH_MAX_DIRECTORIES + 5
        last = f"dir{count - 1}/Model-Q4_K_M.gguf"
        trees = {"": {f"dir{index}": self._directory(f"dir{index}") for index in range(count)}}
        for index in range(count):
            trees[f"dir{index}"] = {}
        trees[f"dir{count - 1}"] = {last: self._file(last)}
        result, _ = self._check(trees)
        self.assertEqual(result.status, "up-to-date")
        self.assertEqual(result.matched_remote_file, last)

    def test_flat_scan_truly_absent_is_still_removed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {"quants/sub": self._directory("quants/sub")},
            "quants/sub": {"quants/sub/other.gguf": self._file("quants/sub/other.gguf")},
        })
        self.assertEqual(result.status, "removed-remote")

    def test_flat_scan_empty_folder_is_removed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {},
        })
        self.assertEqual(result.status, "removed-remote")

    def test_no_suggestions_when_absence_unconfirmed(self):
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": RemoteFileMissing("directory 404"),
        })
        self.assertEqual(result.status, "unresolved")
        self.assertFalse(result.suggestions)

    def test_suggestions_when_absence_confirmed(self):
        alternative = "quants/Model-Q8_0.gguf"
        result, _ = self._check({
            "": {"quants": self._directory("quants")},
            "quants": {alternative: self._file(alternative)},
        })
        self.assertEqual(result.status, "removed-remote")
        self.assertIn("Model-Q8_0.gguf", result.suggestions)

    def test_failed_flat_scan_does_not_prove_absence(self):
        result, _ = self._check({
            "": {"other": self._directory("other")},
            "other": CheckerError("timeout"),
        })
        self.assertEqual(result.status, "unresolved")

    def test_cached_parent_404_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            local = Path(tmpdir) / "Model-Q4_K_M.gguf"
            local.write_bytes(b"local")
            cache = {}

            def fake_fetch_tree(repo, parent, timeout):
                if parent == "":
                    return {"quants": self._directory("quants")}
                raise RemoteFileMissing("directory 404")

            with patch("lmstudio_weight_checker.fetch_tree", side_effect=fake_fetch_tree):
                for _ in range(2):
                    result = compare_artifact(
                        Artifact("weight", "weights", local, self.REPO, self.FILE),
                        timeout_seconds=5, tree_cache=cache, hash_cache={},
                    )
                    self.assertEqual(result.status, "unresolved")


class ShardAndNestedPathTests(unittest.TestCase):
    """P2: missing shards must be detected; nested remote paths preserved."""

    def _entry(self, path: str, *, vision: bool = False) -> dict:
        return {
            "modelKey": "org/big",
            "displayName": "Big",
            "publisher": "org",
            "path": path,
            "indexedModelIdentifier": path,
            "vision": vision,
            "quantization": {"name": "Q4_K"},
        }

    def _touch(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")

    def test_missing_local_shard_is_still_emitted_as_an_artifact(self) -> None:
        entry = self._entry(path="org/big-gguf/Big-Q4_K-00001-of-00003.gguf")
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "org" / "big-gguf"
            self._touch(repo_dir / "Big-Q4_K-00001-of-00003.gguf")
            # Shards 2 and 3 are absent on disk.
            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

            labels = sorted(a.label for a in artifacts)
            self.assertEqual(
                labels,
                ["weights (shard 1/3)", "weights (shard 2/3)", "weights (shard 3/3)"],
            )
            present = [a for a in artifacts if a.local_path.is_file()]
            missing = [a for a in artifacts if not a.local_path.is_file()]
            self.assertEqual(len(present), 1)
            self.assertEqual(len(missing), 2)

    def test_nested_remote_path_is_preserved_on_shards(self) -> None:
        # A model living under a repo subdir must keep that prefix in remote_file.
        entry = self._entry(path="org/big-gguf/sub/Big-Q4_K-00001-of-00002.gguf")
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = Path(tmpdir) / "org" / "big-gguf" / "sub"
            self._touch(repo_dir / "Big-Q4_K-00001-of-00002.gguf")
            self._touch(repo_dir / "Big-Q4_K-00002-of-00002.gguf")
            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        remotes = sorted(a.remote_file for a in artifacts)
        self.assertEqual(
            remotes,
            ["sub/Big-Q4_K-00001-of-00002.gguf", "sub/Big-Q4_K-00002-of-00002.gguf"],
        )

    def test_nested_remote_path_preserved_for_single_file(self) -> None:
        entry = self._entry(path="org/big-gguf/sub/Big-Q4_K_M.gguf")
        with tempfile.TemporaryDirectory() as tmpdir:
            self._touch(Path(tmpdir) / "org" / "big-gguf" / "sub" / "Big-Q4_K_M.gguf")
            artifacts = resolve_artifacts(entry, Path(tmpdir), {})

        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0].remote_file, "sub/Big-Q4_K_M.gguf")


class HashCachePersistenceTests(unittest.TestCase):
    """P2: run_check must persist newly computed hashes to the caller's cache,
    and prune stale entries in place."""

    def test_run_check_writes_new_hashes_into_caller_cache(self) -> None:
        from unittest.mock import patch
        from lmstudio_weight_checker import run_check

        content = b"weights"
        oid = hashlib.sha256(content).hexdigest()
        repo = "org/repo-gguf"
        fname = "model.gguf"
        entry = {
            "modelKey": "org/model",
            "displayName": "Model",
            "publisher": "org",
            "path": f"{repo}/{fname}",
            "indexedModelIdentifier": f"{repo}/{fname}",
        }

        def fake_fetch_tree(_repo, _parent, _timeout):
            return {fname: remote_entry(oid=oid, size=len(content))}

        caller_cache: dict = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            models_root = Path(tmpdir)
            (models_root / "org" / "repo-gguf").mkdir(parents=True)
            (models_root / "org" / "repo-gguf" / fname).write_bytes(content)
            with patch("lmstudio_weight_checker.fetch_tree", side_effect=fake_fetch_tree):
                run_check(
                    models_root=models_root,
                    inventory=[entry],
                    variant_lookup={},
                    timeout_seconds=5,
                    hash_cache=caller_cache,
                )

        # The caller's dict (which perform_check later saves) must now hold the
        # freshly computed hash. Before the fix this was empty.
        self.assertEqual(len(caller_cache), 1)
        entry_cache = next(iter(caller_cache.values()))
        self.assertEqual(entry_cache["sha256"], oid)

    def test_prune_hash_cache_mutates_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            kept = root / "org" / "repo" / "present.gguf"
            kept.parent.mkdir(parents=True)
            kept.write_bytes(b"x")

            cache = {
                "org/repo/present.gguf": {"sha256": "abc"},
                "org/repo/gone.gguf": {"sha256": "def"},
            }
            result = prune_hash_cache(cache, root)
            # Returns None (in place) and the stale entry is gone from cache.
            self.assertIsNone(result)
            self.assertIn("org/repo/present.gguf", cache)
            self.assertNotIn("org/repo/gone.gguf", cache)

    def test_prune_removes_dead_absolute_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "models"
            root.mkdir()
            gone = Path(tmpdir) / "gone.gguf"
            gone.write_bytes(b"x")
            gone.unlink()
            cache = {str(gone): {"sha256": "abc"}}
            prune_hash_cache(cache, root)
            self.assertEqual(cache, {})

    def test_prune_keeps_live_absolute_key_outside_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "models"
            root.mkdir()
            outside = Path(tmpdir) / "outside.gguf"
            outside.write_bytes(b"x")
            cache = {str(outside): {"sha256": "abc"}}
            prune_hash_cache(cache, root)
            self.assertEqual(list(cache), [str(outside)])

    def test_prune_keeps_live_relative_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            present = root / "org" / "repo" / "present.gguf"
            present.parent.mkdir(parents=True)
            present.write_bytes(b"x")
            cache = {"org/repo/present.gguf": {"sha256": "abc"}}
            prune_hash_cache(cache, root)
            self.assertEqual(list(cache), ["org/repo/present.gguf"])

    def test_prune_removes_dead_relative_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = {"org/repo/gone.gguf": {"sha256": "abc"}}
            prune_hash_cache(cache, Path(tmpdir))
            self.assertEqual(cache, {})

    def test_prune_tolerates_malformed_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = {
                "": {"sha256": "abc"},
                "a\x00b": {"sha256": "def"},
                "C:": {"sha256": "ghi"},
            }
            prune_hash_cache(cache, Path(tmpdir))
            self.assertEqual(cache, {})

    def test_prune_bounds_entry_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            live = root / "live.gguf"
            live.write_bytes(b"x")
            cache = {f"dead-{index}.gguf": {"sha256": "abc"} for index in range(1000)}
            cache["live.gguf"] = {"sha256": "def"}
            prune_hash_cache(cache, root)
            self.assertEqual(list(cache), ["live.gguf"])


class LocalOidCacheTests(unittest.TestCase):
    def test_get_local_oid_serves_cached_value_when_size_and_mtime_match(self) -> None:
        from lmstudio_weight_checker import get_local_oid

        with tempfile.TemporaryDirectory() as tmpdir:
            model_file = Path(tmpdir) / "test.gguf"
            model_file.write_bytes(b"abc")
            cache: dict = {}

            oid_first = get_local_oid(model_file, cache)
            # Tamper with the cached sha256; since size+mtime are unchanged the
            # cached (wrong) value must be returned rather than recomputing.
            key = next(iter(cache))
            cache[key]["sha256"] = "deadbeef"
            oid_second = get_local_oid(model_file, cache)

        self.assertEqual(oid_first, hashlib.sha256(b"abc").hexdigest())
        self.assertEqual(oid_second, "deadbeef")


class QuantFamilyTests(unittest.TestCase):
    def test_family_strips_trailing_quant_token(self) -> None:
        # The trailing quantization token is stripped; a leading "UD" imatrix
        # marker is a separate dash-token and stays part of the family key, so
        # UD-Q4_K_XL and UD-Q8_K_XL still share a family.
        self.assertEqual(_quant_family("Qwen3.5-9B-UD-Q4_K_XL.gguf"), ("Qwen3.5-9B-UD", "Q4_K_XL"))
        self.assertEqual(_quant_family("Model-Q4_0.gguf"), ("Model", "Q4_0"))
        self.assertEqual(_quant_family("Model-Q8_0.gguf"), ("Model", "Q8_0"))
        self.assertEqual(_quant_family("Model-BF16.gguf"), ("Model", "BF16"))

    def test_sharded_name_keeps_family(self) -> None:
        self.assertEqual(
            _quant_family("Big-Q4_K-00001-of-00002.gguf"),
            ("Big", "Q4_K"),
        )

    def test_trie_quant_tokens_are_recognized(self) -> None:
        self.assertEqual(_quant_family("Model-TQ1_0.gguf"), ("Model", "TQ1_0"))
        self.assertEqual(_quant_family("Model-IQ2_XXS.gguf"), ("Model", "IQ2_XXS"))

    def test_non_quant_name_has_no_family(self) -> None:
        self.assertEqual(_quant_family("README.md"), (None, None))

    def test_find_weight_alternatives_excludes_projectors_and_other_models(self) -> None:
        tree_cache = {
            ("org/repo", ""): {
                "Model-BF16.gguf": {"type": "file"},
                "Model-Q4_0.gguf": {"type": "file"},
                "mmproj-F32.gguf": {"type": "file"},
                "Other-Q4_0.gguf": {"type": "file"},
            }
        }
        self.assertEqual(
            find_weight_alternatives("org/repo", "Model-Q4_K_M.gguf", tree_cache),
            ["Model-BF16.gguf", "Model-Q4_0.gguf"],
        )


if __name__ == "__main__":
    unittest.main()
