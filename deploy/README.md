# Running and deploying

## Run it locally

```sh
NTFY_TOPIC= docker compose up --build --wait
```

Open http://127.0.0.1:8325. An empty `NTFY_TOPIC` keeps test requests from
sending phone notifications.

Without Docker, run the backend on port 8000 and `npm run dev` as before. Vite
passes `/api` on to the backend.

Backend tests: `cd backend && pip install -r requirements-dev.txt && python -m pytest`

## How a change reaches the server

1. A pull request runs the tests, builds both images and sends a recording
   through them. It has no access to secrets and can't deploy.
2. Merging to `main` does the same, then pushes the tested images to GitHub
   Container Registry, tagged with the commit.
3. If `DEPLOY_ENABLED` is `true`, GitHub connects to the server over SSH and
   runs `deploy.sh`. A version that doesn't become healthy is rolled back.

## One-time setup

### 1. Protect `main` (repository owner)

**Settings → Rules → Rulesets → New branch ruleset**, targeting the default branch:

- Require a pull request before merging, with **0** required approvals
- Under that, turn on **Require review from Code Owners**
- Require status checks: `backend`, `frontend`, `images`
- Block force pushes

App changes can then be merged as soon as the checks pass. Changes to the build
and deploy files listed in `.github/CODEOWNERS` also need an approval from one of
the people named there.

GitHub doesn't let you approve your own pull request, and code owners need write
access, so add the other person under **Settings → Collaborators** first.

Leave the bypass list empty. Do this before turning on deploys: without it,
anything pushed to `main` goes straight to the server. To check it, open a pull
request that edits a file in `deploy/` and confirm that GitHub asks for a review.

### 2. Make the images public (repository owner)

After the first merge, open each package (`guitar-buddy-backend` and
`guitar-buddy-web`) from your GitHub profile and set its visibility to public,
so the server can pull it without a login.

### 3. Prepare the server (the app's own account)

```sh
mkdir -p ~/guitar-buddy && cd ~/guitar-buddy
base=https://raw.githubusercontent.com/ashwinraonc-oss/Guitar_Buddy_Web/main
curl -fsSO "$base/compose.yaml"
curl -fsSO "$base/deploy/deploy.sh"
chmod +x deploy.sh
```

These two files are deliberately not updated by a deploy. Copy them again when
they change.

Settings such as `WEB_PORT` and `NTFY_TOPIC` go in `~/guitar-buddy/.env`.

Create a key that is used only for deploys:

```sh
ssh-keygen -t ed25519 -N '' -C github-deploy -f ~/deploy_key
echo "restrict,command=\"$HOME/guitar-buddy/deploy.sh\" $(cat ~/deploy_key.pub)" >> ~/.ssh/authorized_keys
```

The `restrict,command=` part means this key can only run `deploy.sh`. It can't
open a shell.

A server admin also needs to keep the account's services running after logout
and reboot: `sudo loginctl enable-linger <account>`

### 4. Connect GitHub (repository owner)

In **Settings → Environments**, create `production` and limit its deployment
branches to `main`. Add to it:

| Kind | Name | Value |
| --- | --- | --- |
| Secret | `DEPLOY_SSH_KEY` | contents of `~/deploy_key`; delete that file afterwards |
| Variable | `DEPLOY_HOST` | server address |
| Variable | `DEPLOY_USER` | the app's account |
| Variable | `DEPLOY_KNOWN_HOSTS` | output of `ssh-keyscan -t ed25519 <server address>`, checked against the server's fingerprint |

Then, under **Settings → Secrets and variables → Actions → Variables**, add the
repository variable `DEPLOY_ENABLED` = `true`. The next merge deploys.

### 5. Put HTTPS in front (server admin)

The app listens on `127.0.0.1:8325` only. Browsers allow microphone access only
over HTTPS, so it needs a domain and a certificate. Example nginx site, before
running `certbot --nginx -d <domain>`:

```nginx
server {
    listen 80;
    server_name guitar.example.com;
    client_max_body_size 3m;

    location / {
        proxy_pass http://127.0.0.1:8325;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

`X-Forwarded-For` is required. Without it, all visitors share one rate limit.

## Going back to an older version

On the server: `~/guitar-buddy/deploy.sh <full commit SHA>`

## Limits

- `/api/detect`: 20 requests a minute per visitor, 2 MiB per upload, and only
  the first 60 seconds of audio are read.
- Backend: 1 GB of memory and 1 CPU. It handles one recording at a time.
- The first detection after a start is slow (16 seconds in testing) while numba
  compiles.
