# ----- Base Image -----
FROM python:3.11-slim

# ----- System Dependencies -----
# Pillow needs libjpeg + zlib
RUN apt-get update && apt-get install -y \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# ----- Set Working Directory -----
WORKDIR /app

# ----- Install Python Dependencies -----
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ----- Copy Application -----
COPY . .

# Ensure static directory exists
RUN mkdir -p static

# ----- Environment -----
ENV PYTHONUNBUFFERED=1

# ----- Expose Port -----
EXPOSE 8000

# ----- Run Command -----
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
