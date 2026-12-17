# Production image of the Next.js frontend (output: "standalone").
# Built on the Hetzner host by docker-compose.prod.yml / scripts/deploy.sh.

FROM node:24-slim AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

FROM node:24-slim AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
# The /api rewrite destination in next.config.mjs is fixed at build time.
ARG API_INTERNAL_URL=http://api:8000
ENV API_INTERNAL_URL=$API_INTERNAL_URL
# Pages without dynamic data (/contact, /privacy, /impressum, /researchers,
# the root layout's metadata) are prerendered here, so the variables they read
# must exist at build time, not only in the container: without CONTACT_EMAIL
# the built /contact has no email line. Keep in sync with the frontend's
# build args in docker-compose.prod.yml (tests/test_frontend_build_env.py).
ARG CONTACT_EMAIL=""
ARG SITE_URL=""
ARG GOOGLE_SITE_VERIFICATION=""
ARG BING_SITE_VERIFICATION=""
# Inlined into the client bundle (src/components/PageViewCounter.tsx).
ARG NEXT_PUBLIC_STATS_ENDPOINT=""
ENV CONTACT_EMAIL=$CONTACT_EMAIL \
    SITE_URL=$SITE_URL \
    GOOGLE_SITE_VERIFICATION=$GOOGLE_SITE_VERIFICATION \
    BING_SITE_VERIFICATION=$BING_SITE_VERIFICATION \
    NEXT_PUBLIC_STATS_ENDPOINT=$NEXT_PUBLIC_STATS_ENDPOINT
# Keeps `next build` inside the 4 GB host's spare memory.
ENV NODE_OPTIONS=--max-old-space-size=1536
COPY --from=deps /app/node_modules ./node_modules
COPY . .
# public/ may be absent from git (no static files; the share image is a route).
RUN mkdir -p public
RUN npm run build

FROM node:24-slim
ARG APP_REVISION=unknown
LABEL org.opencontainers.image.revision=$APP_REVISION
WORKDIR /app

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0

RUN groupadd --system appgroup && useradd --system --gid appgroup appuser

# --chown instead of a later `chown -R`, which would copy every file into a
# second layer. ISR writes nothing to disk (isrFlushToDisk: false), but the
# server still needs to own .next for its cache directory.
COPY --from=builder --chown=appuser:appgroup /app/.next/standalone ./
COPY --from=builder --chown=appuser:appgroup /app/.next/static ./.next/static
COPY --from=builder --chown=appuser:appgroup /app/public ./public
COPY --chown=appuser:appgroup docker-entrypoint.sh ./

USER appuser
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD node -e "fetch('http://127.0.0.1:3000/robots.txt').then(r=>process.exit(r.ok?0:1),()=>process.exit(1))"

ENTRYPOINT ["sh", "./docker-entrypoint.sh"]
CMD ["node", "server.js"]
