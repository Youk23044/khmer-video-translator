# Khmer Video Translator - server image.
# Ships ffmpeg, a compiled whisper.cpp CLI and the base whisper model, so the
# whole pipeline (audio -> whisper -> translate -> edge-tts -> mix -> mux) runs
# on a plain Linux box: Render, Railway, Fly.io, a VPS, Hugging Face Spaces.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=7860 \
    NO_BROWSER=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates curl git cmake build-essential \
 && rm -rf /var/lib/apt/lists/*

# whisper.cpp CLI, built once at image build time. whisper-cli is one of the
# "examples", so WHISPER_BUILD_EXAMPLES has to stay ON or the target is missing.
RUN git clone --depth 1 https://github.com/ggml-org/whisper.cpp /tmp/w \
 && cmake -S /tmp/w -B /tmp/w/build -DCMAKE_BUILD_TYPE=Release \
      -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_TESTS=OFF \
      -DWHISPER_BUILD_SERVER=OFF \
 && cmake --build /tmp/w/build -j"$(nproc)" --target whisper-cli \
 && install -m 755 /tmp/w/build/bin/whisper-cli /usr/local/bin/whisper-cli \
 && rm -rf /tmp/w

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Base whisper model (~148 MB) baked in so the first job is not a cold download.
# This is the mirror that answers without a token; ggml-org/whisper.cpp returns 401.
RUN mkdir -p models jobs cache static \
 && curl -fsSL -o models/ggml-base.bin \
      https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin

EXPOSE 7860

CMD ["python", "app.py"]
