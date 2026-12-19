FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py miniapp.html ./
ENV DATA_DIR=/tmp
CMD ["python", "server.py"]
