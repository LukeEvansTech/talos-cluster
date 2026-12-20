FROM rust:1.100.1-bookworm@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d AS source
WORKDIR /src
# v0.20.5. Pin the archive as well as the revision so an unexpected source change fails the build.
ADD --checksum=sha256:8ced2975c92e7d3a030309b2f752678ae5544c8982d504c8a5434e14b064052c \
    https://codeload.github.com/scanopy/scanopy/tar.gz/61a096892e0f33b6b3c9a59f4db6f9ef39c60ade /tmp/scanopy.tar.gz
COPY response-limit.patch Dockerfile /recipe/
RUN tar -xzf /tmp/scanopy.tar.gz --strip-components=1 \
    && git apply --unidiff-zero --whitespace=error /recipe/response-limit.patch \
    && tar -czf /tmp/scanopy-source.tar.gz -C / src recipe
WORKDIR /src/backend
ENV RUSTUP_TOOLCHAIN=1.90.0 CARGO_BUILD_JOBS=3

FROM source AS test
RUN cargo test --locked --lib endpoint_body_tests > /tmp/test-results \
    && cat /tmp/test-results \
    && grep -F '4 passed; 0 failed' /tmp/test-results

FROM source AS build
# Keep the release link within the hosted runner's memory budget.
ENV CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
RUN cargo build --locked --release --bin daemon

FROM ghcr.io/scanopy/scanopy/daemon:v0.20.5@sha256:319cd4e3340bfe64b803ec5f2a06a728e403f318d970121d28eabe5d78a35a4f
LABEL org.opencontainers.image.source="https://github.com/LukeEvansTech/talos-cluster" \
      org.opencontainers.image.description="Scanopy v0.20.5 with bounded HTTP response handling"
COPY --from=build /src/backend/target/release/daemon /usr/local/bin/scanopy-daemon
COPY --from=build /tmp/scanopy-source.tar.gz /usr/share/doc/scanopy/

# ARP and ICMP need raw sockets. Keep that capability on the daemon alone.
ENV HOME=/home/scanopy
RUN install -d -m 0700 -o 65532 -g 65532 "$HOME" \
    && setcap cap_net_raw=ep /usr/local/bin/scanopy-daemon
USER 65532:65532
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["curl", "-fsS", "http://localhost:60073/api/health"]
