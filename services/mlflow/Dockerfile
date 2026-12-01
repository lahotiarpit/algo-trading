FROM python:3.12-slim
# psycopg2, not psycopg 3: MLflow 2.19's queries hit "integer = character varying" errors with psycopg 3.
RUN pip install --no-cache-dir "mlflow==2.19.0" "psycopg2-binary==2.9.10" "sqlalchemy==2.0.36"
EXPOSE 5000
