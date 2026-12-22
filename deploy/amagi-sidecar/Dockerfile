FROM node:24-bookworm-slim
WORKDIR /srv
COPY package.json ./
RUN npm install --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force
COPY server.mjs ./
USER node
CMD ["node", "server.mjs"]
