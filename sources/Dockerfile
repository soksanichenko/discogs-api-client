FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
# pip is left unpinned on purpose: always take the latest security fixes.
# hadolint ignore=DL3013
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY . .

# Fixed numeric UID so the container user is the same on every host. Nothing is
# written at run time (the root filesystem is read-only), so no file is chown'ed.
RUN groupadd --system --gid 10001 app && \
    useradd --system --uid 10001 --gid 10001 --no-create-home app
USER 10001

# No .pyc files: the image is read-only at run time.
ENV PYTHONDONTWRITEBYTECODE=1

EXPOSE 8777

CMD ["python", "proxy.py"]
