# Recovering kiri-build

On November 18 four failed jobs reached BuildKit bootstrap and received “Kiri is stopped”. Start Kiri on the builder host, then run `docker buildx inspect kiri-build --bootstrap`. Verify the node reports running. A socket permission error means the check must run as a user with access to the Kiri daemon.

Task 1794990203795737631 read the Dockerfile, then failed to resolve docker.io/library/debian:bookworm-slim. Run `docker buildx imagetools inspect docker.io/library/debian:bookworm-slim` to check registry access. Rerun the original build context and Dockerfile with the kiri-build builder. If manifest inspection succeeds but that build still fails, inspect the builder's registry mirror, DNS and proxy configuration.

Keep these five jobs report-only until their original build passes.

In the Sprint 3 workspace, Buildx could read the builder definition. The socket at /run/kiri/docker.sock denied access and registry DNS was unavailable. These checks do not establish the current health of the host builder.

## 2026-12-08 attempt (sandbox workspace)

- `kiri start` + `sudo kiri host-access agent` → engine running (0.3.1, Docker API 1.47), socket `/run/kiri/docker.sock` reachable, `docker context use kiri` OK.
- Registry DNS RESOLVED: `docker buildx imagetools inspect docker.io/library/debian:bookworm-slim` returns the manifest (sha256:e67eeea…). The Nov-18 DNS blocker is gone.
- BLOCKER remaining: EVERY new container fails at start with `mount /var/lib/kiri/containers/<id>/rootfs: Operation not permitted (os error 1)` — hello-world included, so it is not buildkit-specific. This workspace runs inside a sandbox container; the Kiri daemon cannot mount container rootfs from this namespace. Recreating the builder (`docker rm` + `docker buildx create --name kiri-build --driver docker-container --use`) and `kiri engine restart` do not help.
- Conclusion: the build itself must be rerun from a host session with real root (outside this sandbox), where `kiri daemon`/`host-access` grants the mount capability. The runbook above (start Kiri → inspect --bootstrap → imagetools → rerun build context) is unchanged; only the "socket permission" step is now solved.
