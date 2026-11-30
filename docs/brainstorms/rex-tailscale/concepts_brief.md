# Optional Rex Tailscale access and LAN dashboard

**Author** — Jason Fox
**Date** — 2026-11-28

## Overview

Let the existing personal Rex server join a tailnet as its own device. Keep Rex-over-SSH available on the LAN so either transport reaches the same Rex sessions. Use the Unraid container console or Docker console for administrative shell access and recovery. Add an independently enabled HTTPS dashboard for operators who need to see status and recent diagnostics from the Unraid Docker menu. The container uses portable settings and mounts. The Unraid template supplies their host paths, port binding, and WebUI shortcut.

## Analysis

### Built-in Tailscale

Enable Rex's embedded listener explicitly. Keep its owner-only default and use an untagged device enrolled by the Tailscale account that should connect. Use a read-only mounted one-time key file for unattended enrollment. When no key is configured, direct the operator to the browser sign-in link in the container logs. Treat a configured but unreadable or rejected key as an actionable error. Document how to remove the key after enrollment and how to re-enroll when needed. Confirm where the pinned Rex build stores the device identity and verify that it survives recreation with the current home mount. MagicDNS and HTTPS certificates are prerequisites for the documented endpoint. [Rex remote access](https://www.superlogical.com/rex/docs/linux/remote-access#built-in-tailscale)

The supervisor currently stops the container when Rex exits. Before choosing startup flags or runtime enablement, test the pinned version under the shipped Docker profile. Check pending enrollment, a rejected key, and an unavailable tailnet. Prefer a path that keeps the existing Unix socket and LAN Rex-over-SSH usable while optional connectivity is degraded. If the embedded listener can terminate Rex, establish the release behavior from those results. Docker health should continue to measure core Rex readiness. [Container supervisor](../../../container/supervise.py)

### LAN dashboard

Provide a single read-only page with core Rex status, tailnet state, the device address when ready, actionable errors, and a bounded view of recent service diagnostics. Show when data is stale. Use a narrow status and diagnostics feed so the HTTPS process can run without direct access to the Rex control socket, Docker socket, or enrollment key. Keep setup codes, enrollment links, secrets, and terminal content out of dashboard responses and CI artifacts. The operator's container logs remain the place to look when the dashboard cannot start.

The first visitor creates a local username and password using a short-lived, one-time code from the container logs. Consume the code and establish the account atomically. Store a salted password hash in a private, durable appdata mount. Handle missing or corrupt state explicitly so an I/O error cannot reopen registration. Use protected, expiring browser sessions, limit setup and login attempts, and let an operator run a console recovery command that revokes sessions and issues a fresh code. This account protects browser access. Existing Rex shell users have passwordless sudo inside the container and remain trusted operators. [Container account permissions](../../../README.md)

Serve HTTPS directly. Generate and persist a self-signed certificate for the configured LAN name or IP by default. Document how to verify its fingerprint using the console before trusting it. Accept a user-supplied certificate and matching key through read-only mounts. A bad certificate configuration should make the dashboard unavailable with a clear console error while core Rex stays available.

The Unraid WebUI shortcut opens the container's published HTTPS endpoint directly. Bind it explicitly to the selected LAN address and use the deployment firewall to restrict source networks where routing permits access from elsewhere. Test the actual WebUI shortcut and effective bindings on Unraid, including access from a permitted LAN client and rejection from an excluded network. [Unraid Docker Manager source](https://raw.githubusercontent.com/unraid/webgui/master/emhttp/plugins/dynamix.docker.manager/include/DockerClient.php)

## Goals vs. Non-Goals

- **In scope.** Portable, opt-in embedded Tailscale with durable enrollment and parallel LAN Rex-over-SSH. Optional local dashboard over HTTPS with one account and console recovery. Unraid template and setup documentation for both features.
- **Out of scope.** Shared tailnet access, tagged enrollment, public dashboard access, dashboard control of Rex sessions or enrollment, direct SSH shell access outside a Rex session, and new required mounts or network listeners for existing deployments.

## Alternatives Weighed

- **Use the host's Tailscale daemon or a sidecar.** Rex already has an embedded listener. An extra daemon would add another configuration and lifecycle boundary, and a host-specific integration would reduce portability.
- **Make Docker health depend on Tailscale.** Pending enrollment or a tailnet outage would mark a working LAN server unhealthy.
- **Expose full container logs or give the dashboard direct socket access.** Logs include sensitive operator messages, and Rex's control socket carries session authority beyond what the dashboard needs.

## Key Decisions & Staging for Next Steps

1. **Prove the embedded listener first.** Exercise both enrollment paths, check owner access and denial for another tailnet user, and attach to a live session from both LAN Rex-over-SSH and the tailnet. Check missing and rejected credentials, outbound failure, restart with the key removed, and disable and re-enable with persisted state. Run the existing smoke suite with both features off.
2. **Verify the Unraid configuration.** Check fresh installation and editing an existing template. Keep the current LAN SSH binding for Rex and verify the SSH configuration permits the Rex transport while denying direct shell access. Verify console access, effective network bindings, and filesystem permissions on the target host.
3. **Deliver the dashboard independently.** Verify setup races and code replay, persisted credentials and TLS identity, custom certificate failures, session revocation after reset, and bounded diagnostics that omit test secrets. Confirm dashboard startup failure leaves local Rex and LAN Rex-over-SSH available. Keep the implementation small and seek confirmation before adding a major dependency.
