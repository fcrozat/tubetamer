FROM registry.opensuse.org/opensuse/tumbleweed:latest

WORKDIR /app

# Tumbleweed packages Python by version; keep the image on Python 3.14.
RUN zypper --non-interactive install --no-recommends \
        python314 python314-pip ffmpeg curl unzip util-linux \
    && zypper clean -a \
    && python3.14 -m venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Install runtime deps: ffmpeg, Deno (JS runtime for yt-dlp).
# Deno is pinned so a rebuild of the same commit ships the same runtime; bump by hand.
ARG DENO_VERSION=v2.9.10
RUN set -eu; \
    case "$(uname -m)" in \
        x86_64) DENO_ARCH="x86_64-unknown-linux-gnu" ;; \
        aarch64|arm64) DENO_ARCH="aarch64-unknown-linux-gnu" ;; \
        *) DENO_ARCH="" ;; \
    esac; \
    if [ -n "$DENO_ARCH" ]; then \
        curl -fsSL "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-${DENO_ARCH}.zip" -o /tmp/deno.zip \
        && unzip -o /tmp/deno.zip -d /usr/local/bin/ \
        && chmod +x /usr/local/bin/deno \
        && rm /tmp/deno.zip \
        && deno --version; \
    else \
        echo "WARNING: No deno binary for $(uname -m) — yt-dlp may have limited format support"; \
    fi; \
    useradd -r -m -s /bin/false appuser; \
    mkdir -p /app/db /app/db/videos /app/db/logs; \
    chown -R appuser:appuser /app

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["sh", "-c", "if [ -f /app/config.yaml ]; then exec python main.py -c /app/config.yaml; else exec python main.py; fi"]
