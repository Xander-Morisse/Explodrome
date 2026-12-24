FROM python:3.13-slim

WORKDIR /app
COPY pyproject.toml ./
COPY placeholder_name_proxy ./placeholder_name_proxy
RUN pip install --no-cache-dir .

# Any user may write here, so that "user:" can be changed in docker-compose.yml.
RUN mkdir -m 777 /songs

USER 1000:1000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '4544') + '/placeholder-name/health', timeout=4)"]
CMD ["python", "-m", "placeholder_name_proxy"]
