# Optional Rex Tailscale access and LAN dashboard

- **Author** — Jason Fox
- **Status** — Implemented
- **Date** — 2026-11-28

## Overview

Give a personal Rex server two ways to reach the same running sessions. On the LAN, Rex clients connect over SSH. Away from the LAN, the operator can connect through Rex's built-in Tailscale listener. Tailscale calls the private network of enrolled devices a tailnet. An independently enabled HTTPS dashboard gives the operator a browser view of service status, errors, and recent diagnostics.

The proposed Docker settings are portable across hosts. The Unraid template will supply host-specific appdata paths, an explicit LAN port binding, and an optional Docker WebUI shortcut. [Concepts brief](../brainstorms/rex-tailscale/concepts_brief.md)

## The Problem

The current deployment serves Rex over SSH on a trusted LAN. The operator needs to reach those same sessions from their own devices while away. They also need a way to tell whether Rex is running, Tailscale is waiting for enrollment, or the remote connection failed. The dashboard should be reachable from the same trusted LAN as Rex-over-SSH and use its own login.

The main dependency is how the pinned Rex build behaves when Tailscale fails. The current supervisor stops OpenSSH if Rex exits, so an enrollment or connectivity failure could remove the LAN recovery path. [Container supervisor](../../container/supervise.py)

## Goals

- Let the Tailscale account that enrolled the device connect to the same live Rex session as a LAN Rex client. Keep both transports usable together. Verify that Rex denies another tailnet account whose network policy permits access to the same endpoint.
- Support unattended enrollment from a mounted one-time key file and browser enrollment when no key file is configured. Verify that recreating the container with the same appdata preserves the enrolled identity after the key is removed.
- Keep core Rex health observable independently of optional services. Verify LAN Rex-over-SSH during pending enrollment, rejected credentials, and a tailnet outage before promising continued access in those cases.
- Give the operator an opt-in, read-only LAN dashboard for status, errors, and bounded recent diagnostics. Serve HTTPS using a persistent self-signed certificate or a supplied certificate and private key.
- Protect the dashboard with one local account created using a one-time setup code from the container logs. Persist the password hash in mounted appdata. Verify that console recovery revokes active browser sessions.
- Support ordinary Docker deployment and Unraid installation or update. Check that opting out requires no new mounts or published ports. Verify that direct SSH shell access is denied while Rex-over-SSH works. Use the Docker or Unraid console for administrative access and recovery.

## Non-Goals

- Shared tailnet access, tagged enrollment, or public access to the dashboard.
- Dashboard controls for Rex sessions or Tailscale enrollment.
- General-purpose SSH shell access to the container outside a Rex session.
- An Unraid-specific runtime, host Tailscale integration, or new infrastructure required for existing deployments.

## Open Questions

- Which Tailscale enrollment and network failures leave the pinned Rex server alive under the shipped Docker settings?
- Which SSH restrictions permit the Rex client transport while denying interactive shells and unrelated commands?

## Critical User Journeys

| Starting state | Operator action | Expected result |
| --- | --- | --- |
| Rex is running with both optional features off. | Connect from a LAN Rex client and start a terminal. | The terminal runs as the existing Rex account. A direct SSH shell or unrelated command is denied. |
| Tailscale is enabled for the first time. | Start with a mounted one-time auth key, or follow the container log's sign-in link when no key is configured. | The owner's Rex client can open the same live session over the tailnet. A second account can reach that endpoint under tailnet policy and is denied by Rex. |
| Rex has enrolled and the one-time key has been removed. | Replace the container using the same appdata. | Rex rejoins as the existing device. LAN Rex-over-SSH and tailnet connections reach the new running instance. |
| The HTTPS dashboard is enabled on the LAN with fresh appdata. | Open the published HTTPS URL directly or from the Unraid shortcut. Verify the presented certificate before submitting the one-time code and new credentials. | The operator sees service status and bounded diagnostics. Subsequent visits use the persisted dashboard account. |
| The operator has forgotten the dashboard password. | Run account recovery from the Docker or Unraid console. | Existing browser sessions are revoked and a fresh setup code is available in the operator log. |

## Technical Plan

