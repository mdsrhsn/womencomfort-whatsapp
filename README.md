# Women Comforts WhatsApp Inbox

Shared web inbox for one WhatsApp Cloud API number. Owner + staff log in, see every chat, reply with text, photos, voice or files, send approved templates when the 24-hour window is closed, assign chats, add labels and notes, and get desktop alerts.

## Railway variables

| Variable | What |
|---|---|
| `DATABASE_URL` | Postgres (Railway reference) |
| `SECRET_KEY` | Random string for login sessions |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_NAME` | First admin, created only when there are no users |
| `WA_TOKEN` | Permanent System User token (whatsapp_business_messaging, whatsapp_business_management) |
| `WA_PHONE_NUMBER_ID` | Phone number id |
| `WA_WABA_ID` | WhatsApp Business Account id (for templates) |
| `WA_VERIFY_TOKEN` | Any random string; same one goes in the Meta webhook settings |
| `META_APP_SECRET` | App secret, used to check webhook signatures |
| `FORWARD_URLS` | Optional, comma separated. Each webhook is copied here (e.g. an n8n agent) |
| `LABELS` | Optional, comma separated labels |

## Meta setup
1. Callback URL: `https://<your-domain>/webhook`, Verify token = `WA_VERIFY_TOKEN`.
2. Subscribe the `messages` field.
3. The app must be published (Live) to get real messages.
4. Subscribe the app to the WhatsApp Business Account (`POST /<WABA_ID>/subscribed_apps`).

## Pages
- `/` inbox, `/users` team users, quick replies and last webhooks (admin), `/health`.
