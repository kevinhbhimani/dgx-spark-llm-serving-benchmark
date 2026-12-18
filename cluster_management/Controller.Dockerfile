# syntax=docker/dockerfile:1
FROM --platform=$BUILDPLATFORM python:3.12-slim AS wheelhouse
WORKDIR /build
COPY controller-versions.txt controller_wheel_lock.py ./
RUN python -m pip --isolated --disable-pip-version-check download \
    --platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 \
    --platform manylinux2014_aarch64 --platform linux_aarch64 \
    --python-version 3.12 --implementation cp --abi cp312 --abi abi3 --abi none \
    --only-binary=:all: --dest /export/wheels --requirement controller-versions.txt \
    && python controller_wheel_lock.py controller-versions.txt /export/wheels /export/controller-requirements.lock

FROM wheelhouse AS verified
RUN --network=none python -m pip --isolated --disable-pip-version-check install \
    --dry-run --ignore-installed --only-binary=:all: \
    --platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 \
    --platform manylinux2014_aarch64 --platform linux_aarch64 \
    --python-version 3.12 --implementation cp --abi cp312 --abi abi3 --abi none \
    --no-index --find-links /export/wheels --require-hashes \
    --requirement /export/controller-requirements.lock

FROM scratch
COPY --from=verified /export/ /
