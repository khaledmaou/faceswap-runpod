# ── RunPod FaceSwap Worker ────────────────────────────────────────────────────
# Build : docker build -f Dockerfile.runpod -t <dockerhub_user>/faceswap-runpod:latest .
# Push  : docker push <dockerhub_user>/faceswap-runpod:latest
# RunPod: crée un endpoint Serverless avec cette image + env vars ci-dessous
#
# Env vars à configurer dans l'endpoint RunPod :
#   TELEGRAM_BOT_TOKEN   — token du bot Telegram
#   GOOGLE_TOKEN_B64     — token OAuth2 Drive en base64

FROM nvidia/cuda:11.8.0-cudnn8-runtime-ubuntu20.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONIOENCODING=utf-8 \
    PYTHONUTF8=1 \
    TZ=UTC

# ── Dépendances système ───────────────────────────────────────────────────────
RUN apt-get update && apt-get install -y \
    python3.10 python3-pip python3-dev \
    git ffmpeg wget curl \
    libgl1-mesa-glx libglib2.0-0 libsm6 libxext6 libxrender-dev \
    python3-tk tk-dev \
    && rm -rf /var/lib/apt/lists/*

RUN ln -sf python3.10 /usr/bin/python3 && ln -sf python3 /usr/bin/python

# ── Cloner roop ───────────────────────────────────────────────────────────────
RUN git clone https://github.com/FurkanGozukara/rop_fixed /roop
RUN git clone https://github.com/FurkanGozukara/BasicSR /roop/BasicSR

# ── Installer dépendances roop ────────────────────────────────────────────────
RUN grep -vE '^basicsr|^gfpgan|^realesrgan|^facexlib' /roop/a.txt > /tmp/req_furkan.txt && \
    pip install -r /tmp/req_furkan.txt --quiet

# ── Patcher BasicSR (retire cuda-toolkit de setup_requires) ──────────────────
RUN python3 -c "\
import re, pathlib; \
p = pathlib.Path('/roop/BasicSR/setup.py'); \
c = p.read_text(); \
c = re.sub(r'setup_requires\s*=\s*\[.*?\]', 'setup_requires=[]', c, flags=re.DOTALL); \
p.write_text(c); \
print('BasicSR patched')"

RUN pip install /roop/BasicSR --no-build-isolation --quiet

# ── Installer GFPGAN + onnxruntime-gpu ───────────────────────────────────────
RUN pip install gfpgan facexlib realesrgan lmdb pyyaml future addict yapf \
    onnxruntime-gpu --quiet

# ── Patcher opennsfw2 (cv2.destroyAllWindows crash headless) ─────────────────
RUN python3 -c "\
import importlib.util; \
spec = importlib.util.find_spec('opennsfw2._inference'); \
f = open(spec.origin); lines = f.readlines(); f.close(); \
out = open(spec.origin, 'w'); \
[out.write('#'+l if 'cv2.destroyAllWindows()' in l else l) for l in lines]; \
out.close(); \
print('opennsfw2 patched')"

# ── Installer dépendances Python bot ─────────────────────────────────────────
RUN pip install \
    runpod \
    requests \
    Pillow \
    opencv-python-headless \
    numpy \
    google-api-python-client==2.147.0 \
    google-auth==2.49.1 \
    google-auth-httplib2==0.2.0 \
    --quiet

# ── Copier le handler ─────────────────────────────────────────────────────────
WORKDIR /app
COPY runpod_handler.py .

# ── Démarrage ─────────────────────────────────────────────────────────────────
CMD ["python3", "-u", "runpod_handler.py"]
