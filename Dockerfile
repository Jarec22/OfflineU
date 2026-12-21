# set base image (host OS)
FROM python:3.13.5-slim-bookworm

# set the working directory in the container
WORKDIR /app

# copy the dependencies file to the working directory
COPY requirements.txt .

# install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# copy only the runtime application and templates into the image
COPY offlineu_core.py .
COPY templates/ templates/

# Keep the course library and writable application data separate.
ENV OFFLINEU_COURSES_DIR=/courses \
    OFFLINEU_DATA_DIR=/data
RUN mkdir -p /courses /data
EXPOSE 5000

# add healthcheck using Python standard library
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:5000/health').read()"

# command to run on container start
CMD [ "python", "/app/offlineu_core.py" ] 
