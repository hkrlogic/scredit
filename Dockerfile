FROM python:3.12-slim

# A normal user, so the process is not root inside the container.
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app
COPY server.py /app/server.py
COPY static /app/static
RUN mkdir -p /app/data && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080
CMD ["python", "-u", "server.py"]
