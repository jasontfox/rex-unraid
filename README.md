# Rex on Unraid

Run a personal Rex server and Codex CLI in a Debian 13 container on Unraid 7.4.1. The image targets `linux/amd64`. The Intel Core i3-10105 supports the SSE4.2 instructions required by Rex. The client connects over SSH on the trusted LAN. Choose stable or preview Rex. Each build verifies the Linux archive against its published SHA-256 and checks the installed version. `rexuser` uses zsh and has passwordless sudo inside the container. Homebrew starts at `7.0.16` on a persistent mount and installs Codex as a cask. [Rex requirements](https://www.superlogical.com/rex/docs/linux/installation#system-requirements) · [Intel CPU specifications](https://www.intel.com/content/www/us/en/products/sku/201894/intel-core-i310105-processor-6m-cache-up-to-4-40-ghz/specifications.html) · [Homebrew release](https://github.com/Homebrew/brew/releases/tag/7.0.16)

## Build or load the image

If you already have the local build archive from `dist/`, use it for the transfer below. A fresh checkout contains the build files and the seccomp profile. Build and export an image to generate the archive.

From a full Git checkout with Docker BuildKit and Python 3, build both current releases locally. Use `--channel stable` or `--channel preview` to build just one.

```sh
python3 scripts/build_images.py build --channel both
docker run --rm --entrypoint rex rex-unraid:latest version
docker run --rm --entrypoint rex rex-unraid:latest-preview version
```

The builder creates local aliases after the selected builds succeed. To repeat a specific pair, run `python3 scripts/build_images.py resolve --output dist-pins.json` and pass `--manifest dist-pins.json` to `build`. A saved `release.json` in the repository root is reused by default. A direct Dockerfile build uses the checked-in stable pin.

For an off-host build, save a private archive and its checksum.

```sh
mkdir -p dist
archive=rex-unraid-stable.tar.gz
docker image save rex-unraid:stable |
  gzip -1 > "dist/$archive"
(cd dist && sha256sum "$archive" > "$archive.sha256")
```

Copy the archive, its `.sha256` file, `container/codex-seccomp.json`, and `unraid/my-rex-unraid.xml` to a folder on an existing Unraid share. For example, `\\<unraid-host>\downloads\rex-install` over SMB is `/mnt/user/downloads/rex-install` in the Unraid terminal. Substitute your share name for `downloads`.

```sh
cd /mnt/user/downloads/rex-install
archive=rex-unraid-stable.tar.gz
sha256sum -c "$archive.sha256" && docker image load -i "$archive"
```

### Build and publish with GitHub Actions

Open pull requests against `main` and wait for the full **Container image**
workflow before merging so the same-repository PR report can post.
The [Container image workflow](.github/workflows/container-image.yml)
builds both amd64 images, starts disposable containers, and verifies each Rex release
over SSH as `rexuser`, including the Homebrew Codex install and sandbox.
It also runs dashboard unit tests and checks HTTPS
startup on each tested image. The final **Report PR smoke tests**
job updates the comment on an open same-repository PR, including on test
failure. Matching manual runs update the same comment.
From a branch other than `main`, run the same hosted suite without local
Docker:

```sh
./scripts/ci
```

The command needs Python 3.8 or newer, Git, and GitHub CLI 2.87.0 or
newer signed in to GitHub.com with access to the repository. It checks the branch on
`origin` and asks before pushing a new branch or local commits. The run
tests the committed SHA. Follow progress in the terminal and find JUnit
and diagnostics under `dist/smoke-<run-id>-<attempt>-*/`.

### Choose a release channel

**Migration from 0.2.7 and earlier** — `:latest` previously delivered preview. It now follows stable. To stay on preview, set the Unraid **Repository** field to `ghcr.io/jasontfox/rex-unraid:latest-preview` after that tag is verified. Until then, pin the current digest. The 0.2.7 rollback reference is `ghcr.io/jasontfox/rex-unraid@sha256:369994c9c8c39feced210a7ec64b5b57242e2e8aa10e3556982579b2abdb78d5`. Existing local tags and pinned images stay put. Back up stopped appdata before switching versions.

| Channel | Moving tags | Example fixed tags from a merge |
| --- | --- | --- |
| Stable | `:latest`, `:stable` | `:0.2.8`, `:0.2.8-stable` |
| Preview | `:latest-preview`, `:preview` | `:0.2.8-preview` |

At 06:17 UTC each night, Actions compares both Linux amd64 releases with GHCR. If either advances, both images are built and tested. An unchanged pair skips the build. To check without publishing, select **Run workflow** on main and enable **Compare Linux releases with GHCR without building or publishing**. Other manual runs test both images without publishing.

Each successful merge and nightly release gets two permanent tags of the form `<container-version>-<channel>-<run-id>.<attempt>`. The fixed merge tags stay on their original digests. Use a permanent tag or digest from the Actions summary to pin a particular nightly build.

Only a verified merged PR on current main can supply code for publication. Both images must pass before either is promoted. A missing or inconsistent pair, a version downgrade or a changed checksum for an existing version stops automation. Check the workflow logs and compare the upstream metadata before retrying.

If promotion fails, inspect the previous digest mappings in the run summary. The workflow attempts to restore previous moving tags. If interrupted, verify all four against the last successful pair and restore any mismatches by digest before resuming. For a first rollout, some tags may have no predecessor. Retry the failed publish job with its original tested artifact. Never overwrite a fixed tag with a different build. For a deployed rollback restore the matching stopped-appdata backup and image together.

Configure `main` branch protection to require a pull request and the **Build image** check, including for administrators. Private repositories need a GitHub plan with branch protection. [GitHub branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)

Image versions use SemVer for this container project. The [VERSION](VERSION) file starts at `0.1.0`. Each first-parent commit after that version change increments the patch number, so a squash merge or merge commit advances it by one. A rebase merge or an unpublished commit can leave gaps. To start a new minor or major release, change `VERSION` in the PR to a version above the current one, such as `0.2.0`. Each published image uses its SemVer tag and includes the Git commit SHA in its OCI metadata. The run summary shows the image reference.

The workflow uses GitHub’s temporary Actions token to publish to `ghcr.io/jasontfox/rex-unraid`. GitHub defaults new container packages to private. Keep this package private. [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)

To use a published build, copy its image reference from the run summary, pull it in the Unraid terminal, and paste the same reference into the template’s **Repository** field. Use a GitHub personal access token **(classic)** with `read:packages` when Docker asks for the password. [GitHub Container Registry authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#authenticating-to-the-container-registry)

```sh
image='ghcr.io/jasontfox/rex-unraid:stable'
docker login ghcr.io --username jasontfox
docker pull "$image"
```

## Prepare appdata on Unraid

Run in the Unraid terminal. Set the source file to a text file with one SSH **public** key per line. On a client with app-managed SSH keys, export its public key and add it to this list.

```sh
appdata=/mnt/user/appdata/rex
public_keys=/path/to/client-public-keys

install -d -m 0750 -o root -g root "$appdata"
install -d -m 0700 -o 1000 -g 100 "$appdata/home"
install -d -m 0750 -o 1000 -g 100 "$appdata/brew"
install -d -m 0700 -o root -g root "$appdata/ssh"
install -d -m 0755 -o root -g root "$appdata/auth"
install -m 0644 -o root -g root "$public_keys" "$appdata/auth/authorized_keys"
```

The container initializes its SSH host key and Rex machine ID in `appdata/rex/ssh`. Keep this directory and the home directory private. The home contains Rex configuration and saved state, along with Codex settings and login after you authenticate.

## Configure Unraid Docker Manager

### Install with the local template

The [Unraid template](unraid/my-rex-unraid.xml) fills in the image tag, Bridge network, appdata paths, and Codex sandbox options for a new installation. For an existing `rex` container, use **Docker → Edit** and follow the [upgrade instructions](#update-and-roll-back).

Load the image and prepare appdata and authorized keys first. In the Unraid terminal, run these commands from the folder where you copied the files.

```sh
install -m 0644 -o root -g root codex-seccomp.json /mnt/user/appdata/rex/codex-seccomp.json
mkdir -p /boot/config/plugins/dockerMan/templates-user
cp my-rex-unraid.xml /boot/config/plugins/dockerMan/templates-user/
```

1. Open **Docker → Add Container** and select **rex-unraid** under **User templates**.
2. In **Advanced View → Extra Parameters**, replace `127.0.0.1` in the existing publish rule with your Unraid LAN IPv4 address. Keep the IP in the rule, and change `2222` there if you need another host port. The template starts with a loopback binding so it requires an explicit change for LAN access.
3. Set **Workspace** to your chosen share path if you want one. Its default access mode is read-only. Edit the mapping to choose read/write for a workspace you intend to modify.
4. Click **Apply** and follow the [connection checks](#connect-and-check-the-deployment).

The template appears in Docker Manager’s local template menu and uses the preloaded image tag. [Unraid user template storage](https://docs.unraid.net/community-applications/) · [Unraid template picker source](https://github.com/unraid/webgui/blob/master/emhttp/plugins/dynamix.docker.manager/include/CreateDocker.php#L941)

### Configure manually

In **Docker → Add Container**, use the following settings. Use **Advanced View** for Extra Parameters. Replace `192.168.1.10` with your Unraid LAN IPv4 address. Use an unused TCP port if `2222` is taken.

| Field | Value |
| --- | --- |
| Name | `rex` |
| Repository | `rex-unraid:stable` |
| Network Type | Bridge |
| Privileged | Off |
| Tailscale | Off |
| Extra Parameters | `--publish 192.168.1.10:2222:22/tcp --stop-timeout 25` |

Add these entries as **Path** mappings. Use the publish rule in Extra Parameters for SSH. An additional Port entry can expose SSH on other interfaces.

| Host path | Container path | Access |
| --- | --- | --- |
| `/mnt/user/appdata/rex/home` | `/home/rexuser` | Read/write |
| `/mnt/user/appdata/rex/brew` | `/home/linuxbrew` | Read/write |
| `/mnt/user/appdata/rex/ssh` | `/var/lib/rex-ssh` | Read/write |
| `/mnt/user/appdata/rex/auth` | `/run/rex-auth` | Read-only |
| `/mnt/user/<share-or-subfolder>` | `/workspace` | Optional. Use read/write for an editable workspace or read-only to browse. |

For a writable workspace, give UID `1000` or GID `100` the required access on the chosen share or subfolder. The container uses that identity and leaves share ownership to Unraid. You can start a session in `/workspace` with `rex -S "$rex_url" new --cwd /workspace`, or run `cd /workspace` from a Rex terminal. If you skip the mount, use the persistent home for files you want to keep. [Unraid Docker path mappings](https://docs.unraid.net/unraid-os/using-unraid-to/run-docker-containers/managing-and-customizing-containers/) · [Rex session options](https://www.superlogical.com/rex/docs/reference/cli)

If you are using the terminal to create the container, this is the equivalent launch. Add the optional workspace mount before the image tag, for example `--mount type=bind,src=/mnt/user/my-project,dst=/workspace`.

```sh
docker run -d --name rex --network bridge --stop-timeout 25 \
  --publish 192.168.1.10:2222:22/tcp \
  --mount type=bind,src=/mnt/user/appdata/rex/home,dst=/home/rexuser \
  --mount type=bind,src=/mnt/user/appdata/rex/brew,dst=/home/linuxbrew \
  --mount type=bind,src=/mnt/user/appdata/rex/ssh,dst=/var/lib/rex-ssh \
  --mount type=bind,src=/mnt/user/appdata/rex/auth,dst=/run/rex-auth,readonly \
  rex-unraid:stable
```

## Enable the Codex command sandbox

Codex uses Bubblewrap to sandbox commands on Linux. Docker’s default seccomp profile blocked nested namespaces in the local test. The supplied [profile](container/codex-seccomp.json) lets Bubblewrap run under a restricted Docker profile. It is based on OpenAI’s published profile with two additions for OpenSSH’s pre-authentication chroot and PAM audit socket. The listed capabilities cover startup, SSH privilege separation, child shutdown, and package installation. [Codex sandbox](https://developers.openai.com/codex/concepts/sandboxing) · [Upstream profile](https://github.com/openai/codex-security/blob/23c37b9c98815f3360160e7ad57fdd649f8ac704/docker/codex-security-seccomp.json) · [Docker seccomp configuration](https://docs.docker.com/engine/security/seccomp/)

Install `container/codex-seccomp.json` at `/mnt/user/appdata/rex/codex-seccomp.json` on Unraid as a root-owned file. The local template includes the flags below. For a manual setup, append them to **Extra Parameters** or add them before the image tag in the CLI command.

```text
--security-opt seccomp=/mnt/user/appdata/rex/codex-seccomp.json --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER --cap-add KILL --cap-add NET_BIND_SERVICE --cap-add SETGID --cap-add SETUID --cap-add SYS_CHROOT --cap-add AUDIT_WRITE
```

Keep **Privileged** off. From a Rex terminal, run `codex sandbox -- /bin/true` to confirm the profile works on your host before relying on Codex for tool calls.

When upgrading from the initial image, remove `--security-opt no-new-privileges=true` from the container’s Extra Parameters. That flag prevents the setuid transition sudo needs. Any authorized SSH key holder can use sudo to become root inside this container.

## Connect and check the deployment

Enter `ssh://rexuser@192.168.1.10:2222/run/rex/server.sock` in **Add Remote Host** on each Rex client. Check the SSH fingerprint shown by the client against the one in `docker logs rex`. Then open a terminal and run `id` and `rex version`. Check `codex --version` once the [Homebrew install](#use-codex) finishes. [Rex remote hosts over SSH](https://www.superlogical.com/rex/docs/linux/remote-access#ssh)

```sh
# From Unraid
docker inspect -f '{{.State.Health.Status}} {{json .HostConfig.PortBindings}}' rex
docker inspect -f '{{range .Mounts}}{{println .Source .Destination .RW}}{{end}}' rex

# From a LAN client with the Rex CLI and the authorized key
rex_url=ssh://rexuser@192.168.1.10:2222/run/rex/server.sock
rex -S "$rex_url" ls
```

Check that Docker publishes SSH only to the specified IPv4 address and lists the intended mounts. Confirm an unauthorized key fails and an excluded network cannot reach port `2222`. A destination IP binding does not filter clients by source. If other VLANs or VPNs can route to that IP, use your network firewall to limit access to the trusted LAN. Keep WAN ingress closed. Once the real clients work, enable **Auto-Start** in Unraid if desired. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/) · [Unraid startup controls](https://docs.unraid.net/unraid-os/using-unraid-to/run-docker-containers/managing-and-customizing-containers/#advanced-container-startup)

### Use a named SSH key on Windows

Add a host alias in `%USERPROFILE%\.ssh\config`. The example uses the key named `id_rex_unraid_windows`, the container account `rexuser`, and the example Unraid address and port. [Windows OpenSSH client configuration](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh-server-configuration)

```sshconfig
Host rex-unraid
    HostName 192.168.1.10
    User rexuser
    Port 2222
    IdentityFile ~/.ssh/id_rex_unraid_windows
    IdentitiesOnly yes
```

Add the contents of `id_rex_unraid_windows.pub` as a line in `/mnt/user/appdata/rex/auth/authorized_keys`. Keep the private key on Windows. Check the fingerprint and test your key with the Rex client. If the key has a passphrase, load it into your running Windows SSH agent with `ssh-add "$HOME\.ssh\id_rex_unraid_windows"`. Use `ssh://rexuser@rex-unraid:2222/run/rex/server.sock` in Rex and adjust the URL’s port if you changed the host port. [Rex SSH address syntax](https://www.superlogical.com/rex/docs/linux/remote-access#ssh)

### Enable direct SSH for remote IDEs

In Unraid, open **Docker → rex → Edit → Advanced View** and set
**Direct SSH for remote IDEs** to `1`. On a saved template without that field,
add a variable named `REX_SSH_SHELL_ENABLED` with value `1`. With plain
Docker, pass `--env REX_SSH_SHELL_ENABLED=1` when creating the container.

Use the same LAN SSH address, `rexuser` account, and authorized key that Rex
uses. For example, add this to your client OpenSSH configuration:

```sshconfig
Host rex-ide
    HostName 192.168.1.10
    Port 2222
    User rexuser
    IdentityFile ~/.ssh/id_rex_unraid
    IdentitiesOnly yes
```

Check with `ssh rex-ide`, then select `rex-ide` in VS Code **Remote-SSH: Connect
to Host** or enter `ssh rex-ide` in Zed **Remote Projects → Connect New Server**.
Open a project directory inside the container, such as a subdirectory of
`/workspace`. Give the workspace mount write access if the editor will save
files there.

This mode enables SSH shells, exec, SFTP, and forwarding to TCP ports on the
container's loopback addresses. Use VS Code's default TCP transport for its
remote server. Authorized SSH users run as `rexuser`, which has passwordless
sudo inside the container. Set the variable to `0` for the default Rex-only
SSH mode. [VS Code Remote-SSH](https://code.visualstudio.com/docs/remote/ssh) · [Zed Remote Development](https://zed.dev/docs/remote-development)

## Use Codex

When the Codex path in the Brew prefix is vacant at container startup, the container attempts `brew install --cask codex` in the background as `rexuser`. Installation needs outbound HTTPS to Homebrew and GitHub Releases. Rex and SSH can be ready while installation is still in progress. On Unraid, use `docker logs rex` to see the install result. If the install failed, retry from a Rex terminal with `brew install --cask codex`. For an installed cask with a broken link, run `brew reinstall --cask codex`. Move any conflicting file out of the way before retrying.

Homebrew resolves the cask version when you install or upgrade it. Use `brew upgrade --cask codex` to update the installed version. The Brew mount preserves Codex across restarts and replacements. In scripts that used `/usr/local/bin/codex`, use `codex` with the Brew prefix on `PATH` or `/home/linuxbrew/.linuxbrew/bin/codex`. [Homebrew Codex cask](https://formulae.brew.sh/cask/codex)

From a Rex terminal, change to your repository and run `codex`. For browserless sign-in, enable device code login in your ChatGPT security settings and run `codex login --device-auth`. Open the displayed URL on another device and enter the code. Codex uses outbound HTTPS. Login and configuration persist in the container home. [Codex authentication](https://developers.openai.com/codex/auth)

## Shell and package installation

New Rex terminals start in zsh. Put `.zshenv`, `.zprofile`, and `.zshrc` in the persistent Rex home at `/home/rexuser`. Zsh loads them according to its login and interactive startup rules. To load `.zshrc` for a command launched with the Rex CLI, use `rex run --interactive -- <command>`. [Zsh startup files](https://zsh.sourceforge.io/Doc/Release/Files.html) · [Rex CLI](https://www.superlogical.com/rex/docs/reference/cli)

Run `brew install <formula>` as `rexuser`. The first start seeds Homebrew at `/home/linuxbrew/.linuxbrew`. Later starts reuse the existing installation, including formulae, casks, and taps. Keep the Brew mount attached when replacing the container and include it in appdata backups. Use `brew update` and `brew upgrade` to manage that installation. [Homebrew on Linux](https://docs.brew.sh/Homebrew-on-Linux)

Use `sudo apt-get update` and `sudo apt-get install <package>` for Debian packages. Packages installed this way live in the container’s writable layer and are lost when it is recreated. Add Debian packages you need in every replacement to the Dockerfile.

### Go tools

The image includes Go 1.27.4. Both `go` and `gofmt` are available system-wide through `/usr/local/bin`. Run `go install <module>@<version>` as `rexuser` to install a personal tool. By default it goes in `$HOME/go/bin`, which Rex zsh sessions add to `PATH` and which persists with the home mount.

For a tool shared across users inside the running container, use `sudo env GOBIN=/usr/local/bin go install <module>@<version>`. Shared tools installed this way live in the container’s writable layer. Add tools required on every deployment to the image build. [Go installation](https://go.dev/doc/install)

## Update and roll back

Stop the container and back up its appdata before changing versions. Save the old image archive outside Docker’s image storage. For the first upgrade to the Homebrew image, create the `brew` appdata directory, add its mapping to `/home/linuxbrew`, and remove the old `no-new-privileges=true` option if present. Load the new tag and apply it through **Docker → Edit**. A rollback uses the old tag, deployment settings, and corresponding appdata backup. A restart ends running shell processes. For changes to stop timing, verify a WebGUI stop with an active Rex session since Unraid applies its own Docker stop timeout. [Unraid shutdown timeouts](https://docs.unraid.net/unraid-os/troubleshooting/common-issues/unclean-shutdowns/#configuring-shutdown-timeouts)

When upgrading from an image that bundled Codex, keep both the Brew and home mappings. The first boot on the new image reuses any executable Codex in the Brew prefix or attempts the cask install if the path is vacant. The home mapping carries over your Codex login and settings.

### Prepare a new Rex server release

Nightly builds use the two feeds directly. To refresh the checked-in fallback for direct Docker builds, use the stable channel from a POSIX checkout.

```sh
python3 scripts/prepare_rex_update.py --latest --channel stable
git diff -- Dockerfile
```

The helper validates the archive and updates the Dockerfile pin and expected
version together. It serializes writes from other helper invocations with an
advisory lock. Finish manual Dockerfile edits before running it.
Build and smoke-test the candidate, then compare the
output of `rex version` inside that image with the requested version and
commit. Before publishing a new Rex version, verify upgrade and rollback
with disposable appdata on the Docker VM. Use the existing pull request
workflow to publish the tested image. [Dev verification runbook](docs/designs/rex-dev-verification.md)

Schedule the restart when running terminal programs can end. A graceful stop
stores the session layouts for restore. Record the previous image digest and
back up its appdata before applying the new image. To roll back, use that
image and its corresponding pre-upgrade appdata backup.
[Rex upgrade behavior](https://www.superlogical.com/rex/docs/linux/upgrading)

## Optional embedded Tailscale

Enable **Embedded Rex Tailscale** by setting `REX_TAILSCALE_ENABLED=1` in
Unraid or Docker. Set `REX_TAILSCALE_HOSTNAME` to a single DNS label if you
want a device name other than `rex`. Leave Unraid's separate Tailscale
integration off for this container. The embedded listener uses the existing
Rex appdata and requires MagicDNS and HTTPS Certificates on the tailnet.
[Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access#built-in-tailscale)

For unattended first enrollment, create a one-time, untagged Tailscale auth
key under the intended owner's account. Store it in a root-owned file with
mode `0400`. Add these options to Unraid **Extra Parameters** or to
`docker run` before the image name, replacing the example source path:

```sh
--mount type=bind,src=/mnt/user/appdata/rex/secrets/tailscale.key,dst=/run/rex-secrets/tailscale.key,readonly \
--env REX_TAILSCALE_AUTH_KEY_FILE=/run/rex-secrets/tailscale.key
```

For browser enrollment, omit both key options. Open the Unraid container
console or use `docker exec rex` with the following command to see status and
retrieve the sign-in link when prompted:

```sh
rex -S /run/rex/server.sock --autostart=false server status
```

After successful enrollment, remove the spent key and both key options.
Rex reuses its identity from its persistent home while Tailscale is enabled.
Connect as the enrolling account using the device's HTTPS tailnet address.
The supervisor retries transient startup failures and restarts a listener
that has stopped. Retries back off from two seconds to one minute. A browser
sign-in stays pending until you complete it. If Rex reports invalid or expired
credentials, retries stop. Correct the key configuration and restart the
container, or re-enroll the device through browser sign-in.
Set `REX_TAILSCALE_ENABLED=0` to stop the embedded listener while retaining
its device state.

LAN Rex over SSH remains available during tailnet setup and failures.
Use the Docker or Unraid console for administrative access. To enable direct
SSH for an IDE, see [Enable direct SSH for remote IDEs](#enable-direct-ssh-for-remote-ides).

## Optional HTTPS dashboard

The dashboard has its own local account and works whether embedded Tailscale
is enabled or disabled. Leave the dashboard disabled for installations that
do not need a WebUI.

Sign in to see Tailscale startup failures under **Diagnostics**. If the
container or dashboard fails before it can serve status, open the container
log in Unraid or run `docker logs rex` on the Docker host.

1. Prepare a persistent directory on the Docker host.

   ```sh
   sudo install -d -m 0700 -o 1001 -g 1001 /mnt/user/appdata/rex/dashboard
   ```

2. In Unraid, set **HTTPS dashboard** to `1`, set **Dashboard hostname or IP**
   to the name or address used by the browser, and map **Dashboard appdata**
   to that directory. In Docker, use the following options before the image
   name. Replace the example IP with the host's LAN IP.

   ```sh
   --env REX_DASHBOARD_ENABLED=1 \
   --env REX_DASHBOARD_HOST=192.168.1.10 \
   --mount type=bind,src=/mnt/user/appdata/rex/dashboard,dst=/var/lib/rex-dashboard \
   --publish 192.168.1.10:8443:8443/tcp
   ```

   In Unraid, add the explicit `--publish` rule to **Extra Parameters** and
   set the **WebUI** URL to `https://192.168.1.10:8443/` using the actual LAN
   address and published host port. Limit ingress to the intended LAN at
   the deployment boundary.
3. Verify the self-signed certificate fingerprint before trusting it in
   your client. Read the initial setup code from the container's operator
   logs, then open the URL and create your local username and password.
   The code expires after 15 minutes.

   ```sh
   docker exec --user rexdashboard rex python3 /usr/local/lib/rex-unraid/dashboard.py certificate-fingerprint
   ```

   From an Unraid container console, run the command as the dashboard user:

   ```sh
   setpriv --reuid=rexdashboard --regid=rexdashboard --clear-groups \
     python3 /usr/local/lib/rex-unraid/dashboard.py certificate-fingerprint
   ```

For a supplied certificate, mount the certificate chain and matching
unencrypted private key read-only at `/run/rex-dashboard-tls/cert.pem` and
`/run/rex-dashboard-tls/key.pem`. Make the files readable to UID 1001.
Use `root:1001` with mode `0440` or `1001:1001` with mode `0400` for the
private key. Its certificate must
include the configured browser hostname or IP as a subject alternative name.
Restart the container after replacing the pair.

To recover a lost password or issue a fresh setup code, use
`reset-account` in place of `certificate-fingerprint` in the console
command above. Reset revokes all sessions. To replace a generated
certificate, use `rotate-certificate`, restart the container, and verify
the new fingerprint before trusting it. Retain the dashboard appdata
directory across restarts to keep the account and its unexpired sessions.

To turn the dashboard off, set `REX_DASHBOARD_ENABLED=0`, remove the
HTTPS publish rule, and clear the Unraid WebUI URL.
