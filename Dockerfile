FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY eave_fx.py looks.yaml ./

# Unbuffered logs; the engine needs no root.
ENV PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 eavefx && mkdir /data && chown eavefx /data
USER eavefx
# Stars, pick counts and recent holiday nights (state.json).
VOLUME /data

EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('FX_HTTP_PORT', '8787') + '/healthz', timeout=4)"
CMD ["python", "/app/eave_fx.py"]
