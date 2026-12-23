"""Docker and Rex smoke tests for a disposable Linux CI runner."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "smoke-results"


def run(*args, timeout=30, log=None):
    if log is not None:
        with log.open("ab") as output:
            return subprocess.run(args, stdout=output, stderr=subprocess.STDOUT,
                                  timeout=timeout, check=True)
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def wait_for(check, description, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {description}")


class Smoke:
    def __init__(self, temp, image, labels, *, dockerfile=ROOT / "Dockerfile",
                 diagnostics=REPORT / "diagnostics"):
        self.temp = temp
        self.home = temp / "home"
        self.name = "rex-smoke-" + uuid.uuid4().hex[:12]
        self.image = image or f"{self.name}:smoke"
        self.labels = labels
        self.dockerfile = dockerfile
        self.diagnostics = diagnostics
        self.started = False
        self.ssh_config = None

    def build(self, timeout=600):
        labels = [arg for label in self.labels for arg in ("--label", label)]
        print(f"  Build output: {self.diagnostics / 'build.log'} (timeout: {timeout}s)", flush=True)
        run("docker", "build", "--platform", "linux/amd64", "-f", str(self.dockerfile),
            "-t", self.image, *labels, str(ROOT),
            timeout=timeout, log=self.diagnostics / "build.log")
        self.image_id = run("docker", "image", "inspect", "--format", "{{.Id}}", self.image)

    def start(self, extra_args=()):
        for name, uid, gid, mode in [
            ("home", "1000", "100", "0700"), ("brew", "1000", "100", "0750"),
            ("ssh", "0", "0", "0700"), ("auth", "0", "0", "0755"),
        ]:
            run("sudo", "install", "-d", "-o", uid, "-g", gid, "-m", mode, str(self.temp / name))
        key = self.temp / "client"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
        run("sudo", "install", "-o", "0", "-g", "0", "-m", "0644",
            str(key.with_suffix(".pub")), str(self.temp / "auth/authorized_keys"))
        template = ET.parse(ROOT / "unraid/my-rex-unraid.xml").getroot()
        extra = shlex.split(template.findtext("ExtraParams"))
        caps = [flag for index, value in enumerate(extra) if value in ("--cap-drop", "--cap-add")
                for flag in extra[index:index + 2]]
        mounts = {"home": "/home/rexuser", "brew": "/home/linuxbrew", "ssh": "/var/lib/rex-ssh",
                  "auth": "/run/rex-auth"}
        binds = []
        for name, destination in mounts.items():
            suffix = ",readonly" if name == "auth" else ""
            binds.extend(("--mount", f"type=bind,src={self.temp / name},dst={destination}{suffix}"))
        self.started = True
        run("docker", "run", "-d", "--name", self.name, "--publish", "127.0.0.1::22",
            "--security-opt", f"seccomp={ROOT / 'container/codex-seccomp.json'}",
            *caps, *binds, *extra_args, self.image_id, log=self.diagnostics / "container-start.log")

        def healthy():
            state = json.loads(run("docker", "inspect", "--format", "{{json .State}}", self.name))
            if not state["Running"]:
                raise RuntimeError(f"Container stopped with exit status {state['ExitCode']}")
            return state["Health"]["Status"] == "healthy"

        wait_for(healthy, "Docker health", 100)

    def connect(self):
        self.rex = self.temp / "rex"
        run("docker", "cp", f"{self.name}:/usr/local/bin/rex", str(self.rex))
        self.rex.chmod(0o700)
        port = run("docker", "port", self.name, "22/tcp").rsplit(":", 1)[1]
        host_key = run("sudo", "ssh-keygen", "-y", "-f", str(self.temp / "ssh/ssh_host_ed25519_key"))
        known_hosts = self.temp / "known_hosts"
        known_hosts.write_text(f"[127.0.0.1]:{port} {host_key}\n")
        ssh_dir = Path.home() / ".ssh"
        ssh_dir.mkdir(mode=0o700, exist_ok=True)
        config = ssh_dir / "config"
        with config.open("x") as stream:
            self.ssh_config = config
            stream.write(f"Host 127.0.0.1\n  IdentityFile {self.temp / 'client'}\n"
                         f"  UserKnownHostsFile {known_hosts}\n"
                         "  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n  BatchMode yes\n")
        self.remote = (str(self.rex), "-S", f"ssh://rexuser@127.0.0.1:{port}/run/rex/server.sock")
        self.session = json.loads(run(*self.remote, "new", "smoke", "--json"))["session_id"]
        run(*self.remote, "run", "-s", self.session, "--wait", "--shell=none", "--",
            "/bin/sh", "-c", 'id -u > "$HOME/smoke-uid"; id -un >> "$HOME/smoke-uid"',
            log=self.diagnostics / "rex-ssh.log")
        identity = run("sudo", "cat", str(self.home / "smoke-uid"))
        if identity.splitlines() != ["1000", "rexuser"]:
            raise RuntimeError(f"Unexpected Rex identity: {identity}")
        direct = subprocess.run(
            ("ssh", "-T", "-p", port, "rexuser@127.0.0.1", "true"),
            capture_output=True, timeout=15,
        )
        if direct.returncode == 0 or b"open failed" not in direct.stderr:
            raise RuntimeError("Direct SSH exec was not refused at channel open")
        run(*self.remote, "run", "-s", self.session, "--wait", "--shell=none", "--",
            "/bin/zsh", "-c",
            'test "$(command -v go)" = /usr/local/bin/go && '
            'test "$(command -v gofmt)" = /usr/local/bin/gofmt && '
            'test "$(go env GOPATH)" = "$HOME/go" && '
            '[[ ":$PATH:" == *":$HOME/go/bin:"* ]] && go version',
            log=self.diagnostics / "rex-ssh.log")
        codex_check = r'''
exec > "$HOME/smoke-codex.log" 2>&1
prefix=/home/linuxbrew/.linuxbrew
receipt="$prefix/Caskroom/codex/.metadata/INSTALL_RECEIPT.json"
print -r -- 'Waiting for the Homebrew Codex cask'
until [[ "$(command -v codex)" == "$prefix/bin/codex" &&
         -f "$prefix/bin/codex" && -x "$prefix/bin/codex" &&
         "$(realpath "$prefix/bin/codex")" == "$prefix/Caskroom/codex/"* &&
         -s "$receipt" ]]; do
    sleep 1
done
print -r -- "Found Homebrew cask receipt at $receipt"
codex --version
codex sandbox -- /bin/true
'''
        try:
            run(*self.remote, "run", "-s", self.session, "--wait", "--shell=none", "--",
                "/usr/bin/timeout", "310s", "/bin/zsh", "-ec", codex_check,
                timeout=325, log=self.diagnostics / "rex-ssh.log")
        finally:
            with (self.diagnostics / "rex-ssh.log").open("ab") as output:
                try:
                    subprocess.run(
                        ("docker", "exec", "--user", "1000:100", self.name,
                         "/bin/cat", "--", "/home/rexuser/smoke-codex.log"),
                        stdout=output, stderr=subprocess.STDOUT, timeout=5, check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    output.write(f"Could not collect Codex smoke output: {error}\n".encode())

    def cleanup(self, collect_logs=True):
        if self.ssh_config is not None:
            self.ssh_config.unlink(missing_ok=True)
        if self.started:
            commands = []
            if collect_logs:
                commands.extend([(("inspect", self.name), "container-inspect.json"),
                                 (("logs", self.name), "container.log")])
            commands.append((("rm", "-f", self.name), "cleanup.log"))
            for args, log in commands:
                with (self.diagnostics / log).open("wb") as output:
                    subprocess.run(("docker", *args), stdout=output, stderr=subprocess.STDOUT,
                                   timeout=30, check=False)
        subprocess.run(("sudo", "chown", "-R", str(os.getuid()), str(self.temp)),
                       timeout=30, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dockerfile", type=Path, default=ROOT / "Dockerfile")
    parser.add_argument("--report-dir", type=Path, default=REPORT)
    parser.add_argument("--image")
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--apparmor-profile", help="Use this AppArmor profile for the disposable smoke container")
    parser.add_argument("--build-timeout", type=int, default=600,
                        help="Maximum Docker build time in seconds (default: 600)")
    args = parser.parse_args()
    if args.build_timeout < 1:
        parser.error("--build-timeout must be positive")
    security_options = ("--security-opt", f"apparmor={args.apparmor_profile}") if args.apparmor_profile else ()
    report = args.report_dir
    diagnostics = report / "diagnostics"
    diagnostics.mkdir(parents=True, exist_ok=True)
    (report / "image-id").unlink(missing_ok=True)
    suite = ET.Element("testsuite", name="container-smoke")
    failed = None
    with tempfile.TemporaryDirectory(prefix="rex-smoke-") as folder:
        # The container uses UID 1000, which need not match the GitHub runner UID.
        Path(folder).chmod(0o755)
        smoke = Smoke(Path(folder), args.image, args.label, dockerfile=args.dockerfile,
                      diagnostics=diagnostics)
        try:
            for name, description, check in (
                ("docker_build", "Build the Docker image", lambda: smoke.build(args.build_timeout)),
                ("container_start", "Start the container and wait for health", lambda: smoke.start(security_options)),
                ("rex_ssh", "Verify Rex over SSH and Homebrew Codex", smoke.connect),
            ):
                case = ET.SubElement(suite, "testcase", name=name, classname="rex_unraid.smoke")
                start = time.monotonic()
                if failed:
                    ET.SubElement(case, "skipped", message=f"Blocked by {failed}")
                    print(f"SKIP  {description} (blocked by {failed})", flush=True)
                else:
                    print(f"RUN   {description}", flush=True)
                    try:
                        check()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        failed = name
                        ET.SubElement(case, "failure", message=str(error)).text = str(error)
                        print(f"FAIL  {description}: {error}", flush=True)
                    else:
                        print(f"PASS  {description} ({time.monotonic() - start:.1f}s)", flush=True)
                case.set("time", f"{time.monotonic() - start:.3f}")
                suite.set("tests", str(len(suite)))
                suite.set("failures", str(len(suite.findall("testcase/failure"))))
                suite.set("skipped", str(len(suite.findall("testcase/skipped"))))
                ET.ElementTree(suite).write(report / "junit.xml", encoding="utf-8", xml_declaration=True)
        finally:
            smoke.cleanup()
    if failed is None:
        (report / "image-id").write_text(smoke.image_id + "\n")
    print(f"Report: {report / 'junit.xml'}", flush=True)
    return int(failed is not None)


if __name__ == "__main__":
    raise SystemExit(main())
