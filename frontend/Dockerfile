# syntax=docker/dockerfile:1
# Production image for the Next.js app, built as standalone output (see
# node_modules/next/dist/docs/app/api-reference/config/next-config-js/output.md).

FROM node:24-slim AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci


FROM node:24-slim AS build
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

# The /api rewrite's destination is fixed by `next build`, so the API's address is a
# build argument, not a runtime setting.
ARG API_URL=http://api:8000
ENV API_URL=$API_URL \
    NEXT_TELEMETRY_DISABLED=1

# public/ holds no tracked files, so a fresh clone may not have it.
RUN mkdir -p public && npm run build


FROM node:24-slim
WORKDIR /app

ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000

# server.js serves public/ and .next/static only when they are copied next to it.
# The tree stays root-owned, so the server cannot rewrite its own code; it may write
# only to its cache directory.
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
COPY --from=build /app/public ./public
RUN mkdir -p .next/cache && chown node:node .next/cache

USER node
EXPOSE 3000
CMD ["node", "server.js"]
