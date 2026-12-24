FROM node:22-slim
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 API_ORIGIN=http://api:8000
COPY package*.json ./
RUN npm ci
COPY next.config.mjs .
COPY app app
RUN npm run build
CMD ["npm","start"]
