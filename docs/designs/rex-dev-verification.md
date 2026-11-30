# Rex container development and verification

This plan gives development sessions access to a disposable Docker engine for iterative testing and compatibility probes. The engine can be local to the developer or on a secondary Linux VM. The Rex image, its security profile, and its deployment design use the same contracts on either host.

## Boundary with CI/CD

- GitHub Actions keeps the build, container health, and Rex-over-SSH checks. The dashboard delivery stage adds Docker-free unit tests and a localhost HTTPS accessibility check against the same built image. Those checks use synthetic inputs and have no access to the development VM or live tailnet credentials.
- Run candidate builds, manual enrollment, failure injection, and Unraid template checks on a developer-controlled host. Use the existing hosted smoke suite through its normal triggers for repository changes. Use the development probes to validate live behavior before merging, and use the separate CI checks to gate repeatable release behavior. [Feature verification contract](rex-tailscale.md#files-and-release-checks)
- A Rex or Codex session without a local Docker engine uses a test host. That limitation does not change the image, grant it host Docker access, or dictate which Rex startup method to use.

## Choose a test host

| Path | Use it when | Where the work runs |
| --- | --- | --- |
| Local Linux Docker engine | The developer has a disposable or otherwise suitable amd64 Docker host. | Run the checkout, build, bind mounts, and probes on that host. |
| Secondary Linux VM over SSH | The coordinator is in the Rex container or another environment without Docker. | Run the build and probes inside the VM over SSH. The coordinator only needs an SSH client and authorized access. |
| Docker context over SSH | A developer has a Docker CLI and wants to inspect or control the VM engine directly. | Use an explicit context for Docker commands. Bind sources and published ports still belong to the VM. Run multi-step probes inside the VM. |

Use an amd64 Linux host for behavioral gates against the published image architecture. Record the host OS, kernel, and Docker version. Use the existing cap-drop/add list, seccomp profile, and non-root Rex account rather than changing privileges to make a probe pass. Treat Docker engine access as administrative access to the test guest. [Docker daemon access over SSH](https://docs.docker.com/engine/security/protect-access/)

## Provision a secondary VM

1. Install a supported amd64 Ubuntu Server LTS guest. Create a dedicated test operator, install OpenSSH Server, and authorize the operator's public key. Verify the SSH host fingerprint from the VM console before accepting it from a client. Keep the guest recoverable through its hypervisor console.
2. Reserve a stable LAN address or internal DNS name. Allow SSH from the coordinating machine or Rex container's network path and allow test client traffic only to the explicitly published ports for the run. The guest needs outbound access to image and package sources and, for tailnet probes, Tailscale. Keep its management interface and test ports away from public ingress.
3. Install Docker Engine and Buildx from the official Ubuntu instructions. Install Git, Python 3, and an OpenSSH client. Use `sudo docker` for operator commands or grant the dedicated account Docker socket access if it must run the existing smoke script or use a Docker context. A Docker-capable account can control the guest. Keep production shares, secrets, and the Unraid host's Docker socket outside the VM. [Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) · [Docker post-install access](https://docs.docker.com/engine/install/linux-postinstall/)
4. Verify reachability from the actual coordinator. For a coordinator inside the Rex container, run `ssh rex-probe` from that container and confirm the guest fingerprint. Keep the SSH identity in approved operator storage and keep host-key checking enabled. Use a separate key for probing the candidate container's Rex SSH endpoint.
5. Bootstrap a clean guest checkout of the repository with private-repository access as needed. For a committed candidate, fetch the development branch and check out the intended SHA. For uncommitted work, transfer an explicit patch or source archive into a disposable guest checkout and keep the exact diff with the run record. Transfer build inputs only. Keep appdata and credentials separate.

On the guest, verify the engine before the first candidate build:

```sh
uname -m
sudo docker version
sudo docker buildx version
sudo docker run --rm hello-world
```

The optional context is useful for ad hoc inspection from a client with the Docker CLI and guest socket access:

```sh
docker context create rex-probe --docker host=ssh://rex-probe
docker --context rex-probe info
```

Keep the context explicit per command. A remote daemon resolves bind mounts and published ports on the VM. In particular, the existing smoke script prepares mounts with local `sudo` and connects to a published loopback port. Run it on the same machine as its Docker engine. [Docker contexts](https://docs.docker.com/engine/manage-resources/contexts/) · [Existing smoke script](../../scripts/smoke_test.py)

### Boot the test VM on Unraid

#### Cloud image with automated first boot

Use a stock Ubuntu 24.04 LTS amd64 cloud image as the boot disk and a small
NoCloud seed ISO to provision it. On a workstation with Python 3, OpenSSH
tools, and `cloud-localds` (from `cloud-image-utils` on Ubuntu/Debian), run
this from the repository root:

```sh
python3 scripts/prepare_probe_seed.py ~/.ssh/rex-probe.pub rex-probe-seed.iso
```

1. Download `noble-server-cloudimg-amd64.img` and verify it against Canonical's signed checksums. Keep the stock image for rebuilds. Copy it to `/mnt/user/VM-Storage/dev-dockerhost/vdisk1.qcow2` and place the seed at `/mnt/user/VM-Storage/isos/rex-probe-seed.iso`. [Ubuntu cloud images](https://cloud-images.ubuntu.com/noble/current/)
2. On Unraid, expand the writable copy to 40 GiB **before first boot**. You can define the VM before resizing as long as it stays shut off. Resizing first gives cloud-init room to grow the root partition and filesystem before installing Docker.

   ```sh
   disk=/mnt/user/VM-Storage/dev-dockerhost/vdisk1.qcow2
   qemu-img resize -f qcow2 "$disk" 40G
   qemu-img info "$disk"
   ```

3. Confirm the reported virtual size is 40 GiB. Create the VM using the [Custom VM XML](../../unraid/rex-probe-vm.xml), or create an OVMF (UEFI) Linux VM with the existing QCOW2 as its primary vDisk and the seed ISO attached as a CD-ROM. Boot from the vDisk. [Unraid VM disk import](https://docs.unraid.net/unraid-os/using-unraid-to/create-virtual-machines/vm-conversion-and-migration/)
4. Reserve the guest's IP in DHCP. The seed installs `qemu-guest-agent` so Unraid can show the guest IP. For a custom VM definition, include the standard VirtIO guest-agent channel named `org.qemu.guest_agent.0`. Connect with the private key corresponding to the seed's public key after verifying the guest's SSH host key. Then check provisioning, the guest agent, and the engine.

   ```sh
   ssh -i ~/.ssh/rex-probe rexprobe@VM_LAN_ADDRESS
   cloud-init status --wait
   lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS /dev/vda
   df -h /
   systemctl is-active qemu-guest-agent
   docker version
   docker buildx version
   docker run --rm hello-world
   ```

The seed contains the operator's public key. The account uses SSH key login and
can administer this dedicated guest through passwordless sudo and Docker. Once
first boot succeeds, eject the seed. Reuse the VM and Docker build cache between
probe runs, with fresh per-run appdata. Power it off when idle. For a clean
rebuild, use a fresh copy of the stock disk and generate a new seed. Keep
repository credentials, tailnet keys, and dashboard passwords out of the seed.

#### Manual installer fallback

1. Enable hardware virtualization in firmware if needed. In the Unraid WebGUI, enable VMs under **Settings → VM Manager**. Copy the Ubuntu Server amd64 ISO to the `isos` share.
2. In **VMs → Add VM**, select a Linux/Ubuntu template. Name the guest `rex-probe`, select the ISO, use a virtual disk on the VM storage pool, and use the VNC console for installation. Start with 2 vCPUs, 3 GiB RAM, and a 40 GiB thin-provisioned disk if the host has headroom. The project plan records an 8 GB Unraid host, so run builds serially and stop the guest when it is idle. Treat sizing as a starting point and check actual free memory and storage before starting a build. [Unraid VM setup](https://docs.unraid.net/unraid-os/using-unraid-to/create-virtual-machines/vm-setup/) · [Host baseline](../../PLAN.md)
3. Choose the public bridge, usually `br0`, for a wired host where the Rex coordinator and a second LAN client need direct guest access. Reserve the guest IP using its virtual NIC MAC. If isolation or Wi-Fi requires `virbr0`, arrange an approved route or SSH jump path and verify it from the coordinating terminal before relying on it. Use the console for initial setup. A NAT guest may be suitable for outbound-only probes, while the LAN reachability check needs a client route to the published guest port. [Unraid networking for VMs](https://docs.unraid.net/unraid-os/using-unraid-to/create-virtual-machines/overview-and-system-prep/)
4. Boot the ISO, install Ubuntu and OpenSSH, then eject the ISO and boot the virtual disk. Complete the guest provisioning steps. Test SSH from the Rex coordinator and a permitted LAN client. Take a clean VM snapshot or backup if the storage setup supports it, before adding enrollment credentials or probe appdata.
5. Use Docker Engine inside the guest for portable behavior. Use Docker Manager on the actual Unraid host in a separate, disposable container to verify XML import, Add/Edit/Apply, and the WebUI link. The guest does not validate the Unraid template UI.

## Development cycle

From the dev checkout, run the baseline smoke test on the VM with:

```sh
python3 scripts/smoke_test_remote.py rexprobe@VM_LAN_ADDRESS
```

You can pass an SSH alias such as `rex-probe` instead, if it already selects
the correct user and key. The command uses SSH key authentication, uploads
Git-tracked files with their current working-tree contents, and streams the
test's progress. Use `git add -N -- path/to/new-source` to include a new source
file without staging its contents. The VM needs Docker access, Python 3,
passwordless sudo, and an operator account without an existing `~/.ssh/config`
because the smoke harness creates a temporary one. The VM checkout is removed
after the run. Find the JUnit report and diagnostics under
`smoke-results/remote-*/smoke-results/` in the dev checkout, including when the
test fails and the VM remains reachable.

The remote command allows 30 minutes for the Docker build. For a slower cold
build, pass `--build-timeout 3600`. When running `scripts/smoke_test.py` directly
on the VM, pass `--build-timeout 1800` to match the remote command's default.

1. On the selected Docker host, record the source SHA and dirty diff or artifact checksum. Build the candidate and record its image ID.

   ```sh
   git rev-parse HEAD
   docker build --platform linux/amd64 -t rex-unraid:dev-probe .
   docker image inspect --format '{{.Id}}' rex-unraid:dev-probe
   ```

2. For the stock baseline, run `python3 scripts/smoke_test.py` in a disposable checkout on that same host. It builds its own image and archives raw diagnostics locally. Use its launch profile to build the live probe fixture independently. Reuse its four bind destinations, ownership, template capability flags, and repository seccomp profile. Publish SSH to guest loopback for VM-local client checks, or to the explicit guest LAN address for external client checks. Use fresh directories and an isolated container name. Keep live enrollment and account setup in a separate fixture that never uses the smoke script's raw collector. [Smoke launch profile](../../scripts/smoke_test.py#L53)
3. For compatibility experiments, change one variable at a time on disposable candidates. Use separate clean Rex appdata for each enrollment trial. Keep the candidate image and enrollment flags in the run record, with credential values and browser enrollment URLs omitted. Compare against the same unmodified baseline.
4. Keep logs and inspect data that might contain credentials on the test host under operator control. In the shareable probe record, include the image ID, Docker/kernel/Rex versions, test case, expected result, observed result, and pass/fail. Keep enrollment files temporary and read-only to the container. Remove spent keys, test containers, and test devices after the run. Preserve only the disposable state needed for a later persistence check.

### Test or refresh the base image

The runtime uses a digest-pinned Debian package image from GHCR. For changes
to the package recipe, use the in-tree stage on the Docker VM:

```sh
docker build --platform linux/amd64 --target base -t rex-unraid-base:dev .
docker build --platform linux/amd64 --build-arg REX_UNRAID_BASE=base -t rex-unraid:dev-probe .
```

Run both commands with the same Docker builder to reuse the package layer.
For a base refresh, dispatch the [Publish container base workflow](../../.github/workflows/publish-container-base.yml)
on `main`. It publishes the amd64 package stage to
`ghcr.io/jasontfox/rex-unraid-base` and records the digest in its summary.
Update the runtime pin in a PR, then verify that the hosted smoke suite
pulls and tests the new base. Refresh the base for package or Debian
security updates.

## Verification probe matrix

On 2026-11-29, the amd64 Unraid test VM built source `33d504fffd190` from
the published base and passed all three baseline smoke checks. Two fresh
containers using that candidate image (`sha256:af97b3a578af30c187880879a6ce353fa4733864b8107be206c199a43df9ffea`)
also passed the LAN Rex SSH check while browser enrollment was pending.
The runtime trial used `server tailscale on` after core readiness. The startup
trial supplied `server run --tailscale` through a disposable supervisor
override. Both used the existing Docker capabilities and seccomp profile.

Rex `0.1.0-preview.24` (API revision 23) reported `tailscale.state` as
`disabled` before enablement and `needs_login` immediately after both
types of enablement. The startup sample also exposed an `auth_url` field.
No enrollment occurred, and no URL value was retained in this record.

In the first unattended startup trial, Rex returned to `disabled` and
reported that HTTPS certificates were off on the test tailnet. Enable
MagicDNS and HTTPS Certificates in the tailnet DNS settings before
attempting unattended enrollment. Check whether the attempted key was
consumed before reusing it. The runtime key was left unused on that attempt.

With HTTPS certificates enabled, the repeat unattended trials passed for
both startup and post-readiness enablement. Each fresh container used a
separate one-time key supplied through stdin. Both reported `running` and
passed LAN Rex over SSH. After removal and recreation with the same appdata
and no key, both returned to `running`, kept their original `tailscale.dns_name`,
and passed LAN Rex over SSH again. The existing Rex appdata mount contains
`$HOME/.local/state/rex/tsnet/node/tailscaled.state`.

The running-state sample reported `allow_tailnet_members`, `dns_name`,
`https`, `state`, and `tailnet_name`, with `account` present during initial
enrollment. The test compared DNS names locally and did not retain auth
URLs, key values, account names, or device addresses in this record.
A separate browser-enrolled fixture verified owner access and non-owner
denial. The Windows Rex client signed into Tailscale as the owner captured
the marker from the same live terminal block created over LAN SSH. A
different account on the same tailnet reached Rex and received
`server refused the connection: forbidden` for the same request. With
Tailscale disconnected, the hostname did not resolve. That last check
exercised DNS reachability rather than Rex authorization.

Three fresh containers passed runtime failure isolation. An unreadable
key file produced a permission error and left Tailscale `disabled`.
A synthetic invalid key caused an asynchronous rejection and left Tailscale
`disabled`, even though the enable command returned success. Blocking new
IPv4 egress in the disposable container's network namespace also let the
enable command return success. The node stayed in `needs_login` during
the observation window, and the firewall counted 232 rejected packets.
LAN Rex over SSH passed in all three cases. The outage trial covered
enrollment during outbound loss. The behavior of an already-enrolled node
during an outage remains unverified.

The LAN restriction candidate passed on the VM with Rex
`0.1.0-preview.24` and OpenSSH `10.0p2 Debian-7+deb13u4`. Both `sshd -t` and
`sshd -T` passed with `MaxSessions 0` and the existing
`PermitOpen [/run/rex/server.sock]:*` rule. The pinned Rex CLI connected and
ran a terminal command over SSH. Direct shell with and without a PTY, direct
exec, SFTP, unrelated TCP forwarding, and unrelated Unix-socket forwarding
were denied. SFTP was configured in the disposable fixture to verify that
`MaxSessions 0` blocked it. For the Unix-socket case, the client showed a
generic channel-open failure and the server logged a policy denial. A
`PermitOpen any` control reached both benign forwarding fixtures, confirming
they were listening. Disabling StreamLocal forwarding also blocked Rex.
Native app testing remains pending.

The transport implementation candidate built from the working tree over
`33d504fffd190` produced image
`sha256:2efe14b0715787d8cddd234422d078251bea0205fe0335eb310ed1c8b5b4b2dc`.
The VM passed all three baseline smoke cases, including direct SSH exec
denial within the Rex SSH case. Separate opt-in trials on that exact image
verified browser enrollment pending, missing key-file reporting, and
asynchronous rejection of a synthetic key passed from a root-owned
read-only mount. LAN Rex SSH passed in each trial. Docker health history
contained no command output, and the synthetic key was absent from the
container logs.

The dashboard candidate image
`sha256:704e8ba983e54e0913d4dc7afbc556b8d5847459b8a87d0134113d2bd2b5df82`
passed the three baseline cases and the separate trusted HTTPS setup
accessibility check on the VM. A manual lifecycle probe on the same image
created an account, read authenticated diagnostics, and verified that the
certificate and session survived container replacement. Certificate
rotation kept the account session usable after restart. Console reset
revoked the old session. A supplied TLS pair was served successfully,
while a mismatched certificate left the dashboard offline and LAN Rex
usable. All trials used synthetic credentials and disposable appdata.
The operator reported that the disposable rollout checks on the actual
Unraid host passed, including the WebUI shortcut and browser setup.

| Probe | Where | Pass condition |
| --- | --- | --- |
| Baseline and SSH restriction | Local Docker or VM | With both optional features off, the pinned Rex client opens a terminal through the existing socket over SSH. Check the candidate config with `sshd -t` and `sshd -T` against the image's config and then test real shell, exec, SFTP, and unrelated TCP and Unix-socket forwarding separately. |
| Startup versus runtime Tailscale | Local Docker or VM with a disposable tailnet | Compare the pinned `rex server run --tailscale` path with `rex -S /run/rex/server.sock server tailscale on` after readiness, using Rex's supported key file or stdin flags and explicit autostart-off behavior. Use separate one-time untagged keys for each unattended trial. Exercise browser enrollment without a key, pending enrollment, configured unreadable or rejected key, and controlled outbound loss. Check LAN Rex during each trial and record limits and timeouts. |
| Owner and persisted identity | Same host, with two reachable tailnet principals | The owner sees the same live session ID and can attach from both transports. A second principal whose network policy permits access reaches the endpoint and is denied by Rex. Locate the device-state files, remove the spent key, recreate with the same mount, and confirm the device identity is unchanged. Verify disable and re-enable with the retained state. |
| Dashboard and failure isolation | Local Docker or VM, plus a permitted LAN browser | Verify HTTPS trust and hostname matching, local setup, login, persisted sessions, console reset, certificate replacement, sanitized diagnostics, and continued LAN Rex access during dashboard failures. Use synthetic secrets for leak checks. |
| Actual Unraid integration | Target Unraid Docker Manager | Fresh import and existing-container edit both preserve the intended mounts and LAN SSH. The disabled dashboard has no published port or shortcut. The enabled shortcut opens the actual mapped HTTPS address. Test from a permitted client and an excluded network. |

Set deadlines before each run so results are comparable. Use the existing smoke suite's 100-second core-health deadline as the baseline. Record a separate operator deadline for browser enrollment and later reconnect. Compare bounded shutdown to the current configured Docker stop timeout. Return ambiguous or failing access results to the feature design before choosing startup or SSH settings. [Feature design](rex-tailscale.md#detailed-implementation-plan)
