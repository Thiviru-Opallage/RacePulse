FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/home/racepulse
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home racepulse \
    && mkdir -p /state/data /state/models /state/prefect /state/mlflow \
    && chown -R racepulse:racepulse /state

COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['pipeline']))" > /tmp/racepulse-requirements.txt \
    && python -m pip install -r /tmp/racepulse-requirements.txt \
    && rm /tmp/racepulse-requirements.txt
COPY racepulse ./racepulse
RUN --mount=type=cache,target=/root/.cache/pip python -m pip install --no-deps .
COPY dashboard ./dashboard
COPY .streamlit ./.streamlit

USER racepulse
EXPOSE 8000 8501
CMD ["python", "-m", "uvicorn", "racepulse.api:app", "--host", "0.0.0.0", "--port", "8000"]
