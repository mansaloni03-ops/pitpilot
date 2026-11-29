FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY pitpilot ./pitpilot
RUN pip install --no-cache-dir .
ENV PITPILOT_DATA=/data
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "pitpilot.server:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
