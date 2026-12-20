# Playwright's official image ships Chromium + all required OS libraries.
# Pin to the same Playwright version as requirements.txt (1.60.0).
FROM mcr.microsoft.com/playwright/python:v1.60.0-noble

WORKDIR /app

# Install Python dependencies first (better layer caching).
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The base image already has browsers, but re-run to guarantee the
# chromium build matching this Playwright version is present.
RUN playwright install chromium

# Run as an unprivileged user, not root. The UID/GID is fixed (10001) so the
# ownership of bind-mounted state directories on a VM is predictable: see
# docs/SECURITY.md "Non-root container" for the one-time chown a host needs.
# Chromium already runs with --no-sandbox (utils/browser_security.py), so the
# switch does not change browser behaviour. Browsers in /ms-playwright and the
# pip packages are installed above as root and stay world-readable.
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --gid "${APP_GID}" bd \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home --shell /usr/sbin/nologin bd

# Copy the rest of the application, owned by that user (COPY --chown avoids the
# duplicate image layer a recursive chown would add). The runtime state
# directories are created here so a container started WITHOUT a volume is also
# writable; bind-mounted ones take their ownership from the host.
COPY --chown=bd:bd . .
RUN mkdir -p data failed_saves logs output pending_proposals \
    && chown bd:bd data failed_saves logs output pending_proposals

# The web service's start script. Set the bit here rather than trusting the
# host's mode bits to survive git/zip transport: a lost +x surfaces as
# "not found" / "permission denied" at deploy time, not at build time.
RUN chmod +x dashboard/start.sh

USER bd

# Default command = the dashboard WORKER (queue consumer, no schedule of its
# own). It must never be `python main.py`: bare main.py is the always-on
# scheduler that fires a full discovery run on boot and every 6 hours. That
# default caused the 2026-09-21 Render incident (and the earlier Railway one
# in README §"This system runs locally"). A Render/Railway service created by
# hand without a Start Command runs this CMD.
#   web service : dashboard/start.sh  (uvicorn dashboard.app:app on $PORT)
#   worker      : python -m dashboard.worker            (this default)
#   discovery   : python main.py --once                  (systemd/cron only)
CMD ["python", "-m", "dashboard.worker"]
