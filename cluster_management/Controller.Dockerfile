# syntax=docker/dockerfile:1
FROM python:3.12-slim AS wheelhouse
WORKDIR /build
COPY controller-versions.txt controller_wheel_lock.py ./
RUN python -m pip --isolated --disable-pip-version-check download \
    --only-binary=:all: --dest /export/wheels --requirement controller-versions.txt \
    && python controller_wheel_lock.py controller-versions.txt /export/wheels /export/controller-requirements.lock

FROM wheelhouse AS verified
RUN --network=none python -m venv /verify \
    && /verify/bin/python -m pip --isolated --disable-pip-version-check install \
       --no-index --find-links /export/wheels --require-hashes \
       --requirement /export/controller-requirements.lock \
    && /verify/bin/python -m pip --isolated --disable-pip-version-check check \
    && /verify/bin/ansible-playbook --version

FROM scratch
COPY --from=verified /export/ /
