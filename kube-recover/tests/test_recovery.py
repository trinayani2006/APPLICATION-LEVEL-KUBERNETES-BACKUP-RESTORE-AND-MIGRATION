import copy
import json
from pathlib import Path
import tempfile
import unittest

from kube_recover.emulator import Cluster, expected_state, migrate, oracle
from kube_recover.fixtures import challenge, fixture, resource, rules, target_profile, workload
from kube_recover.live import desired_subset
from kube_recover.planner import identity, plan, quantity, validate_plan
from kube_recover.repository import CHUNK, Repository
from kube_recover.service import RunningService, get_json, probe
from kube_recover.util import RecoveryError, digest, file_hash, write_json


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.rs, self.tp, self.rm = workload(), target_profile(), rules()

    def test_full_plan_and_inputs_not_mutated(self):
        before = copy.deepcopy((self.rs, self.tp, self.rm))
        p = plan(self.rs, self.tp, self.rm)
        self.assertTrue(p["accepted"], p["rejections"])
        self.assertEqual(before, (self.rs, self.tp, self.rm))
        self.assertEqual(p, plan(self.rs, self.tp, self.rm))
        self.assertEqual(next(r for r in p["resources"] if r["kind"] == "Deployment")["apiVersion"], "apps/v1")

    def test_ablation_actual_outcomes(self):
        counts = []
        for variant in ("naive", "api", "api-storage", "full"):
            counts.append(sum(plan(*challenge(c), self.rm, variant)["accepted"] for c in ("compatible", "api", "storage", "namespace-crd")))
        self.assertEqual(counts, [1, 2, 3, 4])

    def test_three_profiles(self):
        for name in "ABC":
            with self.subTest(profile=name):
                p = plan(self.rs, target_profile(name), rules(name))
                self.assertTrue(p["accepted"], p["rejections"])

    def test_insufficient_capacity(self):
        self.tp["storage_classes"]["standard-rwo"]["max_capacity"] = "1Mi"
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_unsupported_access_mode(self):
        self.rs[2]["spec"]["accessModes"] = ["ReadWriteMany"]
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_no_implicit_default_storage_class(self):
        self.rs[2]["spec"].pop("storageClassName")
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_unsupported_volume_mode(self):
        self.rs[2]["spec"]["volumeMode"] = "Block"
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_unsupported_datasource(self):
        self.rs[2]["spec"]["dataSource"] = {"name": "foreign-snapshot", "kind": "VolumeSnapshot"}
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_unknown_api_kind(self):
        self.rs[3]["apiVersion"] = "apps/v99"
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_selector_derivation(self):
        self.rs[3]["spec"].pop("selector")
        p = plan(self.rs, self.tp, self.rm)
        self.assertTrue(p["accepted"])
        self.assertEqual(next(r for r in p["resources"] if r["kind"] == "Deployment")["spec"]["selector"], {"matchLabels": {"app": "state-service"}})

    def test_selector_mismatch(self):
        self.rs[3]["spec"]["selector"]["matchLabels"] = {"app": "wrong"}
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_legacy_semantic_loss_rejected(self):
        self.rs[3]["spec"]["rollbackTo"] = {"revision": 1}
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_missing_config_dependency(self):
        self.rs = [r for r in self.rs if r["kind"] != "ConfigMap"]
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_optional_dependency(self):
        self.rs[3]["spec"]["template"]["spec"]["containers"][0]["envFrom"][0]["configMapRef"]["optional"] = True
        self.rs = [r for r in self.rs if r["kind"] != "ConfigMap"]
        self.assertTrue(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_missing_crd(self):
        self.rs = [r for r in self.rs if r["kind"] != "CustomResourceDefinition"]
        self.assertFalse(plan(self.rs, target_profile("C"), rules("C"))["accepted"])

    def test_crd_precedes_custom_resource(self):
        p = plan(self.rs, target_profile("C"), rules("C"))
        kinds = [r["kind"] for r in p["resources"]]
        self.assertLess(kinds.index("CustomResourceDefinition"), kinds.index("Checkpoint"))

    def test_dependency_cycle(self):
        self.rs[1]["metadata"]["annotations"] = {"recovery.example.io/depends-on": "|ConfigMap|legacy|other"}
        other = resource("ConfigMap", "other", data={})
        other["metadata"]["annotations"] = {"recovery.example.io/depends-on": "|ConfigMap|legacy|app-config"}
        self.rs.append(other)
        p = plan(self.rs, self.tp, self.rm)
        self.assertTrue(any("cycle" in x["reason"] for x in p["rejections"]))

    def test_collision(self):
        self.rs.append(copy.deepcopy(self.rs[1]))
        self.assertFalse(plan(self.rs, self.tp, self.rm)["accepted"])

    def test_statefulset_service_dependency_overrides_phase(self):
        deployment = self.rs[3]
        deployment["kind"], deployment["apiVersion"] = "StatefulSet", "apps/v1"
        deployment["spec"]["serviceName"] = "state-service"
        p = plan(self.rs, self.tp, self.rm)
        self.assertTrue(p["accepted"], p["rejections"])
        kinds = [r["kind"] for r in p["resources"]]
        self.assertLess(kinds.index("Service"), kinds.index("StatefulSet"))

    def test_plan_tampering_rejected(self):
        p = plan(self.rs, self.tp, self.rm)
        p["resources"][0]["metadata"]["name"] = "tampered"
        with self.assertRaises(RecoveryError):
            validate_plan(p)

    def test_target_and_rules_drift(self):
        p = plan(self.rs, self.tp, self.rm)
        with self.assertRaises(RecoveryError):
            validate_plan(p, {**self.tp, "name": "changed"})
        with self.assertRaises(RecoveryError):
            validate_plan(p, rules={**self.rm, "install_bundled_crds": False})

    def test_rejected_plan_cannot_execute(self):
        p = plan(self.rs, self.tp, self.rm, "naive")
        with self.assertRaises(RecoveryError):
            validate_plan(p)

    def test_quantities(self):
        self.assertEqual(quantity("1Gi"), 1024**3)
        self.assertEqual(quantity("1.5Gi"), 1610612736)
        self.assertEqual(quantity("1G"), 1000000000)
        self.assertEqual(quantity("1e6"), 1000000)
        for invalid in ["-1Gi", "0", "unknown"]:
            with self.assertRaises(RecoveryError):
                quantity(invalid)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = fixture(self.root / "source.bin", 2)
        self.repo = Repository(self.root / "repo")

    def test_both_paths_exact_restore(self):
        for method in ("snapshot", "chunked"):
            with self.subTest(method=method):
                b = self.repo.backup(self.state, workload(), method)
                self.repo.verify(b["backup_id"])
                self.repo.restore(b["backup_id"], self.root / "restored.bin")
                self.assertEqual(file_hash(self.state), file_hash(self.root / "restored.bin"))

    def test_deduplication(self):
        b = self.repo.backup(self.state, [])
        self.assertEqual(b["bytes_written"], CHUNK)
        self.assertEqual(self.repo.backup(self.state, [])["bytes_written"], 0)

    def test_corrupt_chunk_fails_without_overwriting_target(self):
        b = self.repo.backup(self.state, [])
        m = self.repo.manifest(b["backup_id"])
        self.repo._object_path(m["chunks"][0]).write_bytes(b"bad")
        target = self.root / "restored.bin"
        target.write_bytes(b"known-good")
        with self.assertRaises(RecoveryError):
            self.repo.restore(b["backup_id"], target)
        self.assertEqual(target.read_bytes(), b"known-good")
        self.assertFalse(list(self.root.glob(".restore-*")))

    def test_corrupt_snapshot(self):
        b = self.repo.backup(self.state, [], "snapshot")
        (self.root / "repo" / "backups" / (b["backup_id"] + ".image")).write_bytes(b"bad")
        with self.assertRaises(RecoveryError):
            self.repo.verify(b["backup_id"])

    def test_manifest_tamper(self):
        b = self.repo.backup(self.state, [])
        m = self.repo.manifest(b["backup_id"])
        m["state_bytes"] += 1
        write_json(self.repo._backup_path(b["backup_id"]), m)
        with self.assertRaises(RecoveryError):
            self.repo.verify(b["backup_id"])

    def test_traversal_and_repo_overwrite_rejected(self):
        with self.assertRaises(RecoveryError):
            self.repo.manifest("../../escape")
        b = self.repo.backup(self.state, [])
        with self.assertRaises(RecoveryError):
            self.repo.restore(b["backup_id"], self.repo.root / "overwrite.bin")

    def test_corrupt_existing_chunk_not_reused(self):
        b = self.repo.backup(self.state, [])
        m = self.repo.manifest(b["backup_id"])
        self.repo._object_path(m["chunks"][0]).write_bytes(b"corruption")
        with self.assertRaises(RecoveryError):
            self.repo.backup(self.state, [])

    def test_missing_backup(self):
        with self.assertRaises(FileNotFoundError):
            self.repo.manifest("0" * 32)


class VeleroTests(unittest.TestCase):
    def test_bundle_binds_source_and_emits_pvc_mapping(self):
        from kube_recover.velero import bundle
        with tempfile.TemporaryDirectory() as tmp:
            rs = workload(legacy=False, custom=False)
            tp = target_profile("C")
            rm = {"namespace_map": {"recovered": "default"}, "storage_map": {"standard-rwo": "local-rwo"}}
            p = plan(rs, tp, rm)
            result = bundle(rs, p, tmp, "test-backup")
            self.assertIn("--namespace-mappings", result["restore_command"])
            backup = json.loads((Path(tmp) / "backup.json").read_text())
            self.assertTrue(backup["spec"]["defaultVolumesToFsBackup"])
            cm = json.loads((Path(tmp) / "modifiers-configmap.json").read_text())
            modifier = json.loads(cm["data"]["modifiers.yaml"])["resourceModifierRules"][0]
            self.assertEqual(modifier["conditions"]["namespaces"], ["recovered"])
            self.assertEqual(modifier["patches"][1]["value"], "local-rwo")
            with self.assertRaises(RecoveryError):
                bundle([], p, tmp, "test-backup")

    def test_unsupported_conversion_not_silently_dropped(self):
        from kube_recover.velero import bundle
        with tempfile.TemporaryDirectory() as tmp:
            rs = workload()
            with self.assertRaises(RecoveryError):
                bundle(rs, plan(rs, target_profile(), rules()), tmp, "test-backup")

    def test_csi_bundle_enables_snapshot_data_movement(self):
        from kube_recover.velero import bundle
        with tempfile.TemporaryDirectory() as tmp:
            rs = workload(legacy=False, custom=False)
            p = plan(rs, target_profile(), {})
            bundle(rs, p, tmp, "csi-test", "csi")
            backup = json.loads((Path(tmp) / "backup.json").read_text())
            self.assertTrue(backup["spec"]["snapshotMoveData"])
            self.assertFalse(backup["spec"]["defaultVolumesToFsBackup"])


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = fixture(self.root / "source.bin", 2)
        self.expected = expected_state(self.state)
        self.repo = Repository(self.root / "repo")
        self.backup = self.repo.backup(self.state, workload())
        self.cluster = Cluster(self.root / "target", target_profile())

    def test_migration_and_idempotent_retry(self):
        for _ in range(2):
            result = migrate(self.repo, self.backup["backup_id"], self.cluster, rules(), self.expected)
            self.assertTrue(result["accepted"])
        self.assertEqual(json.loads(self.cluster.checkpoint.read_text())["phase"], "accepted")

    def test_oracle_catches_silent_nonfirst_block_corruption(self):
        result = migrate(self.repo, self.backup["backup_id"], self.cluster, rules(), self.expected)
        with self.cluster.state.open("r+b") as f:
            f.seek(5000)
            f.write(b"corruption")
        o = oracle(self.cluster, result["plan"], self.expected)
        self.assertFalse(o["accepted"])
        self.assertFalse(o["dimensions"]["data"])
        self.assertTrue(o["dimensions"]["service"])

    def test_oracle_configuration_drift(self):
        result = migrate(self.repo, self.backup["backup_id"], self.cluster, rules(), self.expected)
        write_json(self.cluster.resources_path, [])
        self.assertFalse(oracle(self.cluster, result["plan"], self.expected)["dimensions"]["resources"])

    def test_http_probes_and_business_hash(self):
        with RunningService(self.state) as app:
            self.assertEqual(get_json(app.url + "/state")["sha256"], self.expected["sha256"])
            self.assertTrue(probe(app.url, self.expected["record0_hash"], 5)["passed"])
            self.assertEqual(probe(app.url, "bad", 3)["errors"], 3)

    def test_live_desired_subset_detects_changed_value(self):
        self.assertTrue(desired_subset({"spec": {"replicas": 1}}, {"spec": {"replicas": 1, "defaulted": True}, "status": {}}))
        self.assertFalse(desired_subset({"spec": {"replicas": 1}}, {"spec": {"replicas": 2}}))

    def test_complete_campaign(self):
        from kube_recover.experiments import evaluate
        result = evaluate(self.root / "campaign", trials=1, probes=5, mib=2)
        self.assertTrue(result["passed"])
        self.assertEqual(result["groups"]["ablation/naive"]["success_rate"], 0.25)
        self.assertEqual(result["kpis"]["recovery_success"], 1)


if __name__ == "__main__":
    unittest.main()
