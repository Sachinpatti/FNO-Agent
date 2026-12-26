FROM python:3.12-slim
ENV TZ=Asia/Kolkata PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Credentials are injected at runtime (env / secrets manager), never baked into the image.
CMD ["python", "-m", "fnoscan.main", "run"]
