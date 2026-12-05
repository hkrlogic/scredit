# Subreddit images

One page. Enter a subreddit or a Reddit username, look at the images, and download the ones you want. A user search shows pictures from posts that account submitted. After you sign in, the page lists the subreddits that account subscribes to. Choose one to show its pictures. The page loads the next batch on its own and stops at 200 pictures. Stop cancels the next batch and keeps the pictures already shown. Load more continues past that. The browser asks what to name the file.

Reddit no longer serves those listings to a signed-out visitor. After the page login, sign in to Reddit on the page. The server keeps that session and reads listings as that account. The page login is still HTTP basic login. That username and password come from the environment, not from the image.

The public image is `ghcr.io/hkrlogic/scredit:latest`. A push to `main` publishes a new one.

## Sign in to Reddit

The page has a sign-in form. Reddit will not accept a password from this server, so the form takes the `reddit_session` cookie from a browser where you are already signed in.

1. Open the app and sign in with `APP_USERNAME` and `APP_PASSWORD`.
2. Choose Open Reddit and sign in there.
3. In Developer Tools, open Application (Safari: Storage), then Cookies for `https://www.reddit.com`.
4. Copy the value of `reddit_session` and paste it into the form. Use Show if you want to check it.
5. Choose Sign in.

The server stores that cookie in a private file and sends it only to Reddit. It is not written to the log and not kept in the browser. Sign out clears it. When a search says the sign-in was rejected, paste a fresh cookie. Recreating the container clears the saved sign-in, so you sign in on the page again.

## Run with Docker

1. Copy `.env.example` to `.env`.
2. Set `APP_USERNAME` and `APP_PASSWORD`.
3. From this folder, run `docker compose up -d`.
4. Open `http://localhost:8081`, sign in with those values, then sign in to Reddit on the page.

To pull the image by itself: `docker pull ghcr.io/hkrlogic/scredit:latest`

## Portainer

Create a stack from `docker-compose.yml`. The stack pulls the image. In the stack environment variables, set:

- `APP_USERNAME`
- `APP_PASSWORD`

The stack uses port `8081` on the Docker machine, because `8080` is already taken. Open `http://<your-host>:8081`. Redeploy the stack to pick up a newer image.

Use this on your own network. If you open the port to the internet, put it behind HTTPS so the password is not sent in the clear.
