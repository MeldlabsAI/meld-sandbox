#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$ROOT/.firecracker}
ARCH=$(uname -m)
mkdir -p "$OUT/bin" "$OUT/assets" "$OUT/build"

command -v cargo >/dev/null || { echo 'cargo is required' >&2; exit 1; }
command -v docker >/dev/null || { echo 'docker is required' >&2; exit 1; }
command -v mkfs.ext4 >/dev/null || { echo 'e2fsprogs (mkfs.ext4) is required' >&2; exit 1; }

# Host runner binary.
cargo build --manifest-path "$ROOT/rust/Cargo.toml" --release -p meld-sandbox-runner
cp "$ROOT/rust/target/release/meld-sandbox-runner" "$OUT/bin/"
# Guest init and toolbox are fully static so they run in any customer image (glibc, musl,
# distroless). An explicit --target keeps crt-static away from build scripts and proc macros.
GUEST_TARGET=${GUEST_TARGET:-x86_64-unknown-linux-gnu}
RUSTFLAGS="-C target-feature=+crt-static" cargo build --manifest-path "$ROOT/rust/Cargo.toml" \
  --release --target "$GUEST_TARGET" -p meld-sandbox-init -p meld-sandbox-toolbox
mkdir -p "$OUT/bin/guest"
for bin in meld-sandbox-init meld-sandbox-toolbox; do
  cp "$ROOT/rust/target/$GUEST_TARGET/release/$bin" "$OUT/bin/guest/$bin"
  cp "$ROOT/rust/target/$GUEST_TARGET/release/$bin" "$OUT/bin/$bin"
done

FC_VERSION=${FC_VERSION:-v1.17.0}
if [[ ! -x "$OUT/bin/firecracker" || ! -x "$OUT/bin/jailer" ]]; then
  curl -fL "https://github.com/firecracker-microvm/firecracker/releases/download/$FC_VERSION/firecracker-$FC_VERSION-$ARCH.tgz" -o "$OUT/build/firecracker.tgz"
  tar -xzf "$OUT/build/firecracker.tgz" -C "$OUT/build"
  cp "$OUT/build/release-$FC_VERSION-$ARCH/firecracker-$FC_VERSION-$ARCH" "$OUT/bin/firecracker"
  cp "$OUT/build/release-$FC_VERSION-$ARCH/jailer-$FC_VERSION-$ARCH" "$OUT/bin/jailer"
  chmod +x "$OUT/bin/firecracker" "$OUT/bin/jailer"
fi

# Official Firecracker CI kernel with virtio, ext4 and vsock enabled.
KERNEL_VERSION=${KERNEL_VERSION:-6.1.128}
KERNEL_URL=${KERNEL_URL:-https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.12/x86_64/vmlinux-$KERNEL_VERSION}
if [[ ! -s "$OUT/assets/vmlinux" ]]; then curl -fL "$KERNEL_URL" -o "$OUT/assets/vmlinux"; fi

ROOTDIR="$OUT/build/rootfs"
rm -rf "$ROOTDIR"; mkdir -p "$ROOTDIR"
cat >"$OUT/build/Dockerfile.guest" <<'DOCKER'
FROM ubuntu:22.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends iproute2 ca-certificates git curl bash python3 python3-venv nodejs npm build-essential && rm -rf /var/lib/apt/lists/*
DOCKER
GUEST_IMAGE=${GUEST_IMAGE:-meld-sandbox-guest:22.04}
docker build -q -f "$OUT/build/Dockerfile.guest" -t "$GUEST_IMAGE" "$OUT/build" >/dev/null
cid=$(docker create "$GUEST_IMAGE")
trap 'docker rm -f "$cid" >/dev/null 2>&1 || true' EXIT
# Device nodes are mounted by meld-sandbox-init, so they are excluded from the exported image.
docker export "$cid" | tar -xf - -C "$ROOTDIR" --exclude='./dev/*' --no-same-owner
mkdir -p "$ROOTDIR/dev" "$ROOTDIR/proc" "$ROOTDIR/sys" "$ROOTDIR/run" "$ROOTDIR/tmp" "$ROOTDIR/root" "$ROOTDIR/etc/meld-sandbox" "$ROOTDIR/usr/local/bin"
cp "$OUT/bin/meld-sandbox-toolbox" "$ROOTDIR/usr/local/bin/"
cp "$OUT/bin/meld-sandbox-init" "$ROOTDIR/usr/local/bin/"
ln -sf /usr/local/bin/meld-sandbox-init "$ROOTDIR/sbin/meld-sandbox-init"
echo '{"hostname":"meld-sandbox","env":{}}' > "$ROOTDIR/etc/meld-sandbox/config.json"
SIZE_GIB=${ROOTFS_SIZE_GIB:-2}
truncate -s "${SIZE_GIB}G" "$OUT/assets/rootfs.ext4"
mkfs.ext4 -q -F -d "$ROOTDIR" -L meld-sandbox-root "$OUT/assets/rootfs.ext4"
echo "Assets ready: $OUT"
ls -lh "$OUT/bin/firecracker" "$OUT/bin/meld-sandbox-"* "$OUT/assets/"*
