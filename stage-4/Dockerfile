# Use an official Python runtime as a parent image
FROM python:3.11-slim as builder

WORKDIR /app

# Install Python, pip, and ensure python command is available
RUN apt-get update && \
    apt-get install -y python3 python3-pip python3-venv --no-install-recommends

# Copy requirements file and install dependencies
COPY requirements.txt .
RUN python3 -m pip install --no-cache-dir -r requirements.txt

# Install harness and its core dependencies explicitly
RUN python3 -m pip install --no-cache-dir harness opentelemetry-sdk opentelemetry-api protobuf pyyaml json-merge-patch jsonpatch jsonpointer

# Verify harness installation
RUN python3 -m pip show harness
RUN python3 -c "import sys; print('sys.path:', sys.path)"
RUN python3 -c "import sys; print('Site-packages:', [p for p in sys.path if 'site-packages' in p])"


RUN python3 -m site

RUN which python3

RUN ls -l /usr/local/lib/python3.11/site-packages/

RUN cat /usr/local/lib/python3.11/site-packages/harness/__main__.py

# Copy the rest of the application code
COPY . .

# Expose the port the app runs on
EXPOSE 5000

# Command to run the application using Gunicorn
# Use multiple workers for better performance
CMD ["gunicorn", "-w", "4", "-b", "0.0.0.0:5000", "main:app"]
