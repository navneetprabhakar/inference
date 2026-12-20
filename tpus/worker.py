"""TPU startup supervisor, embedded in VM metadata. Keep imports stdlib only."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

MODEL = ("config.json", "metadata.json", "model.safetensors")
SNAPSHOT = MODEL + ("optimizer.safetensors",)
ARCHIVES = ("cpython-3.12-linux.tar.gz", "tpus_site_py312.tar.gz", "tpus_code.tar.gz")


def storage(*args, optional=False, timeout=900):
    # The bundled Python packages must never shadow gcloud's own dependencies.
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run(["gcloud", "storage", *map(str, args)], env=env,
                            text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        if optional and any(msg in result.stderr.lower() for msg in
                            ("no urls matched", "matched no objects", "no such object", "http 404")):
            return None
        raise RuntimeError(result.stderr[-1500:] or "Storage operation failed")
    return result.stdout


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def write_json(uri, payload):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "record.json"
        tmp.write_text(json.dumps(payload))
        storage("cp", tmp, uri, timeout=30)


def publish_snapshot(path, slot, attempt, files=SNAPSHOT):
    """Publish a new pointer only after all immutable objects have arrived."""
    step = json.loads((path / "metadata.json").read_text())["step"]
    prefix = f"{slot}/{attempt}/step-{step:08d}-{uuid.uuid4().hex}"
    hashes = {}
    for name in files:
        hashes[name] = digest(path / name)
        storage("cp", path / name, f"{prefix}/{name}")
    write_json(f"{slot}/latest.json", dict(prefix=prefix, step=step, hashes=hashes))
    print(json.dumps(dict(event="snapshot_committed", step=step, prefix=prefix)), flush=True)


def restore(slot, dest, files=SNAPSHOT):
    data = storage("cat", f"{slot}/latest.json", optional=True, timeout=30)
    if data is None:
        return False
    record = json.loads(data)
    if not record["prefix"].startswith(slot + "/") or set(record["hashes"]) != set(files):
        raise ValueError("Invalid snapshot pointer")
    dest.mkdir()
    for name in files:
        storage("cp", record["prefix"] + "/" + name, dest / name)
        if digest(dest / name) != record["hashes"][name]:
            raise ValueError("Incomplete or corrupt snapshot " + name)
    if json.loads((dest / "metadata.json").read_text())["step"] != record["step"]:
        raise ValueError("Checkpoint step mismatch")
    return True


def render(uri, attempt, phases, chips, run_id, deadline):
    config = json.dumps(dict(uri=uri, attempt=attempt, phases=phases, chips=chips,
                             run_id=run_id, deadline=deadline))
    return ("#!/usr/bin/env bash\nset -eu\nexec python3 -u - " + shlex.quote(config)
            + " <<'GANESH_WORKER'\n" + Path(__file__).read_text() + "\nGANESH_WORKER\n")


class Worker:
    def __init__(self, cfg, work):
        self.cfg, self.work = cfg, work
        self.attempt = cfg["attempt"]
        self.base = cfg["uri"] + "/runs/" + cfg["run_id"]
        self.logs = self.base + "/attempts/" + self.attempt
        self.phase = "bootstrap"
        self.stopped = False
        self.child = None

    def stop(self, *_):
        self.stopped = True
        if self.child and self.child.poll() is None:
            self.child.terminate()

    def status(self, state):
        log = self.work / "startup.log"
        try:
            if log.exists():
                storage("cp", log, self.logs + "/startup.log", timeout=15)
        except Exception:
            traceback.print_exc()
        write_json(self.logs + "/status.json", dict(vm_name=self.attempt, vm_state=state,
                                                   phase=self.phase, updated_at=time.time()))

    def check(self):
        if self.stopped or time.time() >= self.cfg["deadline"]:
            raise InterruptedError("Preempted or worker deadline reached")

    def train(self, phase, source, data, output, bf16):
        slot = self.base + "/snapshots/" + self.phase
        resume = self.work / (self.phase + "_resume")
        initial = ["--resume", resume] if restore(slot, resume) else ["--init-from", source]
        bf16_flags = ["--export-bf16-dir", bf16] if bf16 is not None else []
        command = [self.work / "python/bin/python3", "-u", "-m", "tpus.trainer",
                   *initial, "--data-dir", data, "--output-dir", output,
                   "--compile-cache-dir", self.work / "cache", *bf16_flags,
                   "--chips", self.cfg["chips"], "--snapshot-uri", slot, "--attempt", self.attempt,
                   *phase["flags"], "--train"]
        self.check()
        log_p = self.work / "startup.log"
        prev_compiles = log_p.read_text(errors="ignore").count('"compile_complete"') if log_p.is_file() else 0
        cache = self.work / "cache"
        env = dict(os.environ, PYTHONPATH=f"{self.work}/site:{self.work}")
        self.child = subprocess.Popen(list(map(str, command)), env=env, cwd=self.work)
        cached = False

        def _try_upload_cache():
            nonlocal cached
            if cached or self.stopped or not cache.is_dir() or not any(cache.iterdir()):
                return
            cur_compiles = log_p.read_text(errors="ignore").count('"compile_complete"') if log_p.is_file() else 0
            if cur_compiles <= prev_compiles:
                return
            try:
                storage("cp", "-r", str(cache) + "/*", self.base + "/cache/", timeout=90)
                cached = True
            except Exception:
                traceback.print_exc()

        try:
            while self.child.poll() is None:
                if self.stopped or time.time() >= self.cfg["deadline"]:
                    self.stop()
                    break
                try:
                    self.child.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    self.status("RUNNING")
                    _try_upload_cache()
            self.check()
            if self.child.returncode == 75:
                raise InterruptedError("Trainer stopped")
            if self.child.returncode:
                raise RuntimeError(f"Trainer exited {self.child.returncode}")
            _try_upload_cache()
        finally:
            if self.child.poll() is None:
                self.child.terminate()
                try:
                    self.child.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
            self.child = None

    def run(self):
        inputs = self.cfg["uri"] + "/inputs"
        self.status("BOOTSTRAPPING")
        for name in ARCHIVES:
            self.check()
            storage("cp", inputs + "/" + name, self.work / name)
            subprocess.run(["tar", "-xzf", name], cwd=self.work, check=True)
        cache = self.work / "cache"
        cache.mkdir()
        try:
            storage("cp", "-r", self.base + "/cache/*", str(cache) + "/", optional=True, timeout=90)
        except Exception:
            traceback.print_exc()
        source = self.work / "base_model"
        source.mkdir()
        storage("cp", "-r", inputs + "/base_model/*", str(source) + "/")
        phase_sources = {"base_model": source}
        for i, phase in enumerate(self.cfg["phases"]):
            self.check()
            self.phase = phase["name"]
            last = i == len(self.cfg["phases"]) - 1
            want_bf16 = last or bool(phase.get("export_bf16"))
            init_key = phase.get("init_from_phase")
            cur_source = phase_sources[init_key] if init_key else source
            slot = self.base + "/finished/" + self.phase
            done = self.work / (self.phase + "_done")
            if restore(slot, done, MODEL):
                source = done
                phase_sources[self.phase] = done
                continue
            self.status("STAGING")
            data = self.work / (self.phase + "_data")
            data.mkdir()
            storage("cp", "-r", inputs + "/" + phase["data"] + "/*", str(data) + "/")
            out = self.work / (self.phase + "_out")
            bf16 = (self.work / (self.phase + "_bf16")) if want_bf16 else None
            self.status("RUNNING")
            self.train(phase, cur_source, data, out, bf16)
            self.check()
            if last:
                publish_snapshot(bf16, slot, self.attempt, MODEL)
                source = bf16
            else:
                fp32_last = sorted(out.glob("step-*"))[-1]
                publish_snapshot(fp32_last, slot, self.attempt, MODEL)
                if bf16 is not None:
                    publish_snapshot(bf16, slot + "_bf16", self.attempt, MODEL)
                    shutil.rmtree(bf16, ignore_errors=True)
                source = fp32_last
            phase_sources[self.phase] = source
            shutil.rmtree(data, ignore_errors=True)
            if not last:
                # Retain only the final FP32 model for downstream phase transitions; release earlier snapshots & optimizer files.
                for snap in sorted(out.glob("step-*"))[:-1]:
                    shutil.rmtree(snap, ignore_errors=True)
                for opt in out.glob("step-*/optimizer.safetensors"):
                    opt.unlink()
        self.phase = "done"

    def supervise(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        terminal = "FAILED"
        try:
            self.run()
            terminal = "COMPLETED"
        except InterruptedError:
            terminal = "PREEMPTED"
        except Exception:
            traceback.print_exc()
            if self.stopped:
                terminal = "PREEMPTED"
        finally:
            # This process is the only writer. Never overwrite a terminal state on EXIT.
            for retry in range(3):
                try:
                    self.status(terminal)
                    break
                except Exception:
                    if retry == 2:
                        raise
                    time.sleep(1)
        return 0 if terminal == "COMPLETED" else 75 if terminal == "PREEMPTED" else 1


if __name__ == "__main__":
    config = json.loads(sys.argv[1])
    directory = Path(tempfile.mkdtemp(prefix="ganesh-tpu-", dir="/var/tmp"))
    with (directory / "startup.log").open("w") as stream:
        os.dup2(stream.fileno(), 1)
        os.dup2(stream.fileno(), 2)
        print("Worker", config["attempt"], sys.version, flush=True)
        sys.exit(Worker(config, directory).supervise())
