#!/usr/bin/env python3
"""Build a NoCloud seed ISO for the dedicated Ubuntu 24.04 Docker probe VM."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid


INSTALL_DOCKER = """\
set -eu
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
cat > /etc/apt/sources.list.d/docker.sources <<'EOF'
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \\
    docker-ce docker-ce-cli containerd.io docker-buildx-plugin
usermod -aG docker rexprobe
systemctl enable --now docker
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public_key", type=Path, help="SSH public key for rexprobe")
    parser.add_argument("output", type=Path, help="Path for the new seed ISO")
    args = parser.parse_args()

    cloud_localds = shutil.which("cloud-localds")
    if cloud_localds is None:
        parser.error("cloud-localds is required (cloud-image-utils on Ubuntu/Debian)")
    try:
        key = args.public_key.read_text().strip()
        if len(key.splitlines()) != 1:
            parser.error("provide a file containing one SSH public key")
        subprocess.run(
            ["ssh-keygen", "-l", "-f", str(args.public_key.resolve())],
            check=True,
            capture_output=True,
        )
    except (OSError, UnicodeError, subprocess.CalledProcessError):
        parser.error("could not read a valid SSH public key; pass the .pub file")
    if not key.startswith(("ssh-", "ecdsa-", "sk-")):
        parser.error("expected an SSH public key in OpenSSH format")

    config = {
        "disable_root": True,
        "ssh_pwauth": False,
        "ssh_deletekeys": True,
        "users": [{
            "name": "rexprobe",
            "shell": "/bin/bash",
            "lock_passwd": True,
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "ssh_authorized_keys": [key],
        }],
        "package_update": True,
        "packages": [
            "ca-certificates", "curl", "git", "openssh-server", "python3", "qemu-guest-agent",
        ],
        "runcmd": [["sh", "-c", INSTALL_DOCKER]],
    }
    metadata = {"instance-id": f"rex-probe-{uuid.uuid4()}", "local-hostname": "rex-probe"}

    try:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            user_data = work / "user-data"
            meta_data = work / "meta-data"
            seed = work / "seed.iso"
            user_data.write_text("#cloud-config\n" + json.dumps(config, indent=2) + "\n")
            meta_data.write_text(json.dumps(metadata) + "\n")
            subprocess.run([cloud_localds, seed, user_data, meta_data], check=True)
            with args.output.open("xb") as output, seed.open("rb") as source:
                shutil.copyfileobj(source, output)
    except (OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Created {args.output}")


if __name__ == "__main__":
    main()
