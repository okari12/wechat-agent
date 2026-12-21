FROM python:3.11-slim-bookworm
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV HOME=/tmp TMPDIR=/tmp MPLCONFIGDIR=/tmp/matplotlib MPLBACKEND=Agg \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
COPY requirements.txt /opt/requirements.txt
RUN apt-get update && apt-get install -y --no-install-recommends fonts-wqy-zenhei fontconfig \
    && rm -rf /var/lib/apt/lists/*
RUN python -m pip install --disable-pip-version-check --no-compile --no-cache-dir --only-binary=:all: -i "$PIP_INDEX_URL" -r /opt/requirements.txt \
    && ln -s "$(python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" /usr/local/bin/ffmpeg \
    && ffmpeg -version >/dev/null && fc-match 'WenQuanYi Zen Hei' | grep -qi wqy \
    && mkdir -p /work/in /work/out
COPY --chmod=0444 worker.py /opt/worker.py
USER 65532:65532
WORKDIR /work
ENTRYPOINT ["python","-I","-B","/opt/worker.py"]