```text
LAN Rex client ── SSH ── OpenSSH ── Rex Unix socket ──┐
                                                     ├── One Rex server and session set
Owner's Rex client ── Tailnet HTTPS ── Rex listener ──┘

Rex Unix socket ── status collector ── sanitized snapshot
                                              │ read only
LAN browser ── HTTPS ───────────────────── Dashboard
                                              │
                                      Private dashboard appdata
```

### Rex process and access

Keep the existing foreground Rex process, Unix socket, and persistent Rex state directory. The container supervisor applies optional embedded Tailscale settings and reports enrollment failures separately from core Docker health. For browser enrollment, sign in as the Tailscale account intended to own the Rex device. For unattended enrollment, create a one-time, untagged auth key under that same account. Mount the key file read-only. Pass its contents through the mechanism Rex supports without placing them in command arguments or environment variables. With or without the dashboard, operators use the Docker or Unraid console to run `rex server status` against the existing local socket. The console and container logs provide the sign-in link when enrollment is pending. Report a rejected key with a recovery instruction and show the device address when ready. For later connectivity trouble, check local Rex status and service logs, then confirm the path from a tailnet Rex client. A local ready result alone does not establish remote reachability. Keep enrollment links in operator-only output. The documented tailnet HTTPS address requires MagicDNS, Tailscale's device-name DNS, and HTTPS certificates enabled on the tailnet. [Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access#built-in-tailscale)

The Rex CLI reference documents both startup and runtime enablement over the local socket. The local binary reported the same preview.24 version and commit as the Dockerfile pin. Its `rex server run --help` lists the startup flag, and `rex server tailscale on --help` lists the runtime command's options. The verification runbook records the results under the shipped Docker profile. Compare both in a disposable container under the shipped capabilities and seccomp profile. Startup enablement uses fewer lifecycle steps, but a fatal listener error could stop both transports. Runtime enablement can start after core Rex is ready and report errors separately, but it needs a bounded readiness wait and must run on every opted-in container start. Check rejection, pending enrollment, outbound failure, and identity reuse with the key removed. Keep any post-readiness enrollment call outside the core supervision loop and give it a deadline. If only one path passes the probes, use it. If both pass, bring the results and trade-offs to the author for selection. If neither passes, stop the Tailscale stage for a release decision. The independently enabled dashboard can proceed against LAN Rex. [Rex CLI reference](https://www.superlogical.com/rex/docs/reference/cli#rex-server-tailscale)

