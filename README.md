# Subreddit images

One page. Enter a subreddit or a Reddit username, look at the images, and download the ones you want. A user search shows pictures from posts that account submitted. The page loads the next batch on its own, waits 30 seconds between batches, and stops at 200 pictures. Stop cancels the next batch and keeps the pictures already shown. Load more continues past that. The browser asks what to name the file.

The page is protected with HTTP basic login. The username and password come from the environment, not from the image.

The public image is `ghcr.io/hkrlogic/scredit:latest`. A push to `main` publishes a new one.

## Run with Docker

1. Copy `.env.example` to `.env`.
2. Set `APP_USERNAME` and `APP_PASSWORD`.
3. From this folder, run `docker compose up -d`.
4. Open `http://localhost:8081` and sign in with those values.

To pull the image by itself: `docker pull ghcr.io/hkrlogic/scredit:latest`

## Portainer

Create a stack from `docker-compose.yml`. The stack pulls the image. In the stack environment variables, set:

- `APP_USERNAME`
- `APP_PASSWORD`

The stack uses port `8081` on the Docker machine, because `8080` is already taken. Open `http://<your-host>:8081`. Redeploy the stack to pick up a newer image.

Use this on your own network. If you open the port to the internet, put it behind HTTPS so the password is not sent in the clear.
