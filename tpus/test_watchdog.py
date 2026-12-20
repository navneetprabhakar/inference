"""Offline regression tests. Cloud commands and trainer processes are never launched."""
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import tpu_campaign as api, watchdog as wd, worker
from .launch_comp_stem_tpu import phases as comp_phases, render_two_stage_startup_script


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"
        self.uri = "gs://test/experiment"
        self.phases = [api.phase_spec("pretrain", "wsd", 8, 4096, 2, 32, .00005, 2, 5)]
        self.args = SimpleNamespace(approve_paid_gcp=True, interval=15, hard_cap_usd=2.)
        self.candidates = [("v6e-4", ["zone-a", "zone-b"])]
        self.now = 10000.
        self.commands = []
        self.closed = set()
        self.states = ["CREATING", "WAITING_FOR_RESOURCES", "PROVISIONING", "ACTIVE"]
        self.status = "COMPLETED"
        self.deleted = []
        self.patch(api, "run_cmd", side_effect=self.command)
        self.patch(worker, "storage", side_effect=self.storage)
        self.patch(wd.time, "time", side_effect=lambda: self.now)
        self.patch(wd.time, "sleep", side_effect=self.advance)

    def patch(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def advance(self, dt):
        self.now += dt

    def storage(self, verb, uri, **kwargs):
        self.assertEqual(verb, "cat")
        run = json.loads(self.path.read_text())["runs"][-1]
        self.assertIn("/attempts/" + run["vm_name"] + "/", uri)
        return json.dumps(dict(vm_name=run["vm_name"], vm_state=self.status, updated_at=self.now))

    def command(self, argv, **kwargs):
        if argv[1] == "storage":
            if argv[2] == "cp":
                api.package_tpus_code(Path(argv[-1]))
            return subprocess.CompletedProcess(argv, 0, "40", "")
        kind, action, key = argv[3:6]
        self.commands.append((kind, action, key))
        run = json.loads(self.path.read_text())["runs"][-1]
        self.assertEqual(key, run["qr_id"] if kind == wd.QUEUE else run["vm_name"])
        self.assertIn("--project=proj", argv)
        self.assertIn("--zone=" + run["zone"], argv)
        self.assertFalse(run["closed"])
        if action == "delete":
            self.deleted.append(key)
            self.closed.add(key)
        elif action == "describe":
            if key in self.closed:
                return subprocess.CompletedProcess(argv, 1, "", "NOT_FOUND: " + key)
            if kind == wd.QUEUE:
                state = dict(state=self.states.pop(0) if self.states else "ACTIVE")
            else:
                state = "READY"
            return subprocess.CompletedProcess(argv, 0, json.dumps(dict(name=key, state=state)), "")
        else:
            self.assertEqual(action, "create")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def watch(self):
        return wd.watch(self.args, "proj", self.uri, self.path, self.candidates, self.phases, None)

    def test_queue_and_scoped_cleanup(self):
        self.assertEqual(self.watch(), 0)
        ledger = json.loads(self.path.read_text())
        self.assertEqual(len(ledger["runs"]), 1)
        run = ledger["runs"][0]
        self.assertEqual(self.deleted, [run["qr_id"], run["vm_name"]])
        self.assertTrue(run["closed"] and ledger["completed"])
        # CREATING + WAITING_FOR_RESOURCES (30s) accrue $0.00; PROVISIONING -> READY (15s) is billed
        self.assertAlmostEqual(ledger["accrued_usd"], 15 * 4.32 / 3600)
        self.assertEqual(run["queued_seconds"], 30.0)
        self.assertFalse(any(action == "list" for _, action, _ in self.commands))

    def test_queue_wait_across_busy_zones_costs_zero_usd(self):
        self.candidates = [("v5litepod-4", [f"zone-{i}" for i in range(6)])]
        # First 5 zones expire after waiting in queue; 6th zone allocates immediately
        self.states = [
            "WAITING_FOR_RESOURCES", "EXPIRED",
            "WAITING_FOR_RESOURCES", "EXPIRED",
            "WAITING_FOR_RESOURCES", "EXPIRED",
            "WAITING_FOR_RESOURCES", "EXPIRED",
            "WAITING_FOR_RESOURCES", "EXPIRED",
            "PROVISIONING", "ACTIVE",
        ]
        self.assertEqual(self.watch(), 0)
        ledger = json.loads(self.path.read_text())
        self.assertTrue(ledger["completed"])
        self.assertEqual(len(ledger["runs"]), 6)
        # Only the 6th zone (15s PROVISIONING -> READY at $1.92/hr) accrued compute spend
        self.assertAlmostEqual(ledger["accrued_usd"], 15 * 1.92 / 3600)

    def test_unconfirmed_queued_resource_rotates_at_zero_usd(self):
        self.candidates = [("v5litepod-4", ["zone-bad", "zone-good"])]
        self.patch(
            wd,
            "current_state",
            side_effect=["UNCONFIRMED", "UNCONFIRMED", "UNCONFIRMED", "UNCONFIRMED", "PROVISIONING", "READY"],
        )
        self.assertEqual(self.watch(), 0)
        ledger = json.loads(self.path.read_text())
        self.assertTrue(ledger["completed"])
        self.assertEqual(len(ledger["runs"]), 2)
        self.assertIsNone(ledger["runs"][0].get("billable_started_at"))
        self.assertAlmostEqual(ledger["accrued_usd"], 15 * 1.92 / 3600)

    def test_ready_node_delayed_and_status_retry(self):
        self.patch(wd, "current_state", side_effect=["PROVISIONING", "UNCONFIRMED", "READY", "READY"])
        self.patch(wd, "attempt_status", side_effect=[subprocess.TimeoutExpired("mock", 10),
                                                     {"vm_state": "COMPLETED"}])
        self.watch()
        self.assertEqual(len(json.loads(self.path.read_text())["runs"]), 1)

    def test_restart_retains_owned_attempt_and_cost(self):
        ledger = api.new_ledger("v6e-4", 2., self.uri)
        ledger.update(project="proj", run_id="r")
        ledger["runs"].append(dict(run_id="r", project="proj", vm_name="mine", qr_id="my-qr",
                                   started_at=self.now-200, deadline=self.now+200,
                                   hourly_rate_usd=4.32, zone="zone-a", closed=False))
        api.save_ledger(self.path, ledger)
        self.watch()
        self.assertFalse(any(a == "create" for _, a, _ in self.commands))
        self.assertEqual(json.loads(self.path.read_text())["accrued_seconds"], 245)

    def test_cleanup_error_blocks_replacement(self):
        with patch.object(wd, "cleanup", side_effect=api.TPUSafetyError("unconfirmed")):
            for _ in range(2):
                with self.assertRaisesRegex(api.TPUSafetyError, "unconfirmed"):
                    self.watch()
        self.assertEqual(sum(a == "create" for _, a, _ in self.commands), 1)
        self.assertFalse(json.loads(self.path.read_text())["runs"][0]["closed"])

    def test_cap_during_provisioning(self):
        self.states = ["PROVISIONING", "PROVISIONING", "PROVISIONING", "ACTIVE"]
        self.args.hard_cap_usd = .18
        with self.assertRaisesRegex(api.TPUSafetyError, "spending limit"):
            self.watch()
        self.assertEqual(len(self.deleted), 2)
        self.assertTrue(json.loads(self.path.read_text())["runs"][0]["closed"])

    def test_quota_and_direct_fallback(self):
        def create(run, *args):
            if run["zone"] == "zone-a":
                return subprocess.CompletedProcess([], 1, "", "Quota limit exceeded")
            if run["qr_id"]:
                return subprocess.CompletedProcess([], 1, "", "Queueing is not supported")
            return subprocess.CompletedProcess([], 0, "", "")
        self.patch(wd, "submit", side_effect=create)
        self.watch()
        ledger = json.loads(self.path.read_text())
        self.assertEqual(len(ledger["runs"]), 3)
        self.assertIsNone(ledger["runs"][-1]["qr_id"])
        self.assertEqual(len(self.deleted), 1)

    def test_failed_worker_does_not_relaunch(self):
        self.status = "FAILED"
        with self.assertRaisesRegex(api.TPUSafetyError, "startup.log"):
            self.watch()
        self.assertEqual(len(self.deleted), 2)

    def test_preempted_attempt_rotates_only_after_cleanup(self):
        self.states = ["SUSPENDED", "ACTIVE"]
        self.watch()
        self.assertEqual(len(self.deleted), 4)
        self.assertEqual([a for _, a, _ in self.commands if a != "describe"],
                         ["create", "delete", "delete"] * 2)

    def test_no_approval_no_commands(self):
        self.args.approve_paid_gcp = False
        with self.assertRaises(api.TPUSafetyError):
            self.watch()
        api.run_cmd.assert_not_called()

    def test_status_wrong_owner(self):
        worker.storage.side_effect = None
        worker.storage.return_value = '{"vm_name":"unrelated","vm_state":"COMPLETED"}'
        with self.assertRaisesRegex(api.TPUSafetyError, "different worker"):
            self.watch()
        self.assertNotIn("unrelated", self.deleted)

    def test_submission_timeout(self):
        self.patch(wd, "submit", side_effect=subprocess.TimeoutExpired("mock", 60))
        with self.assertRaises(subprocess.TimeoutExpired):
            self.watch()
        self.assertEqual(len(self.deleted), 2)
        self.assertEqual(len(json.loads(self.path.read_text())["runs"]), 1)

    def test_backup_not_present_on_controller_start(self):
        with patch.object(wd, "preflight", side_effect=api.TPUSafetyError("missing input")):
            with self.assertRaisesRegex(api.TPUSafetyError, "missing input"):
                self.watch()
        api.run_cmd.assert_not_called()

    def test_foreign_ledger(self):
        api.save_ledger(self.path, api.new_ledger("v6e-4", 2., "gs://other/job"))
        with self.assertRaises(api.TPUSafetyError):
            self.watch()
        api.run_cmd.assert_not_called()


class WorkerTests(unittest.TestCase):
    def test_startup_syntax(self):
        script = render_two_stage_startup_script("gs://test/run", 4)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        compile(script.split("\n", 3)[3].rsplit("\nGANESH_WORKER", 1)[0], "worker.py", "exec")
        smoke = comp_phases(smoke_test=True)
        self.assertIn("--weight-decay", smoke[0]["flags"])
        self.assertIn("0.01", smoke[0]["flags"])
        self.assertEqual(smoke[0]["flags"][smoke[0]["flags"].index("--steps") + 1], "10")
        self.assertEqual(smoke[1]["flags"][smoke[1]["flags"].index("--steps") + 1], "6")

    def test_interrupted_publish_and_corruption(self):
        objects = {}
        def storage(verb, src, dest=None, *extra, **kwargs):
            if verb == "cat":
                return objects[src].decode()
            if isinstance(src, Path):
                objects[dest] = src.read_bytes()
            else:
                dest.write_bytes(objects[src])
        with tempfile.TemporaryDirectory() as d, patch.object(worker, "storage", side_effect=storage):
            root = Path(d)
            for name in worker.SNAPSHOT:
                (root / name).write_bytes(b"previous")
            (root / "metadata.json").write_text('{"step":3}')
            slot = "gs://test/snapshots"
            worker.publish_snapshot(root, slot, "one")
            (root / "metadata.json").write_text('{"step":4}')
            (root / "model.safetensors").write_bytes(b"new")
            (root / "optimizer.safetensors").unlink()
            with self.assertRaises(FileNotFoundError):
                worker.publish_snapshot(root, slot, "two")
            self.assertTrue(worker.restore(slot, root / "restored"))
            self.assertEqual((root / "restored/model.safetensors").read_bytes(), b"previous")
            prefix = json.loads(objects[slot + "/latest.json"])["prefix"]
            objects[prefix + "/model.safetensors"] = b"corrupt"
            with self.assertRaisesRegex(ValueError, "corrupt"):
                worker.restore(slot, root / "corrupt")

    def test_two_stage_restart_uses_published_model(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = dict(uri="gs://test/run", attempt="a", run_id="r", deadline=1e12,
                       phases=[dict(name=s, data=s) for s in ("pretrain", "sft")])
            objects = {}
            def storage(verb, src, dest=None, *extra, **kwargs):
                if verb == "cat":
                    return objects.get(src)
                if isinstance(src, Path):
                    objects[dest] = src.read_bytes()
                elif src in objects:
                    dest.write_bytes(objects[src])
            def simulate(phase, source, data, output, bf16):
                if phase["name"] == "pretrain":
                    bf16 = output / "step-00000005"
                else:
                    self.assertEqual((source / "model.safetensors").read_bytes(), b"pretrain")
                bf16.mkdir(parents=True)
                (bf16 / "config.json").write_text("{}")
                (bf16 / "metadata.json").write_text('{"step": 5}')
                (bf16 / "model.safetensors").write_bytes(phase["name"].encode())
            with patch.object(worker, "storage", side_effect=storage), \
                    patch.object(worker.subprocess, "run") as command, \
                    patch.object(worker.Worker, "train", side_effect=simulate) as fake:
                for name in ("a", "b"):
                    work = root / name
                    work.mkdir()
                    worker.Worker(dict(cfg, attempt=name), work).run()
                self.assertEqual(fake.call_count, 2)
                self.assertTrue(all(c.args[0][0] == "tar" for c in command.call_args_list))

    def test_terminal_status_written_once(self):
        w = worker.Worker(dict(uri="gs://test/job", run_id="r", attempt="vm"), Path("."))
        with patch.object(worker.signal, "signal"), patch.object(w, "status") as status, \
                patch.object(w, "run", side_effect=InterruptedError):
            self.assertEqual(w.supervise(), 75)
            status.assert_called_once_with("PREEMPTED")

    def test_three_phase_branch_from_pretrain_with_bf16_exports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            phases = [
                dict(name="pretrain", data="pretrain", export_bf16=True),
                dict(name="stem_sft", data="stem_sft", init_from_phase="pretrain", export_bf16=True),
                dict(name="instruct_sft", data="instruct_sft", init_from_phase="pretrain", export_bf16=True),
            ]
            cfg = dict(uri="gs://test/run", attempt="a", run_id="r", deadline=1e12, phases=phases)
            objects = {}
            seen_sources = {}
            def storage(verb, src, dest=None, *extra, **kwargs):
                if verb == "cat":
                    return objects.get(src)
                if isinstance(src, Path):
                    objects[dest] = src.read_bytes()
                elif src in objects:
                    dest.write_bytes(objects[src])
            def simulate(phase, source, data, output, bf16):
                if phase["name"] != "pretrain":
                    seen_sources[phase["name"]] = (source / "model.safetensors").read_bytes()
                if phase["name"] != "instruct_sft":
                    step_dir = output / "step-00000005"
                    step_dir.mkdir(parents=True)
                    (step_dir / "config.json").write_text("{}")
                    (step_dir / "metadata.json").write_text('{"step": 5}')
                    (step_dir / "model.safetensors").write_bytes(phase["name"].encode())
                if bf16 is not None:
                    bf16.mkdir(parents=True)
                    (bf16 / "config.json").write_text("{}")
                    (bf16 / "metadata.json").write_text('{"step": 5}')
                    (bf16 / "model.safetensors").write_bytes((phase["name"] + "_bf16").encode())
            with patch.object(worker, "storage", side_effect=storage), \
                    patch.object(worker.subprocess, "run"), \
                    patch.object(worker.Worker, "train", side_effect=simulate):
                work = root / "a"
                work.mkdir()
                worker.Worker(cfg, work).run()
            self.assertEqual(seen_sources["stem_sft"], b"pretrain")
            self.assertEqual(seen_sources["instruct_sft"], b"pretrain")
            self.assertIn("gs://test/run/runs/r/finished/pretrain_bf16/latest.json", objects)
            self.assertIn("gs://test/run/runs/r/finished/stem_sft_bf16/latest.json", objects)
            self.assertIn("gs://test/run/runs/r/finished/instruct_sft/latest.json", objects)