Keep public-key authentication and the current Rex socket destination on the LAN SSH listener. Test OpenSSH `MaxSessions 0` with the pinned Rex CLI and intended client apps. OpenSSH documents that this setting permits forwarding while disabling shell, login, and subsystem sessions. If a Rex client requires an SSH command channel, record what it needs and return for a design decision before adopting a different restriction. Verify session denial and forwarding separately. Test the real Rex connection, deny direct shell, exec, and SFTP, and attempt forwarding to separate benign TCP and Unix-socket fixtures. OpenSSH documents `PermitOpen` for TCP destinations, so require a passing unrelated Unix-socket test before treating the existing socket-shaped entry as an exact destination restriction. If the restriction cannot be verified, bring that result back for a design decision. [OpenSSH server configuration](https://man.openbsd.org/sshd_config#MaxSessions)

### Dashboard and state

Run the optional HTTPS dashboard as a separate unprivileged process. An optional, time-bounded collector uses the existing Rex socket and execution identity to read status. The collector only exports the probe timestamp, core status, tailnet state, and the validated tailnet address when ready. Use a bounded set of diagnostic event IDs and fixed operator-facing messages. Omit raw status JSON, process output, auth URLs, auth keys, and setup codes. Only the collector writes the bounded snapshot. The dashboard has read-only access and shows stale or unavailable data explicitly. Its process needs no access to the Rex control socket, Docker socket, or enrollment key.

Validate optional mounts and certificates, run dashboard startup, and collect status outside the core child wait loop. Handle optional startup errors and child exits locally, and report them through a console diagnostic. Bound optional work during shutdown so it cannot consume the grace period needed by Rex and OpenSSH. Keep full operator logs available on the host. Use a separate sanitized diagnostic collection path for optional-feature tests. Keep live enrollment and account setup probes out of CI uploads. Keep the health check's exit status and suppress raw Rex status output so Docker health history cannot capture a sign-in link from the probe. In optional-feature tests, omit raw health history, logs, and inspect output from uploaded artifacts.

Keep the dashboard account and unexpired sessions in a private SQLite database in the durable dashboard mount. Use a salted password hash, secure expiring cookies, and rate limits. Protect initial setup with an expiring one-time code from the operator log and an atomic transition to the configured state. A routine restart or container replacement preserves an unexpired session when the dashboard uses the same appdata and browser host. Console recovery revokes all existing sessions and issues a new setup code. An unreadable or corrupt state store fails closed.

Serve HTTPS using the persisted self-signed certificate or a supplied matching certificate and private key mounted read-only. In either mode, the certificate needs a subject alternative name matching the hostname or IP in the actual browser URL. The console supplies the fingerprint for checking the default certificate. If that hostname or IP changes, replace the supplied certificate or explicitly regenerate the default certificate. Verify the new default fingerprint through the console before entering credentials.

### Docker and Unraid configuration

The image owns the optional service settings and container-side mount contract. The Unraid template keeps its native Tailscale integration off and exposes Rex's embedded feature through the same options ordinary Docker users set. The dashboard gets a separate opt-in and an explicit LAN HTTPS publish rule. Leave the WebUI URL blank in the disabled template. On enablement, configure the HTTPS shortcut with Unraid's host and mapped port placeholders only when they resolve to the selected LAN binding and published port. If the management address and dashboard bind address differ, configure the full HTTPS URL explicitly. Clear the shortcut and remove the port mapping when disabling the dashboard. Where other networks can route to the chosen address, restrict ingress to the intended source network at the deployment boundary. Existing installations can retain their current mounts and LAN Rex port. [Unraid template](../../unraid/my-rex-unraid.xml) · [Unraid Docker Manager source](https://raw.githubusercontent.com/unraid/webgui/master/emhttp/plugins/dynamix.docker.manager/include/DockerClient.php)

## Alternatives Considered

### Host Tailscale daemon or sidecar

A host daemon could reuse an existing Tailscale installation and device identity. A sidecar could give the network service its own lifecycle. The host approach would tie the deployment to host configuration, and either approach would add a service and configuration boundary. The proposed design uses Rex's embedded listener to keep the same Docker configuration portable.

### Tailscale-dependent Docker health

A Tailscale-aware health check would make a remote connectivity failure visible in Docker Manager. It would also report a failed core service during browser enrollment or a tailnet outage even while LAN Rex clients can connect. The proposed design uses the Rex Unix socket for core health and reports Tailscale status and errors separately.

### Raw container logs or direct Rex socket access from the dashboard

Raw logs would give operators more context, and direct socket access would let the dashboard query Rex on demand. Raw logs can contain enrollment links and setup codes. The socket also grants control of Rex sessions. The proposed design gives the dashboard a bounded, filtered feed, with detailed logs available from the operator console.

## Non-Functional Requirements

- **Availability.** Core Docker health continues to check the existing Rex Unix socket. Dashboard failures and tailnet degradation have their own diagnostics. Preserve the supervisor's shutdown grace period and behavior when a core process exits.
- **Access and data.** The embedded node uses owner-only access. The dashboard serves HTTPS on the configured LAN address, requires login for diagnostics, and only reads the data it needs. Operators restrict routed ingress at the deployment boundary. Dashboard authentication protects browser access. Rex terminal users can use passwordless sudo and remain trusted container operators. The dashboard can update its own private account and session database. It cannot write the collector's snapshot. [Container account permissions](../../README.md#enable-the-codex-command-sandbox)
- **Rollout and rollback.** Both features are off unless enabled explicitly. Keep the existing Rex home, SSH host identity, and workspace mappings. Disabling a feature stops its listener while preserving its appdata for re-enablement. Back up appdata before upgrading or rolling back, and keep a previously trusted dashboard certificate available where required.

## Detailed Implementation Plan

### Compatibility gate

Run the [development verification runbook](rex-dev-verification.md) on a developer-controlled amd64 Docker host. Record the pinned Rex version, source SHA, candidate image ID, selected commands, observed device state path, and sanitized results. Use fresh Rex state per enrollment trial. Compare the startup arguments `--tailscale --tailscale-hostname NAME --tailscale-auth-key-file -` with `rex -S /run/rex/server.sock server tailscale on --hostname NAME --auth-key-file -` after readiness. Run as `rexuser` with `REX_AUTOSTART=0`. Supply the mounted key via stdin in those trials and omit the key argument for browser enrollment. Check key errors, outbound loss, same-session attachment, reachable non-owner denial, disable and re-enable, and recreation without the spent key. Confirm the existing persistent mount covers the device state or return to the author for a mount decision.

Keep `sshd -t` and inspect effective settings with `sshd -T -f /etc/ssh/sshd_config.rex`, supplying connection context if Match rules apply. Test Rex attachment and independently verify denial of shell, exec, SFTP, unrelated TCP forwarding, and unrelated Unix-socket forwarding. If the SSH probe fails, keep the current LAN baseline and bring the failure to the author before deciding what can ship. Use the author decision rule in the Technical Plan for both-pass or neither-pass Tailscale results.

### Portable configuration contract

| Setting | Contract |
| --- | --- |
| `REX_TAILSCALE_ENABLED`, `REX_DASHBOARD_ENABLED` | Independent `0` or `1` values. Missing means `0`. Reject other values for the affected feature and report the error without stopping core startup. |
| `REX_TAILSCALE_HOSTNAME` | Defaults to `rex`. Accept one DNS label of 1–63 ASCII letters, digits, and hyphens, beginning and ending with a letter or digit. |
| `REX_TAILSCALE_AUTH_KEY_FILE` | Optional. If set, require `/run/rex-secrets/tailscale.key`, a root-owned regular file mounted read-only with mode `0400`. The supervisor passes the key through stdin if that path passes the probe. An absent setting permits browser sign-in. An invalid or unreadable configured file produces an operator error. |
| `REX_DASHBOARD_HOST` | Required when enabled. Exact DNS hostname or IP used by the browser. Accept a hostname or IP without scheme, path, or port. Use it for certificate identity and request origin checks. |
| Dashboard appdata | Mount `/var/lib/rex-dashboard` read/write, mode `0700`, owner `1001:1001` (dedicated `rexdashboard` account and group). Preserve the existing Rex mounts and `rexuser` identity. |
| Supplied TLS files | Optional read-only mounts at `/run/rex-dashboard-tls/cert.pem` and `/run/rex-dashboard-tls/key.pem`. Require both files together and restrict private-key access to the dashboard identity and host operator. Validate the pair and its name before binding. |
| HTTPS port | Listen on container TCP `8443` only when enabled. Publish explicitly as `HOST_LAN_IP:HOST_PORT:8443/tcp` in Unraid Extra Parameters, or the equivalent Docker option. Keep the disabled template's URL blank and port unpublished. |
| Console commands | As an operator, run `docker exec CONTAINER python3 /usr/local/lib/rex-unraid/dashboard.py COMMAND` with `reset-account`, `certificate-fingerprint`, or `rotate-certificate`. In the Unraid container console, run the Python command directly. Rotation applies to the generated certificate and requires a dashboard restart to load the new pair. |

### Dashboard interfaces and limits

- Serve `GET/POST /setup` while setup is pending, `GET/POST /login` after account creation, authenticated `GET /` for status, and authenticated `POST /logout`. Protect state-changing forms with expiring CSRF tokens tied to the browser session or pre-login cookie and require the form origin to match the validated HTTPS request authority, including the published port. Send a secure, HTTP-only, same-site session cookie. Use an eight-hour absolute session lifetime and disable browser caching of sensitive responses.
- In SQLite, use a singleton account record, a singleton setup record, and session token digests with expiry times. Hash passwords using the standard library's scrypt with a random salt and stored work parameters. Use a durable initialization marker and fail closed if initialized state is missing or corrupt. Store only the setup code digest with a 15-minute expiry. Consume the code and create the account in one transaction. Reset deletes all sessions and creates fresh setup state in one transaction. Serialize initialization and explicit reset. Let the operator request a fresh code through console reset if the first code expires.
- Cap form bodies at 8 KiB and use a five-second request timeout, at most eight concurrent requests, and a bounded login and setup rate limit of five failures per minute per source plus a global limit of 30 per minute. Escape rendered text. Use Python's standard library for SQLite and TLS and verify OpenSSL availability for self-signed generation. Ask before adding a major dependency.
- Keep the TLS pair private in appdata. Validate the certificate's subject alternative name and matching key before use. Publish a validated generated pair together, retain the previous pair if rotation fails, and report the new fingerprint after successful replacement. A configured TLS error leaves the dashboard unavailable and core services running.
- Publish a read-only snapshot at `/run/rex-dashboard/status.json` using atomic replacement by its collector. Use a root-owned directory with group read/search for the dashboard and a root-owned snapshot with group read permission. The dashboard never authenticates to Rex or writes the snapshot. The JSON fields are `observed_at`, `rex_state`, `tailscale_state`, optional `tailnet_url`, and `events`. Map the pinned build's status only after recording a sanitized fixture. Poll every five seconds with a two-second deadline, mark data stale after 15 seconds, and limit events to 20 allowlisted identifiers and the whole file to 8 KiB. Render fixed messages from the identifiers. A missing or corrupt snapshot shows diagnostics as unavailable.

### Files and release checks

| Delivery stage | Files and changes | Verification |
| --- | --- | --- |
| Embedded Tailscale and LAN SSH | Update [`container/supervise.py`](../../container/supervise.py) for opt-in flags, bounded optional work, console status, and key handling. Update [`container/sshd_config`](../../container/sshd_config) only after the SSH gate passes. Update [`Dockerfile`](../../Dockerfile) to preserve the core health exit status while suppressing raw status output before any image can emit enrollment links into Docker health history. Update [`scripts/smoke_test.py`](../../scripts/smoke_test.py) for repeatable Rex SSH checks while keeping its three JUnit case names. Update [`unraid/my-rex-unraid.xml`](../../unraid/my-rex-unraid.xml) and [`README.md`](../../README.md) with the Tailscale options, explicit LAN binding, and replace the Windows direct SSH check with a Rex client check. | Run the developer probe matrix and `python3 scripts/smoke_test.py`. Confirm the retained identity and exact SSH access boundary. Record Unraid fresh-import and update evidence for the transport stage. |
| Dashboard | Add `container/dashboard.py`. Update the Dockerfile for the dashboard account, package, and TLS tooling. Update the supervisor for the dashboard process and bounded collector. Update the Unraid template with optional dashboard paths and a documented HTTPS shortcut using the actual LAN host and port. Update the README for setup, recovery, certificate rotation, and Docker and Unraid deployment. Add `scripts/test_dashboard.py` for unit tests and `scripts/smoke_dashboard.py` for an enabled-dashboard launch. Update [`.github/workflows/container-image.yml`](../../.github/workflows/container-image.yml) to run both dashboard checks before archiving or publishing. | Run `python3 -m unittest discover -s scripts -p test_dashboard.py` and `python3 scripts/smoke_dashboard.py --image IMAGE_ID`. The latter must use the exact built image, publish HTTPS to runner loopback, and verify setup or login availability and denial of unauthenticated diagnostics. Check actual Unraid bindings and the shortcut on a disposable deployment. Verify persistence, certificate rotation, reset, and failure isolation with the developer fixture. |

Run unit tests with temporary SQLite state and synthetic credentials. Cover setup expiry and replay, wrong passwords, CSRF, throttling, session expiry and revocation, corrupt state, and diagnostic filtering. The same-image dashboard smoke check runs as a separate release-gating step and preserves the existing three JUnit cases. Its fixture uses synthetic inputs and collects only fixed, sanitized results. Test secret markers across CI stdout, JUnit, archived diagnostics, and PR excerpts. Keep raw optional logs, inspect and health history, live enrollment, and VM access outside CI.

Before merging each stage, record the candidate SHA, image ID, and sanitized test results. Verify the published version and digest for the merged release. Use the exact tested local reference for a disposable Unraid probe and the published versioned GHCR reference and digest for rollout. Dashboard delivery can proceed against LAN Rex if the Tailscale gate alone fails.

### Settled decisions

Enable embedded Tailscale after core Rex is ready. Both enrollment paths worked on the Docker VM. The approved post-readiness path retained LAN Rex access through unreadable and rejected key trials and an outbound failure during enrollment. [Probe results](rex-dev-verification.md#verification-probe-matrix)

SQLite stores the dashboard account and session digests. An unexpired browser session survives restart or replacement with the same appdata and browser host. Console reset revokes prior sessions immediately.

### Implementation prerequisites

Record the Docker-host compatibility results and any resulting author decisions for Tailscale startup, device-state storage, and SSH restrictions before changing those paths. Capture a sanitized pinned-build status fixture before mapping live Rex fields. Test the Unraid template on the target WebGUI before rollout.

*Drafted with EGM*
