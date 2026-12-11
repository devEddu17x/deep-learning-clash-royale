FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TF_CPP_MIN_LOG_LEVEL=2 \
    KERAS_HOME=/opt/keras \
    SM_MODEL_DIR=/opt/ml/model

WORKDIR /opt/program

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /opt/keras \
    && python -c "import keras; keras.applications.MobileNetV3Small(input_shape=(320, 256, 3), include_top=False, weights='imagenet', pooling='avg'); keras.applications.MobileNetV3Small(input_shape=(32, 256, 3), include_top=False, weights='imagenet', pooling='avg')"

COPY app ./app
COPY serve /usr/local/bin/serve
RUN chmod +x /usr/local/bin/serve \
    && useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /opt/program /opt/keras

EXPOSE 8080

USER appuser

CMD ["serve"]
