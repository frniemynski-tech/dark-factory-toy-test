
# Use an official Python runtime as a parent image
FROM python:3.10-slim-buster as builder

WORKDIR /app

# Install Poetry for dependency management (optional, could use pip directly)
# RUN pip install poetry

# Copy requirements file and install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application code
COPY . .

# Expose the port the app runs on
EXPOSE 5000

# Command to run the application using Gunicorn
# Use multiple workers for better performance
CMD ["gunicorn", "-w", "4", "-b", "0.0.0.0:5000", "main:app"]
