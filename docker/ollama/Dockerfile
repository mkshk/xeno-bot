ARG OLLAMA_VERSION=latest
FROM ollama/ollama:${OLLAMA_VERSION}

# Fast model loads under WSL2: see llama-server-wrapper.sh.
RUN mv /usr/lib/ollama/llama-server /usr/lib/ollama/llama-server.real
COPY docker/ollama/llama-server-wrapper.sh /usr/lib/ollama/llama-server
RUN chmod 0755 /usr/lib/ollama/llama-server
