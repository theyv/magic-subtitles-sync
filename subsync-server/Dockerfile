# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
FROM python:3.12-slim-bookworm
WORKDIR /app
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends openssl libgomp1 && rm -rf /var/lib/apt/lists/*
COPY subsync-server/requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt && \
    pip download --no-cache-dir --no-deps --only-binary=:all: silero-vad==6.3 && \
    python -c "import zipfile,glob; z=zipfile.ZipFile(glob.glob('silero_vad-6.3-*.whl')[0]); open('vad.onnx','wb').write(z.read('silero_vad/data/silero_vad_16k_op15.onnx')); z.extractall('notices',[n for n in z.namelist() if 'LICENSE' in n])" && \
    echo '59892301a48e373121ff29ef512598b4e5ff7ebba1a461e05d490fb3c21b354b  vad.onnx' | sha256sum -c - && \
    rm *.whl
RUN install -d -o 10001 -g 10001 -m 0700 /state && \
    for file in server.pem server.key token; do ln -s /state/identity/$file .; done
COPY subsync-server/LICENSE subsync-server/*.py ./
USER 10001:10001
CMD ["python", "provision.py"]
