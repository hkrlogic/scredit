# Subreddit images

One page. Enter a subreddit, look at the images, and download the ones you want. The browser asks what to name the file.

The page is protected with HTTP basic login. The username and password come from the environment, not from the image.

## Run with Docker

1. Copy `.env.example` to `.env`.
2. Set `APP_USERNAME` and `APP_PASSWORD`.
3. From this folder, run `docker compose up --build`.
4. Open `http://localhost:8080` and sign in with those values.

## Portainer

Create a stack from `docker-compose.yml`. In the stack environment variables, set:

- `APP_USERNAME`
- `APP_PASSWORD`

Publish port `8080`. Open `http://<your-host>:8080`.

Use this on your own network. If you open the port to the internet, put it behind HTTPS so the password is not sent in the clear.
