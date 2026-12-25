# Prebuilt environment for the resumable upstream RH witness runner.
# Contains: elan + Lean v4.38.0-rc2, Mathlib and Tau Ceti library caches,
# upstream source at a pinned SHA, and the x-lean witness runner.
# Deliberately contains NO upstream project (.olean) files under src/ —
# every Lib/New/Main olean must be compiled from source inside a chunk run.

FROM ubuntu:24.04

ARG UPSTREAM_REF=cd181234705059a5719c24808d66945e79a23cab
ARG XLEAN_REF=feat/x-lean-node
ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git python3 libsqlite3-0 xz-utils \
    && rm -rf /var/lib/apt/lists/*

RUN curl -sSfL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh \
      -o /tmp/elan-init.sh \
    && sh /tmp/elan-init.sh -y --default-toolchain none \
    && ~/.elan/bin/elan toolchain install leanprover/lean4:v4.38.0-rc2 \
    && ~/.elan/bin/elan default leanprover/lean4:v4.38.0-rc2 \
    && rm -f /tmp/elan-init.sh

ENV HOME=/root
ENV ELAN_HOME=/root/.elan
ENV PATH=/root/.elan/bin:$PATH
ENV UPSTREAM_HOME=/opt/rh-witness/upstream
ENV XLEAN_HOME=/opt/rh-witness/x-lean
ENV XLEAN_MCP=http://127.0.0.1:9092/mcp
ENV XLEAN_WORK=/opt/rh-witness/state/work
ENV XLEAN_STORE=/opt/rh-witness/state/store
ENV XLEAN_ARTIFACTS=/opt/rh-witness/state/artifacts
ENV XLEAN_LEDGER=/opt/rh-witness/state/ledger.db
ENV RH_STATE=/opt/rh-witness/state/rh-state.json

RUN mkdir -p /opt/rh-witness/state/{work,store,artifacts}

RUN git clone --depth 1 https://github.com/gibsunas/lemon-x-files.git "$XLEAN_HOME" \
    && git -C "$XLEAN_HOME" fetch --depth 1 origin "$XLEAN_REF" \
    && git -C "$XLEAN_HOME" checkout FETCH_HEAD

RUN git clone --filter=blob:none https://github.com/leanprover-community/riemann-hypothesis.git "$UPSTREAM_HOME" \
    && git -C "$UPSTREAM_HOME" fetch --depth 1 origin "$UPSTREAM_REF" \
    && git -C "$UPSTREAM_HOME" checkout FETCH_HEAD

# Library caches only. `lake exe cache get` (which restores upstream's unverified
# project oleans) is deliberately never called.
WORKDIR "$UPSTREAM_HOME"
RUN lake exe mathlib/cache get \
    && (test -f scripts/tauceti-cache-get.py && python3 scripts/tauceti-cache-get.py || true) \
    && rm -rf .lake/build

COPY scripts/ /opt/rh-witness/scripts/
WORKDIR /opt/rh-witness
