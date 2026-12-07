# Recovering kiri-build

On November 18 four failed jobs reached BuildKit bootstrap and received “Kiri is stopped”. Start Kiri on the builder host, then run `docker buildx inspect kiri-build --bootstrap`. Verify the node reports running. A socket permission error means the check must run as a user with access to the Kiri daemon.

Task 1794990203795737631 read the Dockerfile, then failed to resolve docker.io/library/debian:bookworm-slim. Run `docker buildx imagetools inspect docker.io/library/debian:bookworm-slim` to check registry access. Rerun the original build context and Dockerfile with the kiri-build builder. If manifest inspection succeeds but that build still fails, inspect the builder's registry mirror, DNS and proxy configuration.

Keep these five jobs report-only until their original build passes.

In the Sprint 3 workspace, Buildx could read the builder definition. The socket at /run/kiri/docker.sock denied access and registry DNS was unavailable. These checks do not establish the current health of the host builder.
