FROM python:3-slim

# Build tools are needed to compile lgpio (GPIO library used on the Pi 5)
# and some of the Python packages below.
RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential \
      gcc \
      swig \
      git \
      python3-dev \
      i2c-tools \
      libjpeg62-turbo \
      libjpeg-dev \
      libopenjp2-7 \
      libfreetype6 \
      zlib1g \
      zlib1g-dev \
      ca-certificates && \
    rm -rf /var/lib/apt/lists/*

RUN git clone https://github.com/joan2937/lg /tmp/lg \
    && cd /tmp/lg \
    && make \
    && make install \
    && ldconfig \
    && rm -rf /tmp/lg

RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir \
      adafruit-blinka \
      adafruit-circuitpython-ssd1306 \
      pillow \
      RPi.GPIO \
      lgpio \
      "gpiod>=2.2.2,<3" \
      psutil \
      docker

WORKDIR /opt/stats

COPY container.py PixelOperator.ttf ./

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python"]
CMD ["container.py"]
