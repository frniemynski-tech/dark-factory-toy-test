
from api import app

if __name__ == "__main__":
    # In a Docker environment, app.run() might not be the best practice.
    # A WSGI server like Gunicorn is usually used.
    # The Dockerfile will handle this by specifying a command like "gunicorn -w 4 -b 0.0.0.0:5000 api:app"
    app.run(host="0.0.0.0", port=5000, debug=True)
